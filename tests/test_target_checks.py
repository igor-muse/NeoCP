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
    monkeypatch.setattr(mock_bridge, "set", lambda key, value: None)  # the write never reaches Cubase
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
    monkeypatch.setattr(b, "set", lambda key, value: None)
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
    b.set = lambda key, value: (seen.append((key, value, b.value("transport.cycle"))), real_set(key, value))[1]
    r = call(S.record_notes_to_track, "Keys", NOTES, speed=4.0)
    del b.set
    assert r["notes_sent"] == 1 and "problems" not in r
    assert [c for k, v, c in seen if k == "transport.record" and v == 1.0] == [0.0]  # cycle off while recording
    assert b.value("ch2.rec") == 0.0 and b.value("transport.cycle") == 1.0  # arm and cycle restored


def test_recording_stops_when_record_does_not_start(mock_bridge, monkeypatch):
    b = mock_bridge
    real_set = b.set
    monkeypatch.setattr(b, "set", lambda key, value: None if key == "transport.record" else real_set(key, value))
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
        if op == "da_params":
            return {"params": [p for p in self.params if kw["filter"].lower() in p["title"].lower()]}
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
    b.set = lambda key, value: (seen.append(key), real_set(key, value))[1]
    r = call(S.record_notes_to_track, "Keys", NOTES, start_bar=9, speed=4.0)
    del b.set
    assert r["notes_sent"] == 1 and "transport.cycle" not in seen


# ------------------------------------------------------------------ second review round

def test_recording_refuses_unknown_arm_state(mock_bridge):
    b = mock_bridge
    b.state.pop(b.key_to_id["ch0.rec"], None)  # Cubase never reported Drums' record enable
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
    monkeypatch.setattr(b, "set", lambda key, value: None if key == "transport.record" else real_set(key, value))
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
    monkeypatch.setattr(b, "set", lambda key, value: None)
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
