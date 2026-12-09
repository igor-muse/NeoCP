"""Target and write confirmation: a tool must not act on a track, plug-in, locator range or recording state it
has not confirmed (review findings B-03, M-01, M-02, M-03, M-11, M-14, M-17, M-20, M-21, M-22)."""
import json
import time

import pytest

from neocp import server as S
from neocp.bridge import CubaseError


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


def executed(b):
    time.sleep(0.1)
    return b.link.query()["executed"]


# ------------------------------------------------------------------ selection (B-03)

def test_selection_confirmed_through_directaccess(mock_bridge):
    mock_bridge.link.mixer("on")
    assert call(S.select_track, "Bass")["name"] == "Bass"
    mock_bridge.link.mixer("follow 0")  # Cubase ignores the MIDI Remote selection
    r = call(S.select_track, "Keys")
    assert "could not confirm" in r["error"]


def test_selected_flag_is_not_enough_with_multi_selection(mock_bridge):
    # Bass is selected too, but the active selected channel (sel.*, root "selected") is still Drums
    mock_bridge.link.mixer("on")
    mock_bridge.link.mixer("follow 0")
    mock_bridge.link.mixer("sel 0,1")
    mock_bridge.link.mixer("active 0")
    r = call(S.set_plugin_parameter, "Compressor", "ratio", value=0.1, track="Bass")
    assert "could not confirm" in r["error"]
    assert mock_bridge.link.query()["daWrites"] == 0


def test_unconfirmed_selection_writes_nothing(mock_bridge):
    mock_bridge.link.mixer("on")
    mock_bridge.link.mixer("follow 0")
    r = call(S.clear_automation, "Keys", confirm=True)
    assert "error" in r
    r = call(S.set_plugin_parameter, "Compressor", "ratio", value=0.1, track="Keys")
    assert "error" in r
    ex = executed(mock_bridge)
    assert "Automation/Delete Automation of Selected Tracks" not in ex
    assert mock_bridge.link.query()["daWrites"] == 0


def test_clear_automation_needs_exclusive_selection(mock_bridge):
    # without a DirectAccess mixer list the selection cannot be checked: refuse
    r = call(S.clear_automation, "Bass", confirm=True)
    assert "nothing was changed" in r["error"]
    assert "Automation/Delete Automation of Selected Tracks" not in executed(mock_bridge)
    # with it, a multi-selection is narrowed to the target before the command
    mock_bridge.link.mixer("on")
    mock_bridge.link.mixer("sel 1,2")
    r = call(S.clear_automation, "Bass", confirm=True)
    assert r == {"cleared": "Bass"}
    assert "Automation/Delete Automation of Selected Tracks" in executed(mock_bridge)


def test_select_track_echo_required(mock_bridge, monkeypatch):
    monkeypatch.setattr(mock_bridge, "set", lambda key, value, **kw: None)  # the write never reaches Cubase
    with pytest.raises(CubaseError):
        mock_bridge.select_track(2, wait=0.3)


# ------------------------------------------------------------------ track names (M-01)

def test_ambiguous_track_references(mock_bridge):
    from neocp.tools.common import _resolve_track
    b = mock_bridge
    b.link.mixer("on")
    assert _resolve_track(b, "bass") == 1 and _resolve_track(b, 2) == 2 and _resolve_track(b, "2") == 2
    for bad in ("", "   ", -1):
        with pytest.raises(CubaseError):
            _resolve_track(b, bad)
    b.link.mixer("name 2 Bass Two")
    time.sleep(0.1)
    assert _resolve_track(b, "Bass") == 1  # exact match wins over the partial one
    with pytest.raises(CubaseError, match="ambiguous"):
        _resolve_track(b, "Bas")
    b.link.mixer("name 2 Bass")
    time.sleep(0.1)
    with pytest.raises(CubaseError, match="ambiguous"):
        _resolve_track(b, "Bass")
    r = call(S.select_track, 2)  # by index, but the name cannot prove which "Bass" is selected
    assert "cannot confirm" in r["error"]
    b.link.mixer("name 0 1")
    time.sleep(0.1)
    with pytest.raises(CubaseError, match="both a track index and the name"):
        _resolve_track(b, "1")


# ------------------------------------------------------------------ bank sync (M-02)

class _SyncBridge:
    bank_size = 32
    info = {"features": {"direct_access": True}}

    def __init__(self, bank):
        self.bank, self.bank_offset, self.connects = list(bank), 0, 0
        self.connected = True

    def bank_channels(self):
        return [{"name": n, "index": i, "bank_slot": i} for i, n in enumerate(self.bank)]

    def connect(self):
        self.connects += 1


def test_sync_detects_reorder_and_retries_new_observations(monkeypatch):
    from neocp.tools import common
    live = ["B", "A"]
    monkeypatch.setattr(common, "_da_channels", lambda b: [{"title": t, "type": "AudioChannel"} for t in live])
    fb = _SyncBridge(["A", "B"])  # same names, other order: the indices would be wrong
    assert common._sync_tracks(fb) is True and fb.connects == 1
    assert common._sync_tracks(fb) is False and fb.connects == 1  # same observation after a reconnect: no loop
    live[:] = ["B", "A", "C"]  # anything new syncs again
    assert common._sync_tracks(fb) is True and fb.connects == 2
    assert fb._bank_unverified is True
    with pytest.raises(CubaseError, match="does not match"):  # a known-bad mapping is never used
        common._resolve_track(fb, 0)
    fb.bank = ["B", "A", "C"]
    assert common._sync_tracks(fb) is False and fb._bank_unverified is False


def test_sync_failed_reconnect_is_not_remembered(monkeypatch):
    from neocp.tools import common
    monkeypatch.setattr(common, "_da_channels", lambda b: [{"title": "X", "type": "AudioChannel"}])
    fb = _SyncBridge(["Y"])

    def boom():
        fb.connects += 1
        raise CubaseError("timeout")
    fb.connect = boom
    for _ in range(2):
        with pytest.raises(CubaseError):
            common._sync_tracks(fb)
    assert fb.connects == 2


# ------------------------------------------------------------------ write confirmation (M-03)

def test_unconfirmed_writes(mock_bridge, monkeypatch):
    b = mock_bridge
    st = b.set_and_wait("ch0.pan", 0.3)
    assert st["confirmed"] is True
    monkeypatch.setattr(b, "set", lambda key, value, **kw: None)
    assert b.set_and_wait("ch0.pan", 0.7, timeout=0.2)["confirmed"] is False
    with pytest.raises(CubaseError):
        b.set_and_wait("ch0.pan", 0.7, timeout=0.2, strict=True)
    with pytest.raises(CubaseError):
        b.set_flag("ch0.mute", True, timeout=0.2)
    with pytest.raises(ValueError):
        b.set_and_wait("ch0.pan", float("nan"))
    r = call(S.set_track_state, "Drums", mute=True)
    assert "did not switch" in r["error"]


# ------------------------------------------------------------------ locators (M-11)

def test_position_comparison():
    from neocp.clients.transport import _same_position
    assert _same_position("9.1.1.0", "9. 1. 1.  0", 4) is True
    assert _same_position("9.1.1.0", "9. 1. 1.  60", 4) is False  # same bar and beat, other tick
    assert _same_position("9.1.1.0", "9. 2. 1.  0", 4) is False
    assert _same_position("0:00:02.000", "0:00:02.001", 4) is True
    assert _same_position("9.1.1.0", "00:00:16:00", 4) is None
    assert _same_position("9.1.1.0", None, 4) is None


class _LocBridge:
    def __init__(self, readback):
        self.transport = {"cursor_format": "Bars+Beats", "tempo": 120}
        self.readback = readback

    def request(self, op, **kw):
        self.transport[kw["locator"]] = self.readback(kw["value"])
        return {}

    def wait_for(self, pred, timeout=1.0):
        return pred()


def test_locators_must_read_back_exactly():
    from neocp.clients.transport import _set_locators
    assert _set_locators(_LocBridge(lambda v: v), 9, 17)["verified"] is True
    with pytest.raises(CubaseError):  # off by a tick
        _set_locators(_LocBridge(lambda v: v[:-1] + "5"), 9, 17)
    with pytest.raises(CubaseError):  # nothing read back
        _set_locators(_LocBridge(lambda v: None), 9, 17)
    with pytest.raises(CubaseError):  # a format NeoCP cannot compare
        _set_locators(_LocBridge(lambda v: "00:00:16:00"), 9, 17)
    assert _set_locators(_LocBridge(lambda v: "00:00:16:00"), 9, 17, strict=False)["verified"] is False


# ------------------------------------------------------------------ recording (M-14)

NOTES = [{"pitch": "C4", "start": 0, "duration": 0.5, "velocity": 100}]


def test_recording_refuses_other_armed_tracks_and_pauses_cycle(mock_bridge):
    b = mock_bridge
    b.set_flag("ch0.rec", True)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "Drums" in r["error"] and not b.link.notes
    b.set_flag("ch0.rec", False)
    b.set_flag("transport.cycle", True)
    call(S.set_loop_range, 1, 3, enable_cycle=True)  # the take (bar 1) is inside the cycle range
    seen = []
    real_set = b.set
    b.set = lambda key, value, **kw: (seen.append((key, value, b.value("transport.cycle"))), real_set(key, value))[1]
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    del b.set
    assert r["notes_sent"] == 1 and "problems" not in r
    assert [c for k, v, c in seen if k == "transport.record" and v == 1.0] == [0.0]  # cycle off while recording
    assert b.value("ch2.rec") == 0.0 and b.value("transport.cycle") == 1.0  # arm and cycle restored


def test_recording_stops_when_record_does_not_start(mock_bridge, monkeypatch):
    b = mock_bridge
    real_set = b.set
    monkeypatch.setattr(b, "set", lambda key, value, **kw: None if key == "transport.record" else real_set(key, value))
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "did not confirm the record start" in r["error"]  # playback stopped, the user is told to check
    assert b.value("ch2.rec") == 0.0


# ------------------------------------------------------------------ calibration (M-17)

def test_calibration_restores_fader_on_failure(mock_bridge, monkeypatch):
    from neocp.tools import automation
    b = mock_bridge
    automation._calib.clear()
    b.set_and_wait("ch1.volume", 0.37)
    n = {"k": 0}
    real = b.display

    def flaky(key):
        n["k"] += 1
        if n["k"] > 5:
            raise RuntimeError("display lost")
        return real(key)
    monkeypatch.setattr(b, "display", flaky)
    with pytest.raises(RuntimeError):
        automation._calibrate(b, "ch1.volume", "volume")
    assert abs(b.value("ch1.volume") - 0.37) < 0.002
    assert not automation._calib


# ------------------------------------------------------------------ plug-ins (M-20, M-21)

def test_load_effect_never_replaces_by_default(mock_bridge, monkeypatch):
    r = call(S.load_effect, "reverb", track="Keys", slot=0)  # slot 0 holds Pro-Q 4
    assert "already holds 'Pro-Q 4'" in r["error"]
    r = call(S.load_effect, "reverb", track="Keys", slot=0, replace=True)
    assert r["replaced"] == "Pro-Q 4"
    from neocp.tools import plugins
    full = [{"id": 8, "kind": "effect", "section": "Inserts", "title": "1", "plugin": "Pro-Q 4"},
            {"id": 13, "kind": "effect", "section": "Inserts", "title": "2", "plugin": "Compressor"},
            {"id": 2, "kind": "effect", "section": "Strip", "title": "Comp", "plugin": None}]
    monkeypatch.setattr(plugins, "_plugin_slots", lambda b, track: full)
    r = call(S.load_effect, "reverb")
    assert "no insert slot is known to be empty" in r["error"]
    ex = executed(mock_bridge)
    assert [e for e in ex if e.startswith("load:")] == ["load:8:ABC123"]


class _DABridge:
    def __init__(self, found, params):
        self.found, self.params = found, params

    def request(self, op, **kw):
        if op == "da_find":
            return {"found": self.found}
        if op == "da_params":  # like the script: filter first, then offset/limit over the filtered list
            hits = [p for p in self.params if kw["filter"].lower() in p["title"].lower()]
            off, lim = kw.get("offset", 0), kw.get("limit", 64)
            return {"params": hits[off:off + lim]}
        raise AssertionError(op)


def test_plugin_and_parameter_must_be_unambiguous():
    from neocp.clients.directaccess import _resolve_plugin_param
    two = [{"id": 5, "title": "Compressor", "params": 9}, {"id": 7, "title": "Compressor", "params": 9}]
    prm = [{"tag": 1, "title": "Threshold"}, {"tag": 2, "title": "Sidechain Threshold"}, {"tag": 3, "title": "Ratio"}]
    with pytest.raises(CubaseError, match="matches 2 plug-ins"):
        _resolve_plugin_param(_DABridge(two, prm), "Compressor", "Ratio")
    obj, p = _resolve_plugin_param(_DABridge(two, prm), "Compressor", "Threshold", instance=1)
    assert obj["id"] == 7 and p["tag"] == 1  # the exact name beats "Sidechain Threshold"
    with pytest.raises(CubaseError, match="matches 2 parameters"):
        _resolve_plugin_param(_DABridge(two[:1], prm), "Compressor", "thresh")
    one = [{"id": 5, "title": "Compressor", "params": 9}, {"id": 6, "title": "Multiband Compressor", "params": 9}]
    assert _resolve_plugin_param(_DABridge(one, prm), "compressor", "ratio")[0]["id"] == 5


def test_set_plugin_parameter_value_validation(mock_bridge):
    for kw in ({}, {"value": 0.5, "display": "-10"}, {"value": float("nan")}, {"value": 1.5}):
        r = call(S.set_plugin_parameter, "Compressor", "ratio", **kw)
        assert "error" in r, kw
    assert mock_bridge.link.query()["daWrites"] == 0
    r = call(S.set_plugin_parameter, "Compressor", "ratio", value=0.8)
    assert r["confirmed"] is True


# ------------------------------------------------------------------ snapshots (M-22)

def _pl(name, pos, params=((1, 0.5),), section="Inserts"):
    return {"plugin": name, "position": pos, "section": section,
            "params": [{"tag": t, "title": f"p{t}", "value": v} for t, v in params]}


def test_snapshot_matching_refuses_ambiguous_moves():
    from neocp.tools.snapshots import _match_chain
    saved = [_pl("Comp", 0), _pl("Comp", 1), _pl("EQ", 2)]
    now = [_pl("EQ", 0), _pl("Comp", 1), _pl("Comp", 2)]
    st = [(s["plugin"], s["position"], status) for s, _n, status in _match_chain(saved, now)]
    assert st == [("Comp", 0, "ambiguous"), ("Comp", 1, "matched"), ("EQ", 2, "moved")]
    st = [status for _s, _n, status in _match_chain([_pl("Comp", 0)], [_pl("Comp", 0, section="Strip")])]
    assert st == ["moved"]


def test_snapshot_reports_changed_parameter_set(tmp_path):
    from neocp.tools.snapshots import _load_snapshot, _param_set_changes
    a = _pl("Comp", 0, ((1, 0.5), (2, 0.1), (3, None)))
    b = _pl("Comp", 0, ((1, 0.5), (3, 0.2), (4, 0.3)))
    b["complete"] = False
    ch = _param_set_changes(a, b)
    assert ch == {"parameters_missing": ["p2"], "parameters_added": ["p4"], "parameters_unreadable": ["p3"],
                  "incomplete_read": True}
    bad = tmp_path / "bad.json"
    for content in ("{", json.dumps({"chain": [{"plugin": "x"}]}), json.dumps({"format": 9, "chain": []})):
        bad.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError):
            _load_snapshot(bad)
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"chain": [a]}), encoding="utf-8")  # format 1 (no "format" key) still loads
    assert _load_snapshot(ok)["chain"][0]["plugin"] == "Comp"


def test_instrument_channel_type_is_listed(mock_bridge):
    # Cubase 16.0.5 reports an instrument track's channel type as its own name (e.g. "Synth"): it is a track
    from neocp.clients.directaccess import _mixer_tracks
    mock_bridge.link.mixer("on")
    assert [c["title"] for c in _mixer_tracks(mock_bridge)] == ["Drums", "Bass", "Keys"]
    assert call(S.select_track, "Keys")["name"] == "Keys"


def test_cycle_kept_when_take_is_outside_the_cycle(mock_bridge):
    b = mock_bridge
    call(S.set_loop_range, 1, 3, enable_cycle=True)
    seen = []
    real_set = b.set
    b.set = lambda key, value, **kw: (seen.append(key), real_set(key, value))[1]
    r = call(S.record_notes_to_track, "Keys", NOTES, start_bar=9, speed=4.0)
    del b.set
    assert r["notes_sent"] == 1 and "transport.cycle" not in seen


# ------------------------------------------------------------------ second review round

def test_recording_refuses_unknown_arm_state(mock_bridge, monkeypatch):
    b = mock_bridge  # no DirectAccess mixer: the bank mirror decides, and Drums never reported its arm state
    b.state.pop(b.key_to_id["ch0.rec"], None)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "record state unknown: Drums" in r["error"] and not b.link.notes


def test_recording_rejected_tempo_restores_and_sends_nothing(mock_bridge, monkeypatch):
    b = mock_bridge
    real = b.request
    monkeypatch.setattr(b, "request", lambda op, **kw: {} if op == "tempo" else real(op, **kw))
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "did not take the recording tempo" in r["error"]
    assert not b.link.notes and b.value("ch2.rec") == 0.0


def test_recording_worker_error_is_reported(mock_bridge, monkeypatch):
    b = mock_bridge

    def boom(*a, **k):
        raise OSError("MIDI port gone")
    monkeypatch.setattr(b.link, "send_note", boom)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "sending the notes failed" in r["error"] and "MIDI port gone" in r["error"]
    assert b.value("ch2.rec") == 0.0 and b.value("transport.record") == 0.0


def test_recording_worker_never_outlives_the_call(mock_bridge, monkeypatch):
    b = mock_bridge
    real_set = b.set
    monkeypatch.setattr(b, "set", lambda key, value, **kw: None if key == "transport.record" else real_set(key, value))
    late = [{"pitch": 60 + i, "start": 4 + i, "duration": 0.5} for i in range(8)]  # due after the 4 s wait
    r = call(S.record_notes_to_track, "Keys", late, speed=1.0, preroll_beats=0)
    assert "did not confirm the record start" in r["error"]
    n = len(b.link.notes)
    time.sleep(1.0)
    assert len(b.link.notes) == n  # nothing is sent after the tool returned


def test_recording_cleanup_steps_are_independent(mock_bridge, monkeypatch):
    b = mock_bridge
    real = b.request
    calls = {"n": 0}

    def tempo_fails_on_restore(op, **kw):
        if op == "tempo":
            calls["n"] += 1
            if calls["n"] > 1:
                raise CubaseError("tempo request lost")
        return real(op, **kw)
    monkeypatch.setattr(b, "request", tempo_fails_on_restore)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert any("tempo" in p for p in r["problems"])
    assert r["record_arm_now"] is False and r["tempo_now"] != 120  # reported as Cubase shows it


def test_calibration_needs_known_state(mock_bridge):
    from neocp.tools import automation
    b = mock_bridge
    automation._calib.clear()
    b.state.pop(b.key_to_id["ch1.volume"], None)
    with pytest.raises(CubaseError, match="current value"):
        automation._calibrate(b, "ch1.volume", "volume")


def test_cycle_not_enabled_for_unverified_locators(mock_bridge, monkeypatch):
    from neocp.tools import transport as T
    monkeypatch.setattr(T, "_set_locators", lambda b, a, z, strict=True: {"verified": False})
    r = call(S.set_loop_range, 1, 3, enable_cycle=True)
    assert r["locators_verified"] is False and r["cycle"] is not True


def test_unconfirmed_writes_are_named_in_the_answer(mock_bridge, monkeypatch):
    b = mock_bridge
    monkeypatch.setattr(b, "set", lambda key, value, **kw: None)
    r = call(S.set_track_pan, 0, 0.5)
    assert r["unconfirmed_writes"] == ["ch0.pan"]


def test_load_effect_confirms_and_reports_refusal(mock_bridge, monkeypatch):
    r = call(S.load_effect, "Broken Verb", track="Keys")
    assert "refused" in r["error"]
    r = call(S.load_effect, "reverence", track="Keys")  # the refused load left the slot empty
    assert r["confirmed"] is True and r["plugin_now"] == "REVerence" and r["slot_object_id"] == 13
    from neocp.tools import plugins
    unknown = [{"id": 8, "kind": "effect", "section": "Inserts", "title": "1", "plugin": None, "children": 1}]
    monkeypatch.setattr(plugins, "_plugin_slots", lambda b, track: unknown)
    assert "no insert slot is known to be empty" in call(S.load_effect, "reverb")["error"]
    assert "could not read it" in call(S.load_effect, "reverb", slot=0)["error"]


def test_snapshot_validation_and_restore_outcomes(tmp_path):
    from neocp.tools.snapshots import _load_snapshot
    bad = tmp_path / "bad.json"
    for chain in ([{"plugin": "C", "position": "0", "params": []}],
                  [{"plugin": "C", "position": 0, "params": [{"tag": 1, "value": 0.1}, {"tag": 1, "value": 0.2}]}],
                  [{"plugin": "C", "position": 0, "params": [{"tag": 1, "value": 2.0}]}],
                  [{"plugin": "C", "position": 0, "params": [{"tag": "x", "value": 0.2}]}]):
        bad.write_text(json.dumps({"format": 2, "chain": chain}), encoding="utf-8")
        with pytest.raises(ValueError):
            _load_snapshot(bad)


def test_display_write_reports_confirmation():
    from neocp.tools.plugins import _display_matches
    assert _display_matches("-30", "-30.0 dB")
    assert not _display_matches("-30", "AUTO")
    assert not _display_matches("-30", "-29.6 dB")
    assert _display_matches("On", " on ")



# ------------------------------------------------------------------ third review round

def test_plugin_param_paging_boundaries():
    from neocp.clients.directaccess import _resolve_plugin_param
    one = [{"id": 5, "title": "EQ", "params": 200}]
    many = [{"tag": i, "title": f"Gain {i}"} for i in range(70)] + [{"tag": 99, "title": "Gain"}]
    assert _resolve_plugin_param(_DABridge(one, many), "EQ", "Gain")[1]["tag"] == 99  # exact match on page 2
    dup = [{"tag": i, "title": f"Band {i} Freq"} for i in range(64)] + [{"tag": 70, "title": "Q"}, {"tag": 71, "title": "Q"}]
    with pytest.raises(CubaseError, match="matches 2 parameters"):
        _resolve_plugin_param(_DABridge(one, dup), "EQ", "Q")
    with pytest.raises(CubaseError, match="empty names"):
        _resolve_plugin_param(_DABridge(one, many), "", "Gain")
    with pytest.raises(CubaseError, match="empty names"):
        _resolve_plugin_param(_DABridge(one, many), "EQ", "  ")
    lots = [{"id": i, "title": "EQ", "params": 3} for i in range(200)]
    with pytest.raises(CubaseError, match="200 or more"):
        _resolve_plugin_param(_DABridge(lots, many), "EQ", "Gain")


def test_display_matches_units_and_words():
    from neocp.tools.plugins import _display_matches as m
    assert not m("100 Hz", "100 kHz") and not m("Band 1 On", "Band 1 Off") and not m("2:1", "2:4")
    assert m("1.2 kHz", "1200 Hz") and m("2:1", "2.0:1") and m("-30", "-30.0 dB")


class _BankFake:
    """Bank mirror over a list of track names: pages of ``size`` tracks, per-track arm values."""

    def __init__(self, names, armed=(), size=2, move_ok=True, stale=None, page_names=None):
        self.names, self.armed, self.bank_size = list(names), set(armed), size
        self.bank_offset, self.move_ok, self.stale, self.page_names = 0, move_ok, stale or {}, page_names or {}
        self.moves = []

    def move_bank(self, page):
        self.moves.append(page)
        if not self.move_ok and page:
            return 0
        self.bank_offset = page * self.bank_size
        return page

    def ensure_track_in_bank(self, idx):
        self.move_bank(idx // self.bank_size)

    def bank_channels(self):
        page = self.bank_offset // self.bank_size
        names = self.page_names.get(page) or self.names[self.bank_offset:self.bank_offset + self.bank_size]
        return [{"bank_slot": i, "index": self.bank_offset + i, "name": n} for i, n in enumerate(names)]

    def value(self, key):  # the local copy: may be stale after a move
        slot = int(key[2:].split(".")[0])
        return self.stale.get(slot, 0.0)

    def read_values(self, keys):
        out = {}
        for k in keys:
            slot = int(k[2:].split(".")[0])
            name = self.bank_channels()[slot]["name"]
            out[k] = 1.0 if name in self.armed else 0.0
        return out


def _live(monkeypatch, names):
    from neocp.tools import common
    monkeypatch.setattr(common, "_live_titles", lambda b: names)


def _live_tracks(monkeypatch, chans):
    from neocp.tools import common
    monkeypatch.setattr(common, "_live_tracks", lambda b: chans)


def test_armed_tracks_read_directaccess_not_the_bank(monkeypatch):
    # the bank's cached values say nothing is armed (e.g. callbacks of a moved bank not in yet): DirectAccess wins
    from neocp.tools.notes import _armed_tracks
    _live_tracks(monkeypatch, [{"title": "A", "armed": False}, {"title": "B", "armed": False},
                               {"title": "C", "armed": None}, {"title": "E", "armed": True}])
    fake = _BankFake(["A", "B", "C", "E"], stale={0: 0.0, 1: 0.0})
    assert _armed_tracks(fake, 0) == (["E"], ["C"])
    assert fake.moves == []  # no bank movement at all


def test_armed_tracks_without_directaccess(monkeypatch):
    from neocp.tools.notes import _armed_tracks
    _live_tracks(monkeypatch, None)
    assert _armed_tracks(_BankFake(["A"], size=2), 0) == ([], [])  # whole project on one never-moved page
    with pytest.raises(CubaseError, match="cannot show"):
        _armed_tracks(_BankFake(["A", "B", "C"], size=2), 0)  # a full page: there may be more
    moved = _BankFake(["A"], size=2)
    moved.bank_generation = 1  # titles may be current while arm callbacks still belong to the old page
    with pytest.raises(CubaseError, match="cannot show"):
        _armed_tracks(moved, 0)


def test_recording_refuses_off_page_armed_track_in_mock(mock_bridge):
    b = mock_bridge
    b.link.mixer("on")
    b.link.mixer("arm 1")  # Bass: the bank mirror says not armed, Cubase (DirectAccess) says armed
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "armed:" in r["error"] and not b.link.notes
    b.link.mixer("arm ,")
    b.link.mixer("noarm 1")  # no channel's Record Enable is readable, the target's included
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "record state of 'Keys' is unknown" in r["error"] and not b.link.notes


def test_incomplete_directaccess_list_is_refused():
    from neocp.clients.directaccess import ChannelListIncomplete, _da_channels

    class R:
        def request(self, op, **kw):
            return {"channels": [{"id": 1, "title": "A", "type": "AudioChannel"}], "total": 1500}
    with pytest.raises(ChannelListIncomplete):
        _da_channels(R())


def test_bank_page_mismatch_after_move_is_refused(monkeypatch):
    from neocp.tools.common import _validate_bank
    names = ["A", "B", "C", "D"]
    _live(monkeypatch, names)
    fake = _BankFake(names, page_names={1: ["D", "C"]})  # page 1 in the wrong order
    _validate_bank(fake)  # page 0 is fine
    fake.move_bank(1)
    with pytest.raises(CubaseError, match="do not match"):
        _validate_bank(fake)


def test_move_bank_runs_the_validator(mock_bridge):
    def bad():
        raise CubaseError("page does not match")
    mock_bridge.bank_validator = bad
    with pytest.raises(CubaseError, match="does not match"):
        mock_bridge.move_bank(0)


def test_select_index_keeps_target_identity(mock_bridge, monkeypatch):
    from neocp.tools import common
    names = [c["name"] for c in mock_bridge.bank_channels()]
    monkeypatch.setattr(common, "_live_titles", lambda b: [names[1], names[0]] + names[2:])  # Cubase: swapped
    with pytest.raises(CubaseError, match="does not match|the MIDI Remote bank shows"):
        common._select_index(mock_bridge, 0)


def test_da_selected_states(monkeypatch, mock_bridge):
    from neocp.clients.directaccess import ChannelListIncomplete
    from neocp.outcome import Check
    from neocp.tools import common

    def raise_(e):
        def f(b):
            raise e
        return f
    monkeypatch.setattr(common, "_mixer_tracks", raise_(CubaseError("unknown op da_channels")))
    assert common._da_selected(mock_bridge, "Keys") is Check.REJECTED  # DirectAccess offered: a failure, not absence
    monkeypatch.setitem(mock_bridge.info.setdefault("features", {}), "direct_access", False)
    assert common._da_selected(mock_bridge, "Keys") is Check.UNAVAILABLE
    monkeypatch.setitem(mock_bridge.info["features"], "direct_access", True)
    monkeypatch.setattr(common, "_mixer_tracks", raise_(ChannelListIncomplete("partial")))
    assert common._da_selected(mock_bridge, "Keys") is Check.REJECTED
    monkeypatch.setattr(common, "_mixer_tracks", lambda b: [{"title": "Drums", "selected": True}])
    assert common._da_selected(mock_bridge, "Keys") is Check.REJECTED  # contradicts: no fallback to the mirror


class _CursorFake:
    def __init__(self, fmt="Bars+Beats", fmt2=None, answer=lambda pos: pos, key="cursor"):
        self.transport = {"cursor_format": fmt, "cursor2_format": fmt2, "cursor": "1. 1. 1.  0", "cursor2": None}
        self.answer, self.sent = answer, []

    def request(self, op, **kw):
        self.sent.append(kw)
        key = "cursor2" if kw.get("display") == "secondary" else "cursor"
        self.transport[key] = self.answer(kw["value"])
        return {}

    def wait_for(self, pred, timeout=1.0):
        return pred()


def test_locate_verified_requires_a_comparable_position():
    from neocp.clients.transport import _locate_verified
    assert _locate_verified(_CursorFake(), "cursor", 5) == "5.1.1.0"
    for answer in (lambda p: "00:00:08:00", lambda p: "", lambda p: "4. 1. 1.  0", lambda p: None):
        with pytest.raises(CubaseError, match="did not verifiably move"):
            _locate_verified(_CursorFake(answer=answer), "cursor", 5)
    sec = _CursorFake(fmt="Timecode", fmt2="Bars+Beats")
    assert _locate_verified(sec, "cursor", 5) == "5.1.1.0" and sec.sent[-1]["display"] == "secondary"


def test_recording_needs_known_transport_before_any_change(mock_bridge):
    b = mock_bridge
    b.link.mixer("on")
    b.state.pop(b.key_to_id["transport.cycle"], None)
    before = b.channel_title("sel")
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "has not reported its cycle" in r["error"] and not b.link.notes
    assert b.channel_title("sel") == before  # selection untouched


def test_cancelled_take_is_not_quantized(mock_bridge, monkeypatch):
    from neocp.tools import notes as N
    real = N.threading.Thread

    def thread(target, daemon):
        def run():
            for ev in list(N._active_stops):
                ev.set()
            target()
        return real(target=run, daemon=daemon)
    monkeypatch.setattr(N.threading, "Thread", thread)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0, quantize_after=True)
    assert r["outcome"] == "cancelled" and r["quantized"] is False
    assert not [e for e in executed(mock_bridge) if "Quantize" in e]


def test_failed_stop_skips_quantize_and_reports(mock_bridge, monkeypatch):
    from neocp.tools import notes as N
    real = N._restore_after_recording

    def restore(*a, **kw):
        out = real(*a, **kw)
        out["problems"].append("stop: Cubase still reports recording after stop")
        out["recording_stopped"] = False
        return out
    monkeypatch.setattr(N, "_restore_after_recording", restore)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0, quantize_after=True)
    assert r["outcome"] == "partial" and r["quantized"] is False
    assert any("Quantize was skipped" in p for p in r["problems"])


def test_send_failure_reports_notes_sent_and_cleanup(mock_bridge, monkeypatch):
    link = mock_bridge.link
    real, count = link.send_note, {"n": 0}

    def send(kind, ch, pitch, vel):
        if kind == "on":
            count["n"] += 1
            if count["n"] == 2:
                raise OSError("port gone")
        return real(kind, ch, pitch, vel)
    monkeypatch.setattr(link, "send_note", send)
    two = NOTES + [{"pitch": "E4", "start": 0.5, "duration": 0.5, "velocity": 100}]
    r = call(S.record_notes_to_track, "Keys", two, speed=4.0)
    assert "port gone" in r["error"] and r["outcome"] == "failed" and r["notes_sent"] == 1
    assert r["record_arm_now"] is not None and "cycle_now" in r


def test_calibration_restores_write_even_when_fader_restore_fails(mock_bridge, monkeypatch):
    from neocp.tools import automation as A
    b = mock_bridge
    b.set_flag("ch0.awrite", True)
    real_saw, real_flag = b.set_and_wait, b.set_flag
    calls = []

    def saw(key, value, **kw):
        raise CubaseError("fader stuck")
    monkeypatch.setattr(b, "set_and_wait", saw)
    monkeypatch.setattr(b, "set_flag", lambda k, on, **kw: (calls.append((k, on)), real_flag(k, on, **kw))[1])
    A._calib.clear()
    with pytest.raises(CubaseError) as e:
        A._calibrate(b, "ch0.volume", "volume", points=8)
    assert ("ch0.awrite", True) in calls  # attempted although the fader restore raised
    assert "fader" in " ".join(e.value.details["cleanup_problems"])
    assert not A._calib


def test_calibration_coverage_rules():
    from neocp.tools.automation import _calibration_problem
    good = [(-60 + i * 2.0, i / 36) for i in range(37)]
    assert _calibration_problem(good, 36) is None
    assert "too few" in _calibration_problem(good[::3], 36)
    assert "ends" in _calibration_problem(good[4:], 36)
    bumpy = [(v + (3 if i == 30 else 0), x) for i, (v, x) in enumerate(good)]
    assert "not smooth" in _calibration_problem(bumpy, 36)


def test_unconfirmed_writes_in_errors_and_without_prior_bridge(mock_bridge, monkeypatch):
    from neocp import app
    from neocp.tools import mixer
    monkeypatch.setattr(app, "_bridge", None)  # the tool call creates the bridge itself
    monkeypatch.setattr(mixer, "bridge", lambda: mock_bridge)
    monkeypatch.setattr(mock_bridge, "set", lambda k, v, **kw: None)  # Cubase never echoes
    r = call(S.set_track_state, "Drums", mute=True)
    assert "error" in r and "ch0.mute" in r["unconfirmed_writes"]


def test_set_and_wait_judges_the_final_value(mock_bridge, monkeypatch):
    b = mock_bridge
    real_get = b.get
    monkeypatch.setattr(b, "get", lambda k: {**real_get(k), "value": 0.9} if k == "ch0.pan" else real_get(k))
    assert b.set_and_wait("ch0.pan", 0.25)["confirmed"] is False


def test_snapshot_with_unknown_slot_is_never_identical(mock_bridge, monkeypatch):
    from neocp.tools import snapshots
    mock_bridge.link.mixer("on")
    call(S.select_track, "Drums")
    saved = call(S.plugin_snapshot, "t")
    real = snapshots._plugin_slots
    monkeypatch.setattr(snapshots, "_plugin_slots",
                        lambda b, t: real(b, t) + [{"id": 999, "section": "Inserts", "title": "9", "plugin": None,
                                                    "children": 2}])
    d = call(S.plugin_snapshot_diff, saved["saved_to"])
    assert d["identical"] is False and d["unknown_slots_now"]


def test_snapshot_duplicate_positions_are_rejected(tmp_path):
    from neocp.tools.snapshots import _load_snapshot
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"format": 2, "chain": [
        {"plugin": "A", "position": 1, "params": []}, {"plugin": "B", "position": 1, "params": []}]}))
    with pytest.raises(ValueError, match="more than once"):
        _load_snapshot(p)


def test_listening_restores_solo_when_stop_fails(mock_bridge, monkeypatch):
    import numpy as np
    from neocp import capture
    from neocp.tools import listening as L

    class Rec:
        device_name = "x"

        def __init__(self, *a, **k):
            pass

        def start(self):
            return self

        def close(self):
            pass

        def stop(self):
            raise OSError("device lost")
    monkeypatch.setattr(capture, "Recorder", Rec)
    r = call(S.listen_to_cubase, start_bar=1, bars=0.25, solo_track="Bass")
    assert "error" in r and any("recorder" in p for p in r["cleanup_problems"])
    assert mock_bridge.value("ch1.solo") == 0.0  # solo put back although closing the recorder failed



# ------------------------------------------------------------------ fourth review round

def test_bank_gap_cannot_shift_tracks(monkeypatch):
    from neocp.tools.common import _bank_matches
    fake = _BankFake(["A", "B", "C"], size=4, page_names={0: ["A", "", "B", "C"]})
    fake.bank_channels = lambda: [{"bank_slot": 0, "index": 0, "name": "A"}, {"bank_slot": 2, "index": 2, "name": "B"},
                                  {"bank_slot": 3, "index": 3, "name": "C"}]  # slot 1 empty or unreadable
    assert not _bank_matches(fake, ["A", "B", "C"])


def test_numeric_mixer_write_refused_on_bank_gap(mock_bridge, monkeypatch):
    from neocp.tools import common
    b = mock_bridge
    names = [c["name"] for c in b.bank_channels()]
    monkeypatch.setattr(common, "_live_titles", lambda bb: [names[0], "Hidden"] + names[1:])  # Cubase has one more
    r = call(S.set_track_pan, 2, 0.3)
    assert "error" in r and b.value("ch1.pan") != pytest.approx(0.65, abs=0.01)


def test_transient_directaccess_failure_is_not_unavailable(mock_bridge, monkeypatch):
    from neocp.outcome import Check
    from neocp.tools import common
    b = mock_bridge
    b.info.setdefault("features", {})["direct_access"] = True
    seq = iter([[{"title": "Drums", "selected": True}]])  # first: contradicting, then: timeout

    def tracks(bb):
        try:
            return next(seq)
        except StopIteration:
            raise CubaseError("timeout waiting for Cubase (da_channels)")
    monkeypatch.setattr(common, "_mixer_tracks", tracks)
    assert common._da_selected(b, "Keys") is Check.REJECTED
    assert common._da_selected(b, "Keys") is Check.REJECTED  # timeout: still no fallback
    real_title = b.channel_title
    monkeypatch.setattr(b, "channel_title", lambda pre: "Keys" if pre in ("sel", "ch2") else real_title(pre))
    # the selection mirror would say yes
    monkeypatch.setattr(common, "_checked_prefix", lambda bb, i: "ch2")
    monkeypatch.setattr(common, "_live_titles", lambda bb: None)
    monkeypatch.setattr(b, "select_track", lambda i, require_echo=True: "Keys")
    with pytest.raises(CubaseError) as e:
        common._select_index(b, 2, wait=0.3)
    assert "could not confirm" in str(e.value)


def test_composite_stops_after_partial_take(mock_bridge, monkeypatch):
    from neocp.tools import notes as N, producer as P
    calls = []
    monkeypatch.setattr(P, "_record_part", lambda *a, **k: (calls.append(a[0]), {"outcome": "partial"})[1])
    monkeypatch.setattr(P.set_loop_range, "__wrapped__", lambda *a, **k: calls.append("loop"))
    r = call(S.produce_song, tracks={"drums": "Drums", "bass": "Bass"}, create_tracks=False, listen_after=True,
             parts=["drums", "bass"])
    assert "loop" not in calls and len([c for c in calls if c != "loop"]) == 1 and "stopped" in r


def test_recording_stop_is_pressed_and_released(mock_bridge, monkeypatch):
    b = mock_bridge
    writes = []
    real = b.set
    monkeypatch.setattr(b, "set", lambda k, v, **kw: (writes.append((k, v)), real(k, v))[1])
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert r["outcome"] == "completed"
    stops = [v for k, v in writes if k == "transport.stop"]
    assert stops[:2] == [1.0, 0.0]


def test_record_write_that_raised_is_still_cleaned_up(mock_bridge, monkeypatch):
    b = mock_bridge
    real = b.set

    def flaky(k, v, **kw):
        if k == "transport.record" and v == 1.0:
            real(k, v)
            raise OSError("port hiccup")  # Cubase may have received it
        return real(k, v)
    monkeypatch.setattr(b, "set", flaky)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "port hiccup" in r["error"] and r["recording_stopped"] is True and _flag_rec(b) is False


def _flag_rec(b):
    v = b.value("transport.record")
    return None if v is None else v > 0.5


def test_unknown_slot_blocks_inferred_moves():
    from neocp.tools.snapshots import _match_chain
    saved = [{"plugin": "Compressor", "position": 0, "params": []}]
    now = [{"plugin": None, "position": 0, "occupancy": "unknown", "params": []},
           {"plugin": "Compressor", "position": 1, "params": []}]
    assert _match_chain(saved, now)[0][2] == "ambiguous"
    assert _match_chain(saved, now[1:])[0][2] == "moved"


def test_display_matches_modifiers_and_signs():
    from neocp.tools.plugins import _display_matches as m
    assert not m("1/4", "1/4 T") and not m("1/4", "1/4.") and not m("-inf dB", "+inf dB")
    assert not m("-30", "-30.0 dB Auto") and m("1/4 D", "1/4 D") and m("-30", "-30.0 dB")


def test_calibration_needs_fresh_settled_displays(mock_bridge, monkeypatch):
    b = mock_bridge
    monkeypatch.setattr(b, "settle_display", lambda *a, **k: False)
    with pytest.raises(CubaseError, match="did not settle"):
        b.write_and_read_display("ch0.volume", 0.3, require_fresh=True)
    monkeypatch.setattr(b, "display_count", lambda key: None)  # script without display counters
    with pytest.raises(CubaseError, match="no display counters"):
        b.write_and_read_display("ch0.volume", 0.3, require_fresh=True)


def test_automation_needs_confirmed_playback(mock_bridge, monkeypatch):
    b = mock_bridge
    real = b.set
    monkeypatch.setattr(b, "set", lambda k, v, **kw: None if k == "transport.play" else real(k, v))  # play ignored
    r = call(S.write_automation, "Bass", target="pan", start_bar=2, bars=0.25, start=-1, end=1)
    assert "did not report playback" in r["error"] and r["values_sent"] == 0
    assert r["automation_write_now"] is False and r["automation_read_now"] is True


def test_late_echo_is_flushed_with_a_ping(mock_bridge, monkeypatch):
    # an echo the script only flushes on an incoming message still arrives within the wait
    b = mock_bridge
    real_set, real_req = b.set, b.request
    held = {}
    monkeypatch.setattr(b, "set", lambda k, v, **kw: held.update({k: v}) if k == "ch0.awrite" else real_set(k, v))

    def req(op, **kw):
        if op == "ping" and held:
            real_set("ch0.awrite", held.pop("ch0.awrite"))
        return real_req(op, **kw)
    monkeypatch.setattr(b, "request", req)
    assert b.set_flag("ch0.awrite", True)["confirmed"] is True
    b.set_flag("ch0.awrite", False)


# ------------------------------------------------------------------ round 5

def test_unreadable_selection_refuses_clear_automation(mock_bridge, monkeypatch):
    # Bass and Keys are selected; Cubase does not report Keys' Selected state: the command would clear both
    from neocp.clients import directaccess as D
    b = mock_bridge
    b.link.mixer("on")
    b.link.mixer("sel 1,2")
    real = D._da_channels

    def chans(bb):
        out = [dict(c) for c in real(bb)]
        for c in out:
            if c.get("title") == "Keys":
                c["selected"] = None
        return out
    monkeypatch.setattr(D, "_da_channels", chans)
    real_params = D.DirectAccess.params
    monkeypatch.setattr(D.DirectAccess, "params", lambda self, **kw: (
        {"params": []} if kw.get("filter") == "selected" else real_params(self, **kw)))
    r = call(S.clear_automation, "Bass", confirm=True)
    assert "is selected" in r["error"] and "nothing was changed" in r["error"]
    assert "Automation/Delete Automation of Selected Tracks" not in executed(b)


def test_selected_channels_needs_a_positive_state(monkeypatch):
    from neocp.clients import directaccess as D
    chans = [{"id": 1, "title": "A", "type": "AudioChannel", "selected": True},
             {"id": 2, "title": "B", "type": "AudioChannel", "selected": None},
             {"id": 3, "title": "Out", "type": "OutputChannel", "selected": None}]
    monkeypatch.setattr(D, "_da_channels", lambda b: chans)
    answers = {2: {"params": [{"title": "Selected", "value": 0.0}]}, 3: {"params": []}}
    monkeypatch.setattr(D.DirectAccess, "params", lambda self, **kw: answers[kw["object_id"]])
    assert D._selected_channels(object()) == ["A"]  # B reported off, the output bus has no Selected state
    answers[2] = {"params": []}
    with pytest.raises(D.SelectionUnknown):
        D._selected_channels(object())

    def fail(self, **kw):
        raise CubaseError("timeout")
    monkeypatch.setattr(D.DirectAccess, "params", fail)
    with pytest.raises(D.SelectionUnknown):
        D._selected_channels(object())


def test_da_channels_timeout_is_not_a_missing_op():
    from neocp.clients.directaccess import _da_channels
    used = []

    class R:
        def request(self, op, **kw):
            used.append(op)
            if op == "da_channels":
                raise CubaseError("timeout waiting for da_channels")
            return {"kids": [], "children": 0}
    with pytest.raises(CubaseError, match="timeout"):
        _da_channels(R())
    assert used == ["da_channels"]


def test_old_script_tree_fallback_refuses_a_short_list():
    from neocp.clients.directaccess import ChannelListIncomplete, _da_channels

    class R:
        def request(self, op, **kw):
            if op == "da_channels":
                raise CubaseError("unknown op da_channels")
            return {"kids": [{"id": 1, "title": "A", "type": "AudioChannel"}], "children": 3}
    with pytest.raises(ChannelListIncomplete):
        _da_channels(R())


def test_follow_selection_arm_is_restored(mock_bridge, monkeypatch):
    # "record enable follows selection": selecting the target arms it, so its original (off) state is the one
    # read before the selection and restored afterwards
    from neocp.tools import notes as N
    b = mock_bridge
    real = N._select_index

    def select_and_arm(bb, idx):
        out = real(bb, idx)
        bb.set_flag(f"ch{idx}.rec", True)
        return out
    monkeypatch.setattr(N, "_select_index", select_and_arm)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert r["notes_sent"] == 1 and "problems" not in r
    assert b.value("ch2.rec") == 0.0


def test_write_automation_establishes_transport_first(mock_bridge, monkeypatch):
    b = mock_bridge
    seen = []
    real_cmd = b.command
    monkeypatch.setattr(b, "command", lambda *a, **k: (seen.append(a), real_cmd(*a, **k))[1])
    b.set_flag("transport.record", True)
    r = call(S.write_automation, "Bass", target="pan", start_bar=2, bars=0.25, start=-1, end=1)
    assert "is recording" in r["error"] and not seen
    b.set_flag("transport.record", False)
    b.state.pop(b.key_to_id["transport.play"], None)
    r = call(S.write_automation, "Bass", target="pan", start_bar=2, bars=0.25, start=-1, end=1)
    assert "transport state" in r["error"] and not seen
    b.set_flag("transport.play", True)
    real_set = b.set
    monkeypatch.setattr(b, "set", lambda k, v, **kw: None if k == "transport.stop" else real_set(k, v))  # Stop ignored
    r = call(S.write_automation, "Bass", target="pan", start_bar=2, bars=0.25, start=-1, end=1)
    assert "did not report the transport stopped" in r["error"]
    assert not [c for c in seen if "Automation Mode" in str(c)]


def test_decimal_comma_is_not_a_thousands_separator():
    from neocp.tools.plugins import _display_matches
    assert not _display_matches("0,125 s", "125 s") and _display_matches("0,125 s", "0.125 s")
    assert not _display_matches("1,250 Hz", "1250 Hz")  # either reading is possible: never confirmed
    assert not _display_matches("1250 Hz", "1,250 Hz")
    assert _display_matches("1,250,000", "1250000") and _display_matches("1,5 dB", "1.5 dB")


def test_calibration_without_display_counters_changes_nothing(mock_bridge, monkeypatch):
    from neocp.tools import automation
    b = mock_bridge
    automation._calib.clear()
    writes = []
    real_set = b.set
    monkeypatch.setattr(b, "set", lambda k, v, **kw: (writes.append(k), real_set(k, v))[1])
    monkeypatch.setattr(b, "display_count", lambda key: None)
    with pytest.raises(CubaseError, match="display counters"):
        automation._calibrate(b, "ch1.volume", "volume")
    assert not writes


# ------------------------------------------------------------------ round 6

def test_target_arm_is_checked_through_directaccess_before_record(mock_bridge):
    # the bank mirror shows Keys armed, DirectAccess does not: nothing may be recorded
    b = mock_bridge
    b.link.mixer("on")
    b.link.mixer("armsync 0")
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert "record-armed" in r["error"] and r["outcome"] == "failed" and not b.link.notes
    assert not [e for e in executed(b) if "Quantize" in e]


def test_target_disarm_is_checked_through_directaccess(mock_bridge, monkeypatch):
    # recording starts normally; afterwards the bank write no longer reaches what DirectAccess reports
    b = mock_bridge
    b.link.mixer("on")
    real = b.set

    def setter(k, v, **kw):
        if k == "transport.record" and v == 1.0:
            b.link.mixer("armsync 0")
        return real(k, v)
    monkeypatch.setattr(b, "set", setter)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0, quantize_after=True)
    assert r["outcome"] == "partial" and r["quantized"] is False
    assert any(p.startswith("record arm:") for p in r["problems"])
    assert r["record_arm_now"] is True  # what Cubase reports, not the mirror (which says off)


def test_target_originally_armed_stays_armed(mock_bridge):
    b = mock_bridge
    b.link.mixer("on")
    b.set_flag("ch2.rec", True)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert r["outcome"] == "completed" and r["record_arm_now"] is True and b.value("ch2.rec") == 1.0
    b.set_flag("ch2.rec", False)


def test_tree_fallback_keeps_instrument_channels_and_needs_a_count():
    from neocp.clients.directaccess import ChannelListIncomplete, _da_channels
    tree = {"children": 2, "kids": [{"id": 1, "title": "A", "type": "AudioChannel"},
                                    {"id": 2, "title": "Synth", "type": "Synth"}]}

    class R:
        def request(self, op, **kw):
            if op == "da_channels":
                raise CubaseError("unknown op da_channels")
            return tree
    assert [c["title"] for c in _da_channels(R())] == ["A", "Synth"]
    del tree["children"]  # the script could not read the child count
    with pytest.raises(ChannelListIncomplete):
        _da_channels(R())


def test_ignored_stop_leaves_selection_alone_for_selection_targets(mock_bridge, monkeypatch):
    from neocp.tools import automation as A
    b = mock_bridge
    b.set_flag("transport.play", True)
    selected = []
    monkeypatch.setattr(A, "_select_index", lambda bb, idx: selected.append(idx))
    real = b.set
    monkeypatch.setattr(b, "set", lambda k, v, **kw: None if k == "transport.stop" else real(k, v))  # Stop ignored
    for target in ("qc0", "plugin:Compressor/Ratio"):
        r = call(S.write_automation, "Bass", target=target, start_bar=2, bars=0.25, start=0, end=1)
        assert "did not report the transport stopped" in r["error"]
    assert not selected


def test_selftest_restores_the_metronome(mock_bridge, monkeypatch):
    b = mock_bridge
    b.set_flag("transport.metronome", False)
    r = call(S.run_selftest)
    t = next(x for x in r["results"] if x["test"] == "transport toggle")
    assert t["status"] == "ok" and b.value("transport.metronome") == 0.0
    real = b.set_flag
    calls = []

    def flaky(key, on, timeout=3.0):
        calls.append(on)
        if key == "transport.metronome" and len(calls) == 2:  # the restore is not confirmed
            raise CubaseError("Cubase did not switch transport.metronome off within 3 s")
        return real(key, on, timeout)
    monkeypatch.setattr(b, "set_flag", flaky)
    r = call(S.run_selftest)
    t = next(x for x in r["results"] if x["test"] == "transport toggle")
    assert t["status"] == "FAIL" and "metronome" in t["detail"]


# ------------------------------------------------------------------ round 7

def _cleanup_phase(b, monkeypatch):
    phase = {"cleanup": False}
    real_press = b.press

    def press(key, *a, **k):
        if key == "transport.stop":
            phase["cleanup"] = True
        return real_press(key, *a, **k)
    monkeypatch.setattr(b, "press", press)
    return phase


def test_unknown_final_arm_state_is_a_cleanup_failure(mock_bridge, monkeypatch):
    from neocp.tools import notes as N
    b = mock_bridge
    b.link.mixer("on")
    phase = _cleanup_phase(b, monkeypatch)
    real = N._target_armed
    monkeypatch.setattr(N, "_target_armed", lambda bb, i, p: None if phase["cleanup"] else real(bb, i, p))
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0, quantize_after=True)
    assert r["outcome"] == "partial" and r["quantized"] is False and r["record_arm_now"] is None
    assert any(p.startswith("record arm:") and "unknown" in p for p in r["problems"])


def test_mismatching_final_arm_state_is_a_cleanup_failure(mock_bridge, monkeypatch):
    from neocp.tools import notes as N
    b = mock_bridge
    b.link.mixer("on")
    phase = _cleanup_phase(b, monkeypatch)
    real = N._target_armed
    monkeypatch.setattr(N, "_target_armed", lambda bb, i, p: True if phase["cleanup"] else real(bb, i, p))
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert r["outcome"] == "partial" and r["record_arm_now"] is True
    assert any(p.startswith("record arm:") for p in r["problems"])


def test_transient_directaccess_failure_in_cleanup_still_restores(mock_bridge, monkeypatch):
    from neocp.tools import notes as N
    b = mock_bridge
    b.link.mixer("on")
    phase = _cleanup_phase(b, monkeypatch)
    real = N._target_armed
    fails = {"n": 0}

    def flaky(bb, i, p):
        if phase["cleanup"] and fails["n"] == 0:
            fails["n"] += 1
            raise CubaseError("timeout waiting for da_channels")
        return real(bb, i, p)
    monkeypatch.setattr(N, "_target_armed", flaky)
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    assert fails["n"] == 1  # the first cleanup read failed, the write was still sent and then confirmed
    assert r["outcome"] == "completed" and r["record_arm_now"] is False and b.value("ch2.rec") == 0.0
