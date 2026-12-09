"""Review PR 3 (edits and renders): time model, report provenance, file safety, render identity, cleanup."""
import json
import os
import time
from pathlib import Path

import numpy as np
import pytest

from neocp import server as S
from neocp.tools import editing as ED


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


# ----------------------------------------------------------------------------- M-10: time model

class _TBridge:
    """Transport and cursor of a Cubase whose secondary display shows `secondary(bar)` for the primary bar."""

    def __init__(self, secondary, fmt="Seconds", tempo=120.0):
        self.secondary, self.fmt = secondary, fmt
        self.transport = {"tempo": tempo, "cursor_format": "Bars+Beats", "cursor2_format": fmt,
                          "cursor": "1. 1. 1.   0", "cursor2": secondary(1.0)}
        self.sent = []

    def request(self, op, timeout=5.0, **p):
        from neocp.clients.transport import _bar_of
        self.sent.append(p)
        if p.get("locator") == "cursor" and p.get("display") == "secondary":
            bar = self.bar_at_text(p["value"])
            if bar is not None:  # Cubase moves the cursor to that time and shows it on both displays
                self.transport["cursor"] = _bars_text(bar)
                self.transport["cursor2"] = self.secondary(bar)
            return {}
        if p.get("locator") == "cursor":
            self.transport["cursor"] = p["value"]
            self.transport["cursor2"] = self.secondary(_bar_of(p["value"], 4))
        return {}

    def bar_at_text(self, text):
        """The bar Cubase shows for a time typed into the Seconds display (the secondary mapping inverted)."""
        from neocp.clients.transport import _pos_value
        want = _pos_value(text, 4)
        if not want or want[0] != "s":
            return None

        def secs(bar):
            v = _pos_value(self.secondary(bar), 4)
            return v[1] if v and v[0] == "s" else None
        lo, hi = 1.0, 2000.0
        if secs(lo) is None:
            return None
        for _ in range(60):
            mid = (lo + hi) / 2
            if secs(mid) is None:
                return None
            if secs(mid) < want[1]:
                lo = mid
            else:
                hi = mid
        return round(hi * 1920) / 1920  # a tick

    def wait_for(self, pred, timeout):
        return bool(pred())


def _bars_text(bar):
    ticks = int(round((bar - 1) * 1920))
    b_, r = divmod(ticks, 1920)
    be, r = divmod(r, 480)
    six, tk = divmod(r, 120)
    return f"{b_ + 1}. {be + 1}. {six + 1}. {tk}"


def _secs(x):
    return f"0:{int(x // 60):02d}:{x % 60:06.3f}"


def test_timeline_model_and_check():
    from neocp.clients.timeline import Timeline, check_timeline
    tl = Timeline(120.0, 4)
    assert tl.bar_at(4.0) == 3.0 and tl.seconds_at(3.0) == 4.0 and tl.bars_for(1.0) == 0.5
    ok = _TBridge(lambda bar: _secs((bar - 1) * 2.0))
    r = check_timeline(ok, tl, [3.0, 10.5])
    assert r["check"] == "confirmed" and [p["cubase_s"] for p in r["points"]] == [4.0, 19.0]
    assert ok.transport["cursor"] == "1. 1. 1.   0"  # the cursor is put back
    # a tempo change at bar 5: Cubase places bar 10.5 elsewhere
    tempo_track = _TBridge(lambda bar: _secs((bar - 1) * 2.0 if bar <= 5 else 8.0 + (bar - 5) * 1.5))
    assert check_timeline(tempo_track, tl, [3.0, 10.5])["check"] == "rejected"
    # 3/4 project edited with beats_per_bar=4
    assert check_timeline(_TBridge(lambda bar: _secs((bar - 1) * 1.5)), tl, [3.0])["check"] == "rejected"
    other = _TBridge(lambda bar: "  1. 1. 1.   0", fmt="Bars+Beats")
    assert check_timeline(other, tl, [3.0])["check"] == "unavailable" and not other.sent


def test_require_timeline_refuses_unless_assumed():
    from neocp.clients.timeline import Timeline, TimelineMismatch, require_timeline
    tl = Timeline(120.0, 4)
    bars_only = _TBridge(lambda bar: "  1. 1. 1.   0", fmt="Bars+Beats")
    with pytest.raises(TimelineMismatch):
        require_timeline(bars_only, tl, [2.0], allow_unverified=False)
    assert require_timeline(bars_only, tl, [2.0], allow_unverified=True)["assumed"]
    wrong = _TBridge(lambda bar: _secs((bar - 1) * 1.5))
    with pytest.raises(TimelineMismatch):
        require_timeline(wrong, tl, [3.0], allow_unverified=True)  # a mismatch is never assumed away


def test_seconds_edit_refused_when_cubase_places_bars_elsewhere(mock_bridge, monkeypatch, lock_sim):
    """M-10: the mock project runs at 120 BPM in 4/4; edited as 3/4 the seconds land on other bars."""
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False, beats_per_bar=3)
    assert "other times" in r["error"] and r["timeline_check"]["check"] == "rejected"
    assert mock_bridge.link.query()["executed"][n0:] == []
    # bars need no conversion and no check
    r = call(S.edit_range, 2.0, 3.0, "split", track="Test", dry_run=False, unit="bars", fade_ms=0)
    assert r["done"] == 1 and "timeline_check" not in r


def test_seconds_edit_needs_a_seconds_display(mock_bridge, monkeypatch, lock_sim):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()
    mock_bridge.transport["cursor2_format"] = "Bars+Beats"
    mock_bridge.transport["cursor2"] = "1. 1. 1.   0"
    mock_bridge.link._w("secs off")
    r = call(S.edit_range, 2.0, 4.0, "split", track="Test", dry_run=False, fade_ms=0)
    assert "Seconds" in r["error"] and "Edit/Split Range" not in mock_bridge.link.query()["executed"]
    r = call(S.edit_range, 2.0, 4.0, "split", track="Test", dry_run=False, fade_ms=0, assume_constant_tempo=True)
    assert r["done"] == 1 and r["timeline_check"]["assumed"]


def test_positions_keep_tick_precision():
    from neocp.clients.transport import _bar_of, _locate_step

    class B:
        transport = {"cursor_format": "Timecode", "cursor2_format": "Bars+Beats"}
    step = _locate_step(B(), "cursor", 2.0 + 1.0 / 4 / 480 * 7, beats_per_bar=4)  # 7 ticks after bar 2
    assert step == ["t", "cursor", "2.1.1.7", "secondary"]
    assert _bar_of("402. 3. 2. 60", 4) == pytest.approx(402 + (2 * 480 + 120 + 60) / 1920)


def test_fit_refuses_a_report_across_a_tempo_change():
    ph = [{"t_s": t, "end_s": t + 1, "bar": 1 + t / 2.0} for t in (0.0, 4.0, 8.0)]
    ph.append({"t_s": 12.0, "end_s": 13.0, "bar": 1 + 8 / 2.0 + 4 / 1.5})  # faster after 8 s
    with pytest.raises(ValueError, match="one tempo"):
        ED._fit_bars(ph)


# ----------------------------------------------------------------------------- M-12: provenance

PHRASES = [{"t_s": 0.0, "end_s": 3.0, "bar": 1.5}, {"t_s": 3.5, "end_s": 6.0, "bar": 3.25},
           {"t_s": 9.0, "end_s": 12.0, "bar": 6.0}, {"t_s": 17.0, "end_s": 20.0, "bar": 10.0}]


def _report(path, **prov):
    data = {"all_events": {"phrases": PHRASES}}
    if prov is not None:
        data["provenance"] = {"schema": 2, "created_at": time.time(), **prov}
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_report_provenance_must_match(mock_bridge, tmp_path, monkeypatch):
    from neocp.tools import journal as J
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    d = Path(os.environ["NEOCP_EXPORT_DIR"])
    d.mkdir(parents=True, exist_ok=True)
    old = d / "voice_report_old.json"
    old.write_text(json.dumps({"all_events": {"phrases": PHRASES}}), encoding="utf-8")
    assert "no provenance" in call(S.shorten_pauses)["error"]              # newest, unnamed: refused
    assert call(S.shorten_pauses, report=str(old))["count"] == 2           # named explicitly: used
    _report(d / "voice_report_other.json", project="Other", track="Test")
    assert "project 'Other'" in call(S.shorten_pauses)["error"]
    assert call(S.shorten_pauses, ignore_stale=True)["count"] == 2
    _report(d / "voice_report_voice.json", project="Proj", track="Voice")
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    assert "about track 'Voice'" in call(S.shorten_pauses, track="Test")["error"]
    monkeypatch.setattr(J, "_project", lambda: None)
    assert "cannot be identified" in call(S.shorten_pauses)["error"]


def test_staleness_uses_the_report_time_not_the_file_time(tmp_path, monkeypatch):
    """M-12: a report copied later (new mtime) still counts from when it was made."""
    from neocp.tools import journal as J
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    rep = _report(tmp_path / "r.json", project="Proj", track="Test")
    data = json.loads(rep.read_text())
    data["provenance"]["created_at"] = time.time() - 50
    rep.write_text(json.dumps(data))
    J.record("edit_range", "Test", "delete_time", [2, 3])
    assert J.stale_report(rep, "Test")  # the file is newer than the edit, the report is not
    # entries of an unknown project count for staleness, never for what was done in this project
    monkeypatch.setattr(J, "_project", lambda: None)
    J.record("edit_range", "Test", "delete_time", [5, 6])
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    assert len(J.entries("Test")) == 1 and len(J.shifts_after(0, "Test")) == 2


def test_level_voice_checks_staleness_for_an_index(mock_bridge, tmp_path, monkeypatch):
    """M-12: track given as an index was not checked against time-moving edits."""
    from neocp.tools import journal as J
    from neocp.tools import voice as TV
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    monkeypatch.setattr(TV, "_source_track", lambda b, t: ("Test", 0))
    J.record("shorten_pauses", "Test", "shorten_pauses", [2, 3])
    wav = tmp_path / "v.wav"
    import soundfile as sf
    sf.write(str(wav), np.zeros(8000, dtype=np.float32), 8000)
    r = call(S.level_voice, 0, 0.0, 1.0, source_file=str(wav), method="event_gain")
    assert "raw recording" in r["error"]


def test_voice_report_saves_provenance(tmp_path, monkeypatch):
    import soundfile as sf
    from neocp.tools import journal as J
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    wav = tmp_path / "v.wav"
    t = np.arange(8000 * 4) / 8000
    sf.write(str(wav), (0.1 * np.sin(2 * np.pi * 200 * t)).astype(np.float32), 8000)
    r = call(S.voice_report, path=str(wav), track="Voice")
    prov = json.loads(Path(r["saved_to"]).read_text())["provenance"]
    assert prov["project"] == "Proj" and prov["track"] == "Voice" and prov["source"]["name"] == "v.wav"
    assert prov["schema"] == J.REPORT_SCHEMA and prov["report_id"]


# ----------------------------------------------------------------------------- m-05: file names and writes

def test_saved_files_never_collide(tmp_path, monkeypatch):
    from neocp.tools.common import _save_json
    a = _save_json("voice_report", "same", {"n": 1})
    b = _save_json("voice_report", "same", {"n": 2})
    assert a != b and json.loads(Path(a).read_text()) == {"n": 1}
    assert not list(Path(a).parent.glob("*.tmp"))


def test_journal_forget_is_atomic_and_keeps_unreadable_lines(tmp_path, monkeypatch):
    from neocp.tools import journal as J
    monkeypatch.setattr(J, "_project", lambda: "P")
    J.record("fix_spot", "A", "gain", [1, 2])
    with J._path().open("a", encoding="utf-8") as f:
        f.write("{broken\n")
    J.record("fix_spot", "B", "gain", [1, 2])
    assert J.forget("A") == 1
    lines = J._path().read_text().splitlines()
    assert "{broken" in lines and len(lines) == 2
    # the OS lock file stays (the lock itself is released with its handle)


def test_file_lock_excludes_a_second_writer(tmp_path):
    from neocp.files import file_lock
    p = tmp_path / "j.jsonl"
    with file_lock(p):
        with pytest.raises(TimeoutError):
            with file_lock(p, timeout=0.2):
                pass
    with file_lock(p, timeout=0.2):
        pass


# ----------------------------------------------------------------------------- M-18: render identity

def test_project_dir_must_hold_the_open_project(tmp_path, monkeypatch):
    from neocp import render as R
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "Episode.cpr").write_text("")
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.delenv("NEOCP_PROJECT_DIR", raising=False)
    monkeypatch.setattr(R, "_open_project_name", lambda: "Episode")
    xml = tmp_path / "Defaults.xml"
    xml.write_text(f'<string name="Project" value="{other}"/>')
    monkeypatch.setattr(R, "_defaults_xml_candidates", lambda: [xml])
    with pytest.raises(FileNotFoundError, match="Episode"):
        R.project_dir()                       # the recorded folder is another project's: never a fallback
    with pytest.raises(FileNotFoundError, match="not the folder"):
        R.project_dir(str(other))
    assert R.project_dir(str(proj)) == proj
    monkeypatch.setattr(R, "_open_project_name", lambda: None)
    with pytest.raises(FileNotFoundError, match="pass project_dir"):
        R.project_dir()
    assert R.project_dir(str(other)) == other  # explicit, and nothing to compare it with


def test_render_file_must_be_the_only_new_one(tmp_path):
    from neocp import render as R
    import soundfile as sf
    before = R.audio_files(tmp_path)
    t0 = time.time()
    for n in ("a (R).wav", "b.wav"):
        sf.write(str(tmp_path / n), np.zeros(4000, dtype=np.float32), 8000)
    with pytest.raises(R.RenderFileError, match="2 audio files"):
        R.wait_new_file(tmp_path, before, t0, timeout=2.0, settle=0.2)
    one = tmp_path / "one"
    one.mkdir()
    before = R.audio_files(one)
    sf.write(str(one / "x.wav"), np.zeros(4000, dtype=np.float32), 8000)
    assert R.wait_new_file(one, before, t0, timeout=3.0, settle=0.2).name == "x.wav"


def test_unreadable_render_is_refused(tmp_path):
    from neocp import render as R
    bad = tmp_path / "x.wav"
    bad.write_bytes(b"RIFF" + b"\0" * 2000)
    with pytest.raises(R.RenderFileError):
        R.wait_readable(bad, timeout=0.6)


def test_render_dry_restores_every_insert_and_keeps_its_error(monkeypatch):
    """M-15: the render fails and the first bypass restore fails: the second slot is still restored, the
    render's own error is raised with the restore problem attached."""
    from neocp.bridge import CubaseError
    from neocp.tools import render as TR
    from neocp.tools import selfcheck as SC
    from neocp.tools import voice as TV
    from neocp.tools import common as C

    class B:
        transport = {"tempo": 120.0}
        writes = []

        def set_and_wait(self, key, v, strict=False):
            assert strict  # M-05 (round 1): bypass writes and restores must be confirmed
            if key == "sel.ins0.bypass" and v == 0.0:
                raise CubaseError("refused")
            self.writes.append((key, v))
    b = B()
    monkeypatch.setattr(C, "_select", lambda b_, n: None)
    monkeypatch.setattr(TV, "_insert_slots_with_plugins", lambda b_: [0, 1])
    monkeypatch.setattr("neocp.clients.mixer._flag", lambda b_, k: False)

    def boom(*a, **kw):
        raise CubaseError("render failed")
    monkeypatch.setattr(TR.render_range, "__wrapped__", boom)
    with pytest.raises(CubaseError, match="render failed") as e:
        SC.render_dry(b, "Voice", 2.0, 3.0, tag="before")
    assert ("sel.ins1.bypass", 0.0) in b.writes
    assert "insert 1" in e.value.details["cleanup_problems"][0]


def test_locator_restore_order_and_problems():
    from neocp.outcome import Cleanup
    from neocp.tools.render import _restore_locators

    class B:
        def __init__(self):
            self.transport = {"left": "2. 1. 1.   0", "right": "3. 1. 1.   0", "cursor": "2. 1. 1.   0"}
            self.order = []

        def request(self, op, locator, value, **kw):
            self.order.append(locator)
            if locator == "left" and value > self.transport["right"]:
                return {}  # Cubase refuses left past right: nothing changes
            self.transport[locator] = value
            return {}

        def wait_for(self, pred, t):
            return bool(pred())
    b = B()
    c = Cleanup()
    _restore_locators(b, {"left": "40. 1. 1.   0", "right": "48. 1. 1.   0", "cursor": None}, 4, c)
    assert b.order == ["right", "left"] and b.transport["left"] == "40. 1. 1.   0"
    assert c.problems == ["cursor locator: its position before the render was unknown, not restored"]


# ----------------------------------------------------------------------------- M-32: export

@pytest.fixture
def wav(tmp_path):
    import soundfile as sf
    t = np.arange(48000 * 3) / 48000
    p = tmp_path / "src.wav"
    sf.write(str(p), (0.5 * np.sin(2 * np.pi * 300 * t)).astype(np.float32), 48000, subtype="FLOAT")
    return str(p)


def test_export_never_overwrites_by_default(wav, tmp_path):
    from neocp import export as E
    with pytest.raises(ValueError, match="source file itself"):
        E.export(wav, wav, overwrite=True)
    out = str(tmp_path / "ep.wav")
    E.export(wav, out)
    with pytest.raises(ValueError, match="exists already"):
        E.export(wav, out)
    assert E.export(wav, out, overwrite=True, gain_db=-3)["gain_db"] == -3
    assert not [p for p in os.listdir(tmp_path) if ".part" in p or p.startswith(".")]


def test_export_clipping_is_a_policy_and_result_is_measured(wav, tmp_path):
    from neocp import export as E
    with pytest.raises(ValueError, match="would clip"):
        E.export(wav, str(tmp_path / "hot.wav"), gain_db=12.0, bit_depth=16)
    assert not (tmp_path / "hot.wav").exists()
    r = E.export(wav, str(tmp_path / "hot.wav"), gain_db=12.0, bit_depth=16, clip="clip")
    assert r["clipped_frames"] > 0 and any("clipped" in w for w in r["warnings"])
    # measured in the written file: clipped at 0 dBFS, while the estimate says +6
    assert r["result"]["sample_peak_dbfs"] <= 0.01 and r["result_estimate"]["true_peak_dbtp"] > 5
    f = E.export(wav, str(tmp_path / "float.wav"), gain_db=12.0, bit_depth=32)
    assert "clipped_frames" not in f and f["result"]["sample_peak_dbfs"] > 5


def test_failed_metadata_leaves_the_destination_untouched(wav, tmp_path, monkeypatch):
    from neocp import export as E
    out = tmp_path / "ep.mp3"
    out.write_bytes(b"old episode")

    def broken(*a, **kw):
        raise RuntimeError("tag write failed")
    monkeypatch.setattr(E, "write_id3", broken)
    with pytest.raises(RuntimeError):
        E.export(wav, str(out), tags={"title": "T"}, overwrite=True)
    assert out.read_bytes() == b"old episode"
    assert [p.name for p in tmp_path.iterdir()] == sorted([p.name for p in tmp_path.iterdir()]) and \
        not [p for p in os.listdir(tmp_path) if p.startswith(".ep")]


def test_export_episode_refuses_existing_before_rendering(wav, tmp_path):
    out = tmp_path / "ep.wav"
    out.write_bytes(b"x")
    r = call(S.export_episode, str(out), track="Voice", start=0.0, end=5.0)
    assert "exists already" in r["error"]


# ----------------------------------------------------------------------------- B-01 (round 1): lock ownership

def _guard(monkeypatch):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])


def _split(**kw):
    return call(S.edit_range, 2.0, 3.0, "split", track="Test", dry_run=False, unit="bars", fade_ms=0, **kw)


def _executed(b, n0):
    return b.link.query()["executed"][n0:]


def test_lock_guard_refused_without_dialog_detection(mock_bridge, monkeypatch, lock_sim):
    _guard(monkeypatch)
    sim = lock_sim(locked={"Other"})
    sim.supported = False
    n0 = len(mock_bridge.link.query()["executed"])
    r = _split()
    assert "only see Cubase's windows on Windows" in r["error"]
    ex = _executed(mock_bridge, n0)
    assert "Edit/Lock" not in ex and "Edit/Unlock" not in ex and "Edit/Split Range" not in ex


@pytest.mark.parametrize("state", [{"found": True, "enabled": False, "foreground": True},
                                   {"found": True, "enabled": True, "foreground": False},
                                   {"found": False, "enabled": None, "foreground": None}])
def test_lock_guard_needs_the_project_window(mock_bridge, monkeypatch, lock_sim, state):
    _guard(monkeypatch)
    sim = lock_sim()
    sim.state = state
    n0 = len(mock_bridge.link.query()["executed"])
    r = _split()
    assert "not ready for key commands" in r["error"]
    assert "Edit/Lock" not in _executed(mock_bridge, n0)


def test_delayed_lock_dialog_is_not_taken_for_no_locks(mock_bridge, monkeypatch, lock_sim):
    """The dialog shows up only on the second look: the project had locks, the edit is refused, nothing unlocked."""
    _guard(monkeypatch)
    sim = lock_sim(locked={"Other"}, delay=1)
    n0 = len(mock_bridge.link.query()["executed"])
    r = _split()
    assert r.get("existing_locks") is True or "locked events" in r["error"]
    ex = _executed(mock_bridge, n0)
    assert "Edit/Unlock" not in ex and "Edit/Split Range" not in ex
    sim.windows()
    assert sim.locked == {"Other"}


def test_lock_dialog_that_does_not_close_stops_the_edit(mock_bridge, monkeypatch, lock_sim):
    _guard(monkeypatch)
    sim = lock_sim(locked={"Other"}, stuck=True)
    n0 = len(mock_bridge.link.query()["executed"])
    r = _split()
    assert "did not close" in r["error"] and r["windows_still_open"] == ["Lock Event Attributes"]
    ex = _executed(mock_bridge, n0)
    assert "Edit/Unlock" not in ex and "Edit/Split Range" not in ex
    assert sim.locked == {"Other"}


def test_late_modal_state_keeps_ownership_unknown(mock_bridge, monkeypatch, lock_sim):
    """No dialog seen, but the Project window is disabled after Lock (a modal window NeoCP cannot name)."""
    _guard(monkeypatch)
    sim = lock_sim()
    real = sim.windows

    def windows():
        got = real()
        if "Edit/Lock" in mock_bridge.link.query()["executed"]:
            sim.state = {"found": True, "enabled": False, "foreground": True}
        return got
    sim.windows = windows
    n0 = len(mock_bridge.link.query()["executed"])
    r = _split()
    assert "cannot tell whether" in r["error"]
    ex = _executed(mock_bridge, n0)
    assert "Edit/Unlock" not in ex and "Edit/Split Range" not in ex


def test_ignored_select_all_never_owns_foreign_locks(mock_bridge, monkeypatch, lock_sim):
    """Select All is ignored: the selection is empty (Select None went first), Lock does nothing, the probe opens
    no dialog, the edit is refused and the user's lock on Other survives (no Unlock on every event)."""
    _guard(monkeypatch)
    sim = lock_sim(locked={"Other"}, ignore={"Edit/Select All"})
    n0 = len(mock_bridge.link.query()["executed"])
    r = _split()
    assert "could not be shown to take effect" in r["error"]
    ex = _executed(mock_bridge, n0)
    assert ex[1:4] == ["Edit/Select None", "Edit/Select All", "Edit/Lock"]
    assert "Edit/Unlock" not in ex and "Edit/Split Range" not in ex
    sim.windows()
    assert sim.locked == {"Other"}


def test_failed_probe_after_clearing_locks_owns_nothing(mock_bridge, monkeypatch, lock_sim):
    """unlock_existing=True clears the user's locks on purpose; then Lock stops taking effect: the edit is refused,
    the answer says the locks were cleared, and no further Unlock on every event is sent."""
    _guard(monkeypatch)
    sim = lock_sim(locked={"Other"})
    real = sim.windows
    seen = {"n": 0}

    def windows():
        got = real()
        if got:
            seen["n"] += 1
            if seen["n"] == 1:
                sim.ignore.add("Edit/Lock")  # after the first dialog, Lock no longer reaches the Project window
        return got
    sim.windows = windows
    n0 = len(mock_bridge.link.query()["executed"])
    r = _split(unlock_locked_events=True)
    assert "could not be shown to take effect" in r["error"]
    ex = _executed(mock_bridge, n0)
    assert ex.count("Edit/Unlock") == 1 and "Edit/Split Range" not in ex  # only the deliberate clearing
    assert r["locks_cleared"] is True


# ----------------------------------------------------------------------------- B-02 (round 1): render origin

def test_report_of_a_rendered_fragment_addresses_the_fragment(mock_bridge, tmp_path, monkeypatch):
    """A fragment rendered from bar 17 (32 s at 120 BPM, 4/4): the report's bars, the pause cuts planned from it
    and the markers all lie inside the fragment, not at the project start."""
    from voice_synth import make
    from neocp.tools import journal as J
    from neocp.tools import voice as TV
    from neocp.tools import markers as TM
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    wav = str(tmp_path / "render.wav")
    make(wav)  # 40 s
    seen = {}

    def fake_render(track, start, end, unit, off, timeout, beats_per_bar=4):
        seen.update(start=start, end=end, unit=unit)
        return {"file": wav, "track": "Test", "bars": [17.0, 37.0], "render_track": "Test (R)",
                "origin": {"bar": 17.0, "project_s": 32.0, "bpm": 120.0, "beats_per_bar": 4, "verified": True,
                       "source": "Cubase's Seconds display at the first bar"}}
    monkeypatch.setattr(TV, "_render_for_analysis", fake_render)
    r = call(S.voice_report, track="Test", start=32.0, end=72.0)
    data = json.loads(Path(r["saved_to"]).read_text())
    prov = data["provenance"]
    assert prov["mapping"].pop("bars").startswith("bars = project seconds")
    assert prov["mapping"] == {"kind": "render", "file_offset_s": 32.0, "origin_bar": 17.0, "bpm": 120.0,
                               "beats_per_bar": 4, "verified": True,
                               "origin_source": "Cubase's Seconds display at the first bar"} and prov["track"] == "Test"
    phrases = data["all_events"]["phrases"]
    assert all(17.0 <= p["bar"] <= 37.0 for p in phrases)
    first = phrases[0]
    assert first["bar"] == pytest.approx(17.0 + first["t_s"] / 2.0, abs=1e-3)
    plan = call(S.shorten_pauses, report=r["saved_to"], min_pause_s=0.5, keep_s=0.3)
    assert plan["count"] >= 1 and all(17.0 < c["bars"][0] < c["bars"][1] < 37.0 for c in plan["cuts"])
    monkeypatch.setattr(TM, "_add_track_dialog_open", lambda: False)
    m = call(S.mark_report_events, report=r["saved_to"])
    assert m["count"] >= 1 and all(17.0 <= p["bar"] <= 37.0 for p in m["markers"])


def test_render_range_reports_its_exact_origin():
    from neocp.clients.timeline import Timeline
    tl = Timeline(97.0, 3)
    bar0 = tl.bar_at(12.345)
    assert tl.seconds_at(bar0) == pytest.approx(12.345, abs=1e-9)  # what render_range stores, unrounded


# ----------------------------------------------------------------------------- M-04 (round 1): render identity

def _render_env(mock_bridge, tmp_path, monkeypatch, after, file_name="Test-01.wav"):
    """render_range on the mock with a fake project folder; `after` = the track titles Cubase shows after the
    render (None: the list cannot be read)."""
    import soundfile as sf
    from neocp import render as R
    from neocp.bridge import CubaseError
    from neocp.tools import render as TR
    proj = tmp_path / "proj"
    (proj / "Audio").mkdir(parents=True)
    monkeypatch.setattr(R, "project_dir", lambda d=None: proj)
    monkeypatch.setattr(TR, "_sync_tracks", lambda b: None)
    monkeypatch.setattr(TR, "_resolve_track", lambda b, t: 0)
    monkeypatch.setattr(mock_bridge, "bank_channels", lambda: [{"index": 0, "name": "Test"}])
    monkeypatch.setattr(TR, "_select_exclusive", lambda b, n, i: [n])
    state = {"rendered": False}

    def tracks(b):
        if not state["rendered"]:
            return [{"title": "Test"}, {"title": "Other"}]
        if after is None:
            raise CubaseError("DirectAccess did not answer")
        return [{"title": t} for t in after]
    monkeypatch.setattr(TR, "_mixer_tracks", tracks)

    def new_file(folder, before, t0, timeout, min_bytes=0):
        state["rendered"] = True
        p = folder / file_name
        sf.write(str(p), np.zeros(8000 * 4, dtype=np.float32), 8000)
        return p
    monkeypatch.setattr(R, "wait_new_file", new_file)
    monkeypatch.setattr(R, "wait_readable", lambda f, timeout=10.0: 4.0)
    import types
    clock = {"t": 0.0}

    def sleep(s):
        clock["t"] += s
    monkeypatch.setattr(TR, "time", types.SimpleNamespace(time=time.time, sleep=sleep,
                                                          monotonic=lambda: clock["t"]))
    return proj


def test_render_publishes_only_its_own_track(mock_bridge, tmp_path, monkeypatch):
    _render_env(mock_bridge, tmp_path, monkeypatch, ["Test", "Other", "Test (R)"])
    r = call(S.render_range, 3.0, 5.0, unit="bars", track="Test", analyze=False)
    assert r["isolation"].startswith("verified") and Path(r["file"]).exists()
    assert r["origin"]["bar"] == 3.0 and r["origin"]["project_s"] == pytest.approx(4.0)  # 120 BPM, 4/4


def test_render_of_an_unrelated_track_is_not_published(mock_bridge, tmp_path, monkeypatch):
    _render_env(mock_bridge, tmp_path, monkeypatch, ["Test", "Other", "Other (R)"], file_name="Other-01.wav")
    r = call(S.render_range, 3.0, 5.0, unit="bars", track="Test", analyze=False)
    assert "not named as a render of 'Test'" in r["error"] and r["render_track"] == ["Other (R)"]
    assert not list(Path(os.environ["NEOCP_EXPORT_DIR"]).glob("render_*"))


def test_render_file_named_for_another_track_is_not_published(mock_bridge, tmp_path, monkeypatch):
    _render_env(mock_bridge, tmp_path, monkeypatch, ["Test", "Other", "Test (R)"], file_name="Other-01.wav")
    r = call(S.render_range, 3.0, 5.0, unit="bars", track="Test", analyze=False)
    assert "not named after 'Test'" in r["error"]
    assert not list(Path(os.environ["NEOCP_EXPORT_DIR"]).glob("render_*"))


def test_render_with_unreadable_track_list_is_not_published(mock_bridge, tmp_path, monkeypatch):
    _render_env(mock_bridge, tmp_path, monkeypatch, None)
    r = call(S.render_range, 3.0, 5.0, unit="bars", track="Test", analyze=False)
    assert "could not be read" in r["error"] and r["cubase_file"].endswith("Test-01.wav")
    assert not list(Path(os.environ["NEOCP_EXPORT_DIR"]).glob("render_*"))


# ----------------------------------------------------------------------------- M-01, M-03 (round 1): time check

class _IgnoresInput(_TBridge):
    """Cubase that does not follow a time typed into the Seconds display while `ignore(bar)` holds for the bar
    the cursor is on."""

    def __init__(self, secondary, ignore, **kw):
        super().__init__(secondary, **kw)
        self.ignore = ignore

    def request(self, op, timeout=5.0, **p):
        from neocp.clients.transport import _bar_of
        if p.get("display") == "secondary" and self.ignore(_bar_of(self.transport["cursor"], 4)):
            self.sent.append(p)
            return {}
        return super().request(op, timeout, **p)


@pytest.mark.parametrize("order", ["rejected_first", "unavailable_first"])
def test_rejected_wins_over_unavailable_in_any_order(order):
    from neocp.clients.timeline import Timeline, check_timeline
    tl = Timeline(120.0, 4)
    # Cubase is one second late everywhere, and does not take typed times around one of the two bars
    r = check_timeline(_IgnoresInput(lambda bar: _secs(tl.seconds_at(bar) + 1.0),
                                     lambda cur: (cur < 4.5) == (order == "unavailable_first")), tl, [2.0, 4.0])
    assert r["check"] == "rejected"
    assert [p["verified"] for p in r["points"]] == ([False, False] if order == "unavailable_first" else [True, False])


def test_time_check_puts_the_cursor_back_or_says_so():
    from neocp.clients.timeline import Timeline, check_timeline
    tl = Timeline(120.0, 4)
    ok = _TBridge(lambda bar: f"0:00:{tl.seconds_at(bar):06.3f}")
    ok.transport["cursor"] = "7. 1. 1.   0"
    r = check_timeline(ok, tl, [2.0, 3.0, 2.0])
    assert r["check"] == "confirmed" and r["cursor"] == "restored" and ok.transport["cursor"] == "7. 1. 1.   0"
    assert [p["bar"] for p in r["points"]] == [2.0, 3.0]  # each boundary once

    class Stuck(_TBridge):
        def request(self, op, timeout=5.0, **p):
            if p.get("value") == "7. 1. 1.   0":
                return {}  # Cubase ignores the restore
            return super().request(op, timeout, **p)
    st = Stuck(lambda bar: f"0:00:{tl.seconds_at(bar):06.3f}")
    st.transport["cursor"] = "7. 1. 1.   0"
    r = check_timeline(st, tl, [2.0])
    assert "could not be put back" in r["cursor_problem"] and "cursor" not in r

    none = _TBridge(lambda bar: f"0:00:{tl.seconds_at(bar):06.3f}")
    none.transport["cursor"] = None
    r = check_timeline(none, tl, [2.0])
    assert r["check"] == "unavailable" and none.sent == []  # no cursor to come back to: not moved


# ----------------------------------------------------------------------------- M-02 (round 1): every boundary

def _capture_time_checks(monkeypatch, module):
    from neocp.clients.timeline import TimelineMismatch
    seen = []

    def fake(b, tl, bars, allow):
        seen.append(sorted(bars))
        raise TimelineMismatch("stop here", {"timeline_check": {"check": "rejected"}})
    monkeypatch.setattr(module, "require_timeline", fake)
    return seen


def test_shorten_pauses_checks_every_cut(mock_bridge, tmp_path, monkeypatch):
    from neocp.tools import journal as J
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    rep = _report(tmp_path / "r.json", project="Proj", track="Test")
    seen = _capture_time_checks(monkeypatch, ED)
    plan = call(S.shorten_pauses, report=str(rep), track="Test")
    r = call(S.shorten_pauses, report=str(rep), track="Test", dry_run=False)
    assert "stop here" in r["error"]
    assert seen[0] == sorted(x for c in plan["cuts"] for x in c["bars"]) and len(seen[0]) == 2 * plan["count"]


def test_level_voice_checks_every_spot_boundary(mock_bridge, tmp_path, monkeypatch):
    from voice_synth import make
    import neocp.clients.timeline as T
    from neocp.tools import voice as TV
    monkeypatch.setattr(TV, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    wav = str(tmp_path / "v.wav")
    make(wav)
    plan = call(S.level_voice, "Test", 0.0, 40.0, source_file=wav, method="event_gain")
    seen = _capture_time_checks(monkeypatch, T)
    r = call(S.level_voice, "Test", 0.0, 40.0, source_file=wav, method="event_gain", dry_run=False)
    assert "stop here" in r["error"]
    want = {round(x, 6) for sp in plan["spots"] for part in (sp.get("parts") or [sp["bars"]]) for x in part}
    assert want and want <= {round(x, 6) for x in seen[0]}
    assert seen[0][0] == pytest.approx(1.0) and seen[0][-1] == pytest.approx(21.0)  # the range ends too


def test_level_voice_automation_needs_the_assumption_for_many_points(mock_bridge, tmp_path, monkeypatch):
    from voice_synth import make
    from neocp.tools import voice as TV
    monkeypatch.setattr(TV, "MAX_TIME_POINTS", 3)
    wav = str(tmp_path / "v.wav")
    make(wav)
    monkeypatch.setattr(TV, "_resolve_track", lambda b, t: 0)
    monkeypatch.setattr(TV, "_checked_prefix", lambda b, i: "sel")
    r = call(S.level_voice, "Test", 0.0, 40.0, source_file=wav, method="automation", dry_run=False,
             ignore_stale=True)
    assert "more than the 3 NeoCP checks" in r["error"]


# ----------------------------------------------------------------------------- M-05 (round 1): confirmed bypass

class _BypassBridge:
    """Every bypass write is confirmed, except restoring `bad` (it stays bypassed)."""
    transport = {"tempo": 120.0}

    def __init__(self, bad=None):
        self.bad, self.writes = bad, []

    def set_and_wait(self, key, v, strict=False):
        from neocp.bridge import CubaseError
        assert strict
        self.writes.append((key, v))
        if key == self.bad and v == 0.0:
            raise CubaseError(f"Cubase did not confirm {key} = 0")
        return {"confirmed": True}


def test_render_dry_stops_when_a_bypass_restore_is_unconfirmed(monkeypatch):
    from neocp.tools import render as TR
    from neocp.tools import selfcheck as SC
    from neocp.tools import voice as TV
    from neocp.tools import common as C
    b = _BypassBridge(bad="sel.ins1.bypass")
    monkeypatch.setattr(C, "_select", lambda b_, n: None)
    monkeypatch.setattr(TV, "_insert_slots_with_plugins", lambda b_: [0, 1])
    monkeypatch.setattr("neocp.clients.mixer._flag", lambda b_, k: False)
    monkeypatch.setattr(TR.render_range, "__wrapped__", lambda *a, **kw: {"file": "/nonexistent.wav"})
    from neocp.outcome import OperationError
    with pytest.raises(OperationError, match="could not be confirmed") as e:
        SC.render_dry(b, "Voice", 2.0, 3.0, tag="before")
    assert ("sel.ins0.bypass", 0.0) in b.writes and "insert 2" in e.value.details["cleanup_problems"][0]


def test_compare_chain_stops_after_a_failed_restore(mock_bridge, monkeypatch):
    from neocp.tools import voice as TV
    b = _BypassBridge(bad="sel.ins0.bypass")
    b.objects = {}
    monkeypatch.setattr(TV, "bridge", lambda: b)
    monkeypatch.setattr(TV, "_select", lambda b_, n: None)
    monkeypatch.setattr(TV, "_selected_title", lambda b_: "Voice")
    monkeypatch.setattr(TV, "_insert_slots_with_plugins", lambda b_: [0])
    monkeypatch.setattr(TV, "_flag", lambda b_, k: False)
    renders = []

    def render(*a, **kw):
        renders.append(a)
        return {"file": "/nonexistent.wav", "render_track": "Voice (R)"}
    monkeypatch.setattr(TV, "_render_for_analysis", render)
    r = call(S.compare_chain, 2.0, 4.0, mode="bypass")
    assert "NeoCP stopped" in r["error"] and len(renders) == 1  # no 'after' render on a wrong chain


# ----------------------------------------------------------------------------- M-06, M-07, m-02 (round 1): export

def test_destination_created_just_before_publishing_is_kept(wav, tmp_path, monkeypatch):
    from neocp import export as E
    from neocp import files as F
    out = tmp_path / "ep.wav"
    real = F.publish_new

    def racing(tmp, dest):
        Path(dest).write_bytes(b"someone else's file")  # appears after the existence check
        return real(tmp, dest)
    monkeypatch.setattr(F, "publish_new", racing)
    with pytest.raises(FileExistsError):
        E.export(wav, str(out))
    assert out.read_bytes() == b"someone else's file"
    assert not [p for p in os.listdir(tmp_path) if p.startswith(".ep")]


def test_publish_new_without_hard_links_is_refused(tmp_path, monkeypatch):
    """Round 3, M-02: without an atomic no-replace primitive nothing is published (POSIX), never a reservation
    that another writer could swap before an unconditional replace."""
    from neocp import files as F
    tmp = tmp_path / "t"
    tmp.write_text("new")
    dest = tmp_path / "d"

    def no_links(a, b):
        raise PermissionError("no hard links on this volume")
    monkeypatch.setattr(F.os, "link", no_links)
    monkeypatch.setattr(F.os, "name", "posix")
    with pytest.raises(F.NoAtomicNoReplace):
        F.publish_new(tmp, dest)
    assert not dest.exists() and tmp.read_text() == "new"


def test_failed_chapter_publication_restores_the_audio(wav, tmp_path, monkeypatch):
    from neocp import export as E
    from neocp import files as F
    out = tmp_path / "ep.wav"
    txt = tmp_path / "ep.chapters.txt"
    out.write_bytes(b"old audio")
    txt.write_text("old chapters")
    real = F.os.replace

    def replace(a, b):
        if str(b) == str(txt) and ".chapters" in str(a) and ".previous" not in str(a):
            raise OSError("disk full")
        return real(a, b)
    monkeypatch.setattr(F.os, "replace", replace)
    with pytest.raises(OSError, match="disk full"):
        E.export(wav, str(out), overwrite=True, chapters=[{"start_s": 0, "title": "Intro"}])
    assert out.read_bytes() == b"old audio" and txt.read_text() == "old chapters"
    assert not [p for p in os.listdir(tmp_path) if p.startswith(".ep")]


def test_new_audio_is_removed_when_its_chapters_cannot_be_published(wav, tmp_path, monkeypatch):
    from neocp import export as E
    from neocp import files as F
    out = tmp_path / "ep.wav"
    txt = tmp_path / "ep.chapters.txt"
    real = F.publish_new

    def racing(tmp, dest):
        if str(dest) == str(txt):
            txt.write_text("someone else's chapters")
        return real(tmp, dest)
    monkeypatch.setattr(F, "publish_new", racing)
    with pytest.raises(FileExistsError):
        E.export(wav, str(out), chapters=[{"start_s": 0, "title": "Intro"}])
    assert not out.exists() and txt.read_text() == "someone else's chapters"


def test_unrecoverable_rollback_reports_what_is_where(tmp_path, monkeypatch):
    from neocp import files as F
    a_tmp, b_tmp = tmp_path / "a.tmp", tmp_path / "b.tmp"
    a_tmp.write_text("new a")
    b_tmp.write_text("new b")
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("old a")
    real = F.os.replace
    calls = {"n": 0}

    def replace(x, y):
        calls["n"] += 1
        if str(x) == str(b_tmp) or (str(y) == str(a) and ".previous" in str(x)):
            raise OSError("gone")
        return real(x, y)
    monkeypatch.setattr(F.os, "replace", replace)
    with pytest.raises(F.PublishError) as e:
        F.publish([(a_tmp, a), (b_tmp, b)], overwrite=True)
    assert e.value.state[str(a)].startswith("NEW version left in place") and ".previous" in e.value.state[str(a)]


def test_clip_refusal_uses_unrounded_samples(tmp_path):
    import soundfile as sf
    from neocp import export as E
    src = tmp_path / "s.wav"
    x = np.zeros(48000, dtype=np.float32)
    x[1000] = 10 ** (-0.004 / 20)  # -0.004 dBFS: rounds to 0.00
    sf.write(str(src), x, 48000, subtype="FLOAT")
    with pytest.raises(ValueError, match="would clip"):
        E.export(str(src), str(tmp_path / "o.wav"), gain_db=0.005, bit_depth=24)
    assert not (tmp_path / "o.wav").exists() and not [p for p in os.listdir(tmp_path) if p.startswith(".o")]
    assert E.export(str(src), str(tmp_path / "o.wav"), gain_db=0.003, bit_depth=24).get("clipped_frames") is None


def test_os_lock_is_not_stolen_from_a_slow_writer(tmp_path):
    import subprocess
    import sys
    from neocp import files as F
    target = tmp_path / "journal.jsonl"
    holder = subprocess.Popen([sys.executable, "-c",
                               "import sys, time; from neocp.files import file_lock\n"
                               f"with file_lock({str(target)!r}):\n print('held', flush=True); time.sleep(3)"],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(TimeoutError):
            with F.file_lock(target, timeout=0.5):
                pass
    finally:
        holder.wait(10)
    with F.file_lock(target, timeout=1.0):  # released when the holder ended
        pass


# ----------------------------------------------------------------------------- M-08, M-09 (round 1): provenance

def test_report_track_index_is_resolved_or_refused(tmp_path, monkeypatch):
    import soundfile as sf
    from neocp.bridge import CubaseError
    from neocp.tools import journal as J
    from neocp.tools import voice as TV
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    monkeypatch.setattr(TV, "bridge", lambda: object())
    wav = tmp_path / "v.wav"
    t = np.arange(8000 * 4) / 8000
    sf.write(str(wav), (0.1 * np.sin(2 * np.pi * 200 * t)).astype(np.float32), 8000)
    monkeypatch.setattr(TV, "_source_track", lambda b, t: ("Voice", 3))
    r = call(S.voice_report, path=str(wav), track=3)
    prov = json.loads(Path(r["saved_to"]).read_text())["provenance"]
    assert prov["track"] == "Voice" and "window title" in prov["project_identity"]

    def unresolved(b, t):
        raise CubaseError("no track 9")
    monkeypatch.setattr(TV, "_source_track", unresolved)
    assert "could not be resolved" in call(S.voice_report, path=str(wav), track=9)["error"]


def test_destructive_use_needs_a_report_that_names_its_track(mock_bridge, tmp_path, monkeypatch):
    from neocp.tools import journal as J
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    rep = _report(tmp_path / "r.json", project="Proj", track=None)
    assert call(S.shorten_pauses, report=str(rep), track="Test")["count"] == 2  # a plan is fine
    r = call(S.shorten_pauses, report=str(rep), track="Test", dry_run=False)
    assert "does not say which track" in r["error"]


def test_unknown_project_infers_nothing_but_counts_for_staleness(monkeypatch):
    from neocp.tools import journal as J
    monkeypatch.setattr(J, "_project", lambda: None)
    J.record("fix_spot", "Test", "gain", [2.0, 3.0])
    J.record("edit_range", "Test", "delete_time", [5.0, 6.0])
    assert J.entries("Test") == [] and ED._known_cuts("Test") == []
    assert len(J.shifts_after(0, "Test")) == 1
    assert J.forget("Test") == 0 and len(J.entries("Test", project=None)) == 2


# ----------------------------------------------------------------------------- round 2

def _actual(bar):
    """Cubase's seconds of a bar in a project whose early tempo puts bar 17 at 34 s (the 120 BPM model says
    32 s); a faster passage then brings bar 21 back to 40 s, where the model agrees again."""
    if bar <= 17:
        s = (bar - 1) * 34.0 / 16.0
    elif bar <= 21:
        s = 34.0 + (bar - 17) * 1.5
    else:
        s = (bar - 1) * 2.0
    return f"0:{int(s // 60):02d}:{s % 60:06.3f}"


def test_render_origin_is_cubases_time_of_its_first_bar(mock_bridge, tmp_path, monkeypatch):
    """Round 2, B-01: a bar render after tempo changes: the origin is where Cubase puts bar 17 (34 s), so a
    report event 6 s into the file maps to project second 40, i.e. bar 21 where the model agrees again."""
    from neocp.clients.timeline import check_timeline
    from neocp.tools import render as TR
    _render_env(mock_bridge, tmp_path, monkeypatch, ["Test", "Other", "Test (R)"])
    monkeypatch.setattr(TR, "check_timeline", lambda b, tl, bars: check_timeline(_TBridge(_actual), tl, bars))
    from neocp import render as R
    monkeypatch.setattr(R, "wait_readable", lambda f, timeout=10.0: 3.0)  # bars 17-19 last 3 s in Cubase
    r = call(S.render_range, 17.0, 19.0, unit="bars", track="Test", analyze=False)
    o = r["origin"]
    assert o["verified"] is True and o["project_s"] == pytest.approx(34.0, abs=0.002) and o["bar"] == 17.0
    assert r["timeline_check"]["check"] == "rejected"  # the model is wrong here; a bar render goes ahead
    from neocp import voice as V
    bar = V._Timeline(0.0, o["project_s"], 120.0, 4).mark(6.0)["bar"]
    assert bar == pytest.approx(21.0, abs=0.002)  # the old model origin (32 s) gave bar 20, which Cubase puts at 38 s


def test_render_origin_unverified_without_a_seconds_display(mock_bridge, tmp_path, monkeypatch):
    _render_env(mock_bridge, tmp_path, monkeypatch, ["Test", "Other", "Test (R)"])
    mock_bridge.link._w("secs off")
    mock_bridge.transport["cursor2_format"] = "Bars+Beats"
    mock_bridge.transport["cursor2"] = "1. 1. 1.   0"
    r = call(S.render_range, 17.0, 19.0, unit="bars", track="Test", analyze=False)
    assert r["origin"]["verified"] is False and "constant tempo" in r["origin"]["source"]


def test_unverified_render_report_needs_the_assumption_to_cut(mock_bridge, tmp_path, monkeypatch):
    from neocp.tools import journal as J
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    rep = _report(tmp_path / "r.json", project="Proj", track="Test",
                  mapping={"kind": "render", "verified": False, "file_offset_s": 32.0})
    r = call(S.shorten_pauses, report=str(rep), track="Test", dry_run=False)
    assert "could not be read from Cubase" in r["error"] and r["report_mapping"]["verified"] is False
    seen = _capture_time_checks(monkeypatch, ED)
    r = call(S.shorten_pauses, report=str(rep), track="Test", dry_run=False, assume_constant_tempo=True)
    assert "stop here" in r["error"] and seen  # went on to the time check


def test_legacy_report_needs_ignore_stale_to_cut(mock_bridge, tmp_path, monkeypatch):
    """Round 2, M-01: naming a report without provenance plans, but does not edit."""
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"all_events": {"phrases": PHRASES}}), encoding="utf-8")
    assert call(S.shorten_pauses, report=str(old), track="Test")["count"] == 2
    r = call(S.shorten_pauses, report=str(old), track="Test", dry_run=False)
    assert "no provenance" in r["error"] and "ignore_stale=True" in r["error"]


def test_level_voice_renders_with_the_callers_meter(mock_bridge, tmp_path, monkeypatch):
    """Round 2, M-02: a 3/4 project: the render and the plan use the same meter and the render's origin."""
    from voice_synth import make
    from neocp.tools import voice as TV
    wav = str(tmp_path / "v.wav")
    make(wav)
    seen = {}

    def fake_render(track, start, end, unit, off, timeout, beats_per_bar=4):
        seen["bpb"] = beats_per_bar
        return {"file": wav, "track": "Test", "render_track": "Test (R)",
                "origin": {"bar": 9.0, "project_s": 12.5, "bpm": 120.0, "beats_per_bar": beats_per_bar,
                           "verified": True}}
    monkeypatch.setattr(TV, "_render_for_analysis", fake_render)
    r = call(S.level_voice, "Test", 12.0, 52.0, method="event_gain", beats_per_bar=3)
    assert seen["bpb"] == 3 and r["spots"]
    sp = r["spots"][0]
    # spot seconds start at the render's established origin (12.5 s), bars at 3 beats per bar (1.5 s)
    assert sp["bars"][0] == pytest.approx(1 + sp["start_s"] / 1.5, abs=1e-3)
    assert sp["start_s"] >= 12.5


def test_failed_cursor_positioning_is_not_an_unavailable_check():
    """Round 2, M-05: Cubase did not put the cursor on the bar: refused even with the tempo assumption."""
    from neocp.bridge import CubaseError
    from neocp.clients.timeline import Timeline, require_timeline
    tl = Timeline(120.0, 4)

    class Deaf(_TBridge):
        def request(self, op, timeout=5.0, **p):
            if p.get("value") != "1. 1. 1.   0":
                return {}  # the cursor does not move
            return super().request(op, timeout, **p)
    with pytest.raises(CubaseError, match="could not be put on bar") as e:
        require_timeline(Deaf(lambda bar: f"0:00:{tl.seconds_at(bar):06.3f}"), tl, [3.0], allow_unverified=True)
    assert not isinstance(e.value, __import__("neocp.clients.timeline", fromlist=["x"]).TimelineMismatch)


def test_publish_reports_a_destination_whose_backup_cannot_be_put_back(tmp_path, monkeypatch):
    """Round 2, M-03: the failing destination itself is in the recovery report."""
    from neocp import files as F
    tmp = tmp_path / "a.tmp"
    tmp.write_text("new")
    dest = tmp_path / "a"
    dest.write_text("old")
    real = F.os.replace

    def replace(x, y):
        if str(x) == str(tmp):
            raise OSError("publish failed")
        if str(y) == str(dest) and ".previous" in str(x):
            raise OSError("restore failed")
        return real(x, y)
    monkeypatch.setattr(F.os, "replace", replace)
    with pytest.raises(F.PublishError) as e:
        F.publish([(tmp, dest)], overwrite=True)
    st = e.value.state[str(dest)]
    assert st.startswith("MISSING") and ".previous" in st
    backup = st.split("the previous one is ")[1]
    assert Path(backup).read_text() == "old"


def test_no_key_commands_after_the_project_window_is_lost(mock_bridge, monkeypatch, lock_sim):
    """Round 2, M-04: the probe dialog closes but the Project window does not get the keyboard back: NeoCP
    stops before Select None/Unlock and the edit, and reports how to recover."""
    _guard(monkeypatch)
    sim = lock_sim()
    real = sim.windows

    def windows():
        got = real()
        if got:
            sim.state = {"found": True, "enabled": True, "foreground": False}  # focus stays elsewhere
        return got
    sim.windows = windows
    n0 = len(mock_bridge.link.query()["executed"])
    r = _split()
    assert "did not get the keyboard back" in r["error"]
    ex = _executed(mock_bridge, n0)
    assert "Edit/Unlock" not in ex and "Edit/Split Range" not in ex
    assert any("cleanup skipped" in p for p in r["cleanup_problems"])


@pytest.mark.parametrize("stem,src,ok", [
    ("Голос", "Голос", True), ("Голос-03", "Голос", True), ("Голос 2-01", "Голос", False),
    ("Voice2", "Voice", False), ("Voice2-01", "Voice", False), ("Voice-07", "Voice", True),
    ("Voice_01-02", "Voice", True), ("Test B 01_01", "Test B 01", True), ("Test B_01", "Test B 01", False)])
def test_render_file_names_follow_cubases_convention(stem, src, ok):
    """Round 2, M-06: Unicode names, no arbitrary prefixes."""
    from neocp.tools.render import _file_of
    assert _file_of(stem, src) is ok


# ----------------------------------------------------------------------------- round 3

class _SlowLanding(_TBridge):
    """Cubase that moves the cursor to a time typed into the Seconds display after `delays[i]` s for the i-th
    input (None: never)."""

    def __init__(self, secondary, delays):
        super().__init__(secondary)
        self.delays = list(delays)
        self.timers = []

    def request(self, op, timeout=5.0, **p):
        import threading
        if p.get("display") != "secondary":
            return super().request(op, timeout, **p)
        self.sent.append(p)
        d = self.delays.pop(0) if self.delays else 0.0
        bar = self.bar_at_text(p["value"])
        if d is not None and bar is not None:
            t = threading.Timer(d, lambda: self.transport.__setitem__("cursor", _bars_text(bar)))
            t.start()
            self.timers.append(t)
        return {}

    def wait_for(self, pred, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.01)
        return bool(pred())

    def join(self):
        for t in self.timers:
            t.join()


def _model(tl):
    return lambda bar: f"0:00:{tl.seconds_at(bar):06.3f}"


def test_time_is_typed_into_the_seconds_display_and_read_on_the_primary():
    """Cubase 16 repeats the primary display's text in the secondary callback, so readings are never used: the
    model's seconds are typed into the Seconds display, from one bar further on."""
    from neocp.clients.timeline import Timeline, check_timeline
    tl = Timeline(120.0, 4)
    b = _TBridge(lambda bar: _secs((bar - 1) * 2.0))
    b.transport["cursor2"] = "3. 1. 1. 0"  # what Cubase really sends: the primary's text, labelled Seconds
    r = check_timeline(b, tl, [3.0])
    typed = [p["value"] for p in b.sent if p.get("display") == "secondary"]
    assert typed == ["0:00:04.000"] and r["check"] == "confirmed" and r["points"][0]["cubase_s"] == 4.0


def test_delayed_landing_is_waited_for():
    from neocp.clients.timeline import Timeline, check_timeline
    tl = Timeline(120.0, 4)
    b = _SlowLanding(_model(tl), [0.3, 0.3])
    r = check_timeline(b, tl, [3.0, 5.0])
    b.join()
    assert r["check"] == "confirmed" and all(p["verified"] for p in r["points"])


def test_ignored_input_is_never_a_landing():
    from neocp.clients.timeline import Timeline, check_timeline
    tl = Timeline(120.0, 4)
    b = _SlowLanding(_model(tl), [None, None, None, None])
    r = check_timeline(b, tl, [3.0, 5.0])
    assert r["check"] == "unavailable" and all(p["cubase_s"] is None for p in r["points"])
    assert len([p for p in b.sent if p.get("display") == "secondary"]) == 4  # from bar + 1, then bar + 2


def test_late_landing_never_verifies_a_later_point():
    """Bar 3's input is followed only after its timeout, while bar 5 is checked: bar 5's own landing is right,
    but after a lost input it is not trusted."""
    from neocp.clients.timeline import Timeline, check_timeline
    tl = Timeline(120.0, 4)
    b = _SlowLanding(_model(tl), [None, None, 0.0])
    r = check_timeline(b, tl, [3.0, 5.0])
    assert r["check"] == "unavailable"
    assert r["points"][0]["cubase_s"] is None and r["points"][1]["trusted"] is False
    assert r["points"][1]["verified"] is False


@pytest.mark.parametrize("arrival", ["during_next_check", "after_any_window"])
def test_movement_left_over_from_an_earlier_check_never_verifies_the_next(arrival):
    """Rounds 6-7, B-01: a 60 BPM project checked against a 120 BPM model. Check 1 types 8 s for bar 5
    (Cubase: bar 3); Cubase follows neither attempt in time. Its movement to bar 3 may arrive at any later
    moment, also after any wait, during the next positioning request. No later check moves or types anything
    until the block is lifted explicitly, and seconds-based edits are refused even with assume_constant_tempo."""
    from neocp.clients import timeline as T
    tl = T.Timeline(120.0, 4)
    delay = 3.4 if arrival == "during_next_check" else 6.0
    b = _SlowLanding(lambda bar: _secs((bar - 1) * 4.0), [delay, None, 0.8])
    r1 = T.check_timeline(b, tl, [5.0])
    assert r1["check"] == "unavailable" and T._PENDING["since"] is not None
    n = len(b.sent)
    r2 = T.check_timeline(b, tl, [3.0])
    assert r2["check"] == "unavailable" and r2["blocked"] and r2["points"] == [] and len(b.sent) == n
    with pytest.raises(T.TimelineMismatch, match="does not cover"):
        T.require_timeline(b, tl, [3.0], allow_unverified=True)
    if arrival == "after_any_window":
        time.sleep(3.5)  # longer than any quiet window a heuristic could use: still blocked
        assert T.check_timeline(b, tl, [3.0])["blocked"] and len(b.sent) == n
    b.join()
    assert T._PENDING["since"] is not None  # nothing but the explicit call lifts it


def test_time_check_block_is_lifted_only_on_confirmation():
    from neocp.clients import timeline as T
    T._PENDING.update(since=1.0, inputs=2)
    r = call(S.clear_time_check_block)
    assert r["blocked"] and r["pending_inputs"] == 2 and T._PENDING["since"] == 1.0
    assert call(S.clear_time_check_block, confirm=True) == {"blocked": False, "cleared_inputs": 2}
    tl = T.Timeline(120.0, 4)
    assert T.check_timeline(_TBridge(_model(tl)), tl, [3.0])["check"] == "confirmed"


def test_blocked_time_check_refuses_seconds_edits(mock_bridge, monkeypatch, lock_sim):
    from neocp.clients import timeline as T
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()
    T._PENDING.update(since=1.0, inputs=1)
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.edit_range, start=4.0, end=6.0, unit="seconds", track="Test", operation="split", dry_run=False,
             assume_constant_tempo=True)
    assert "clear_time_check_block" in r["error"]
    assert mock_bridge.link.query()["executed"][n0:] == []


def test_block_survives_a_secondary_display_switched_away_from_seconds(mock_bridge, monkeypatch, lock_sim):
    """Round 8, B-01: a block exists, then the secondary display no longer shows Seconds: the check still
    reports blocked, and neither a seconds edit with assume_constant_tempo nor a bar edit dispatches anything."""
    from neocp.clients import timeline as T
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()
    T._PENDING.update(since=1.0, inputs=1)
    tl = T.Timeline(120.0, 4)
    bars_display = _TBridge(lambda bar: "  1. 1. 1.   0", fmt="Bars+Beats")
    r = T.check_timeline(bars_display, tl, [3.0])
    assert r["blocked"] and not bars_display.sent
    mock_bridge.transport["cursor2_format"] = "Bars+Beats"
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.edit_range, start=4.0, end=6.0, unit="seconds", track="Test", operation="split", dry_run=False,
             assume_constant_tempo=True)
    assert "clear_time_check_block" in r["error"]
    r = call(S.edit_range, start=3.0, end=4.0, unit="bars", track="Test", operation="split", dry_run=False)
    assert "clear_time_check_block" in r["error"]
    assert mock_bridge.link.query()["executed"][n0:] == []


def test_timeout_during_the_edits_own_check_refuses_the_edit(mock_bridge, monkeypatch, lock_sim):
    """Round 8, B-01: Cubase does not follow the edit's own typed times in time; the check that sets the block
    refuses the edit even with assume_constant_tempo, and nothing is dispatched."""
    from neocp.clients import timeline as T
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()
    tl = T.Timeline(120.0, 4)
    slow = _SlowLanding(_model(tl), [None] * 8)
    real = T.check_timeline
    monkeypatch.setattr(T, "check_timeline", lambda b, tl_, bars: real(slow, tl_, bars))
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.edit_range, start=4.0, end=6.0, unit="seconds", track="Test", operation="split", dry_run=False,
             assume_constant_tempo=True)
    assert "clear_time_check_block" in r["error"] and r["timeline_check"]["blocked"]
    assert T._PENDING["since"] is not None
    assert mock_bridge.link.query()["executed"][n0:] == []


def test_block_set_by_the_preparatory_render_stops_the_edit(mock_bridge, monkeypatch, lock_sim, seconds_display):
    """Round 9, B-01: fix_spot's own time check passes, then the "before" render's check leaves a cursor
    request unresolved: the edit stops at the mutation boundary and no editing command is dispatched."""
    from neocp.clients import timeline as T
    from neocp.tools import selfcheck as SC
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()

    def render_dry(b, name, bar0, bar1, tag, beats_per_bar=4):
        T._dispatch("typed time 0:00:09.000")  # the render's time check: not seen to complete
        return {"file": None}
    monkeypatch.setattr(SC, "render_dry", render_dry)
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.fix_spot, 10.0, 10.5, gain_db=-3.0, track="Test", dry_run=False, verify=True)
    assert "clear_time_check_block" in r["error"]
    ex = mock_bridge.link.query()["executed"][n0:]
    assert not [c for c in ex if c.startswith(("Edit/", "Audio/"))], ex


class _Interrupted(Exception):
    pass


@pytest.mark.parametrize("where", ["typed_time", "move", "restore"])
def test_interrupted_cursor_request_blocks_later_checks_and_edits(where, mock_bridge, monkeypatch, lock_sim):
    """Round 9, B-02: a cursor request is interrupted after it was sent (a typed time, a positioning move, the
    restore): its completion was never seen, so later checks verify nothing and edits are refused."""
    from neocp.clients import timeline as T
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()
    tl = T.Timeline(120.0, 4)

    class Breaks(_TBridge):
        def request(self, op, timeout=5.0, **p):
            super().request(op, timeout, **p)  # it reached Cubase
            if where == "typed_time" and p.get("display") == "secondary":
                raise _Interrupted()
            if where == "move" and p.get("value") == "4.1.1.0":
                raise _Interrupted()
            if where == "restore" and p.get("value") == "7. 1. 1.   0":
                raise _Interrupted()
            return {}
    b = Breaks(_model(tl))
    b.transport["cursor"] = "7. 1. 1.   0"
    with pytest.raises(Exception):
        T.check_timeline(b, tl, [3.0])
    assert T._PENDING["since"] is not None
    ok = _TBridge(_model(tl))
    r = T.check_timeline(ok, tl, [3.0])
    assert r["blocked"] and not ok.sent
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.edit_range, start=3.0, end=4.0, unit="bars", track="Test", operation="split", dry_run=False)
    assert "clear_time_check_block" in r["error"]
    assert mock_bridge.link.query()["executed"][n0:] == []


def test_completed_requests_leave_no_block():
    from neocp.clients import timeline as T
    tl = T.Timeline(120.0, 4)
    r = T.check_timeline(_TBridge(_model(tl)), tl, [3.0, 5.0])
    assert r["check"] == "confirmed" and "blocked" not in r and T._PENDING["since"] is None


def test_redundant_restore_is_not_sent(monkeypatch):
    """Round 10, B-01: a 60 BPM project, 120 BPM model. Check 1 starts on bar 3 and checks bar 3: its last
    landing is bar 3, so the cursor is already back. A restore sent anyway would be confirmed at once (the
    cursor already shows bar 3) and, applied late by Cubase, would put the cursor on bar 3 during check 2 of
    bar 3, verifying 4 s for it. No redundant request is sent, so check 2 finds Cubase's own landing."""
    from neocp.clients import timeline as T
    tl = T.Timeline(120.0, 4)

    class DelayedRestore(_SlowLanding):
        def request(self, op, timeout=5.0, **p):
            import threading
            if p.get("display") != "secondary" and p.get("value") == "3. 1. 1. 0":
                self.sent.append(p)
                t = threading.Timer(0.3, lambda: self.transport.__setitem__("cursor", "3. 1. 1. 0"))
                t.start()
                self.timers.append(t)
                return {}
            return super().request(op, timeout, **p)
    b = DelayedRestore(lambda bar: _secs((bar - 1) * 4.0), [0.0, 0.0, 0.0, 0.6])
    b.transport["cursor"] = "3. 1. 1. 0"
    r1 = T.check_timeline(b, tl, [3.0])
    assert r1["check"] == "rejected" and r1["cursor"] == "restored"
    assert not [p for p in b.sent if p.get("value") == "3. 1. 1. 0"]  # already there: nothing sent
    b.transport["cursor"] = "9. 1. 1. 0"
    r2 = T.check_timeline(b, tl, [3.0])
    b.join()
    p = r2["points"][0]
    assert r2["check"] == "rejected" and p["cubase_bar_at_model_s"] == 2.0
    assert p["cubase_s"] == pytest.approx(8.0, abs=0.002)


@pytest.mark.parametrize("cursor,bar,sent", [
    ("4. 1. 1. 0", 4.0001, False),         # sub-tick: the same formatted destination 4.1.1.0
    ("4. 1. 1. 1", 4.0, False),            # within the one-tick tolerance of the read-back check
    ("3. 4. 4. 119", 4.0, False),          # one tick before, across the bar line
    ("4. 1. 1. 2", 4.0, True),             # two ticks away: a real movement, observed when read back
])
def test_redundant_move_uses_the_completion_predicate(cursor, bar, sent):
    """Round 11, B-01: a move is redundant exactly when the read-back check would already succeed; then
    nothing is sent and nothing is left pending."""
    from neocp.clients import timeline as T
    tl = T.Timeline(120.0, 4)
    b = _TBridge(_model(tl))
    b.transport["cursor"] = cursor
    T._move(b, bar, tl, {})
    assert bool(b.sent) is sent and T._PENDING["since"] is None


def test_tempo_change_gives_cubases_own_time_of_the_bar():
    """A tempo change before the bar: the model's seconds land elsewhere (rejected), and the corrected input
    finds the seconds Cubase has for the bar (the render origin under a tempo track)."""
    from neocp.clients.timeline import Timeline, check_timeline
    tl = Timeline(120.0, 4)
    b = _TBridge(_actual)
    r = check_timeline(b, tl, [17.0])
    p = r["points"][0]
    assert r["check"] == "rejected" and p["verified"] and p["cubase_s"] == pytest.approx(34.0, abs=0.002)


def test_markers_are_checked_against_cubase_before_insertion(mock_bridge, tmp_path, monkeypatch):
    """Round 3, M-01: the report's bar of an event 1.5 s after bar 17 (34 s) is 18.75 at a constant tempo,
    but Cubase has bar 18 there: the markers are refused, none inserted."""
    import neocp.clients.timeline as T
    from neocp.tools import markers as TM
    monkeypatch.setattr(TM, "_add_track_dialog_open", lambda: False)
    ev = {"clicks": [{"t_s": 1.5, "tc": "a", "project_tc": "b", "bar": 1 + 35.5 / 2.0, "excess_db": 20}]}
    rep = tmp_path / "voice_report_m.json"
    rep.write_text(json.dumps({"all_events": ev}), encoding="utf-8")
    real = T.check_timeline
    monkeypatch.setattr(T, "check_timeline", lambda b, tl, bars: real(_TBridge(_actual), tl, bars))
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.mark_report_events, report=str(rep), dry_run=False, ignore_stale=True)
    assert "other times" in r["error"] and r["timeline_check"]["check"] == "rejected"
    assert "Marker/Insert Marker" not in mock_bridge.link.query()["executed"][n0:]
    # where Cubase agrees with the report's tempo, they go in
    monkeypatch.setattr(T, "check_timeline", real)
    ev["clicks"][0]["bar"] = 1 + 40.0 / 2.0
    rep.write_text(json.dumps({"all_events": ev}), encoding="utf-8")
    r = call(S.mark_report_events, report=str(rep), dry_run=False, ignore_stale=True)
    assert r["placed"] == 1 and r["timeline_check"]["check"] == "confirmed"


# ----------------------------------------------------------------------------- round 4

def test_render_origin_needs_a_typed_time_on_its_bar(mock_bridge, tmp_path, monkeypatch):
    """Cubase that does not follow times typed into the Seconds display gives no verified origin."""
    from neocp.clients.timeline import Timeline, check_timeline
    from neocp.tools import render as TR
    tl = Timeline(120.0, 4)
    _render_env(mock_bridge, tmp_path, monkeypatch, ["Test", "Other", "Test (R)"])

    class NoSecondaryWrites(_TBridge):
        def bar_at_text(self, text):
            return None  # Cubase ignores times typed into the Seconds display
    monkeypatch.setattr(TR, "check_timeline",
                        lambda b, tl_, bars: check_timeline(NoSecondaryWrites(_model(tl)), tl_, bars))
    r = call(S.render_range, 17.0, 19.0, unit="bars", track="Test", analyze=False)
    assert r["origin"]["verified"] is False


def _marker_report(tmp_path, ev, **prov):
    rep = tmp_path / "voice_report_mk.json"
    data = {"all_events": {"clicks": [ev]}}
    if prov:
        data["provenance"] = {"schema": 2, "created_at": time.time(), "project": "Proj", "track": "Test", **prov}
    rep.write_text(json.dumps(data), encoding="utf-8")
    return rep


def test_markers_use_the_reports_own_meter(mock_bridge, tmp_path, monkeypatch):
    """Round 4, M-01: a 3/4 report at 120 BPM puts project second 6 on bar 5; the project (mock) is 4/4, where
    bar 5 is at 8 s. With the caller's default meter the check would pass at 8 s; the report's meter rejects."""
    from neocp.tools import markers as TM
    monkeypatch.setattr(TM, "_add_track_dialog_open", lambda: False)
    ev = {"t_s": 6.0, "tc": "a", "project_tc": "b", "bar": 5.0, "excess_db": 20}
    rep = _marker_report(tmp_path, ev, mapping={"kind": "file", "file_offset_s": 0.0, "bpm": 120.0,
                                                 "beats_per_bar": 3})
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.mark_report_events, report=str(rep), dry_run=False, ignore_stale=True)
    assert r["timeline_check"]["check"] == "rejected" and r["timeline_check"]["points"][0]["model_s"] == 6.0
    assert "Marker/Insert Marker" not in mock_bridge.link.query()["executed"][n0:]


def test_markers_from_an_unverified_render_need_the_assumption(mock_bridge, tmp_path, monkeypatch):
    from neocp.tools import markers as TM
    monkeypatch.setattr(TM, "_add_track_dialog_open", lambda: False)
    ev = {"t_s": 2.0, "tc": "a", "project_tc": "b", "bar": 1 + 10.0 / 2.0, "excess_db": 20}
    rep = _marker_report(tmp_path, ev, mapping={"kind": "render", "verified": False, "file_offset_s": 8.0,
                                                 "bpm": 120.0, "beats_per_bar": 4})
    r = call(S.mark_report_events, report=str(rep), dry_run=False, ignore_stale=True)
    assert "was not read from Cubase" in r["error"]
    r = call(S.mark_report_events, report=str(rep), dry_run=False, ignore_stale=True, assume_constant_tempo=True)
    assert r["placed"] == 1


def test_marker_bar_must_match_the_events_project_time(mock_bridge, tmp_path, monkeypatch):
    from neocp.tools import markers as TM
    monkeypatch.setattr(TM, "_add_track_dialog_open", lambda: False)
    ev = {"t_s": 2.0, "tc": "a", "project_tc": "b", "bar": 9.0, "excess_db": 20}  # 16 s, not 2 + 8 = 10 s
    rep = _marker_report(tmp_path, ev, mapping={"kind": "file", "file_offset_s": 8.0, "bpm": 120.0,
                                                 "beats_per_bar": 4})
    r = call(S.mark_report_events, report=str(rep), dry_run=False, ignore_stale=True)
    assert "not at the event's project time" in r["error"]


# ----------------------------------------------------------------------------- round 5

def test_marker_insertion_stops_when_cursor_move_is_ignored(mock_bridge, tmp_path, monkeypatch):
    """Round 5, M-01: the time check passes, then Cubase ignores the move to the second marker: it is not
    inserted at the previous position; the run stops and says one marker went in."""
    from neocp.tools import markers as TM
    monkeypatch.setattr(TM, "_add_track_dialog_open", lambda: False)
    monkeypatch.setattr(TM, "time", type("T", (), {"sleep": staticmethod(lambda s: None)}))
    ev = {"clicks": [{"t_s": 10.0, "tc": "a", "project_tc": "b", "bar": 6.0, "excess_db": 30},
                     {"t_s": 20.0, "tc": "c", "project_tc": "d", "bar": 11.0, "excess_db": 20}]}
    rep = tmp_path / "voice_report_two.json"
    rep.write_text(json.dumps({"all_events": ev}), encoding="utf-8")
    monkeypatch.setattr(TM, "_check_marker_bars", lambda *a, **kw: {"check": "confirmed"})
    real = mock_bridge.request
    moves = {"n": 0}

    def request(op, *a, **p):
        if op == "time" and p.get("locator") == "cursor":
            moves["n"] += 1
            if moves["n"] == 2:
                return {}  # Cubase ignores this move
        return real(op, *a, **p)
    monkeypatch.setattr(mock_bridge, "request", request)
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.mark_report_events, report=str(rep), dry_run=False, ignore_stale=True)
    assert "could not be put on bar 11.0" in r["error"] and r["placed"] == 1 and r["failed_marker"] == 2
    assert mock_bridge.link.query()["executed"][n0:].count("Marker/Insert Marker") == 1


def test_marker_consistency_allows_the_reports_rounding():
    """Round 5, m-01: at 40 BPM a bar rounded to 0.001 is up to 3 ms off: a correct report passes."""
    from neocp import voice as V
    from neocp.tools import markers as TM
    import neocp.clients.timeline as T
    tl = V._Timeline(0.0, 0.0, 40.0, 4)
    events = [dict(tl.mark(t), n=i + 1) for i, t in enumerate(x / 1000.0 for x in range(10000, 10600, 7))]
    worst = max(abs((e["bar"] - 1) * 6.0 - e["t_s"]) for e in events)
    assert worst > 0.002  # the old 2 ms limit would have refused this report

    class B:
        transport = {"tempo": 40.0}
    data = {"provenance": {"mapping": {"kind": "file", "file_offset_s": 0.0, "bpm": 40.0, "beats_per_bar": 4}}}
    orig = T.require_timeline
    try:
        T.require_timeline = lambda b, tl_, bars, allow: {"check": "confirmed"}
        assert TM._check_marker_bars(B(), data, events, 4, False)["check"] == "confirmed"
        events[0]["bar"] = round(events[0]["bar"] + 0.002, 3)  # 12 ms off: not this report's rounding
        with pytest.raises(Exception, match="not at the event's project time"):
            TM._check_marker_bars(B(), data, events, 4, False)
    finally:
        T.require_timeline = orig
