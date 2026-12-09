import json

import pytest

from neocp import server as S
from neocp.tools import editing as ED
from neocp.tools.editing import plan_pause_cuts


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


def _ph(t, end):
    return {"t_s": t, "end_s": end, "bar": 1 + (t + 1.0) / 2.0}  # 120 bpm, 4/4, project = file + 1 s


PHRASES = [_ph(0.0, 3.0), _ph(3.5, 6.0), _ph(9.0, 12.0), _ph(17.0, 20.0)]


def test_plan_cuts_long_pauses_only():
    cuts = plan_pause_cuts(PHRASES, min_pause_s=2.0, keep_s=0.8)
    assert [c["pause_s"] for c in cuts] == [3.0, 5.0]
    assert cuts[0]["cut_from_s"] == 6.4 and cuts[0]["cut_to_s"] == 8.6 and cuts[0]["removed_s"] == 2.2
    longest = plan_pause_cuts(PHRASES, min_pause_s=2.0, keep_s=0.8, max_cuts=1)
    assert [c["pause_s"] for c in longest] == [5.0]


def _report(path, project="Proj", track=None, created_at=None):
    import time
    prov = {"schema": 2, "report_id": "r1", "created_at": created_at or time.time(), "project": project,
            "track": track}
    path.write_text(json.dumps({"all_events": {"phrases": PHRASES}, "provenance": prov}), encoding="utf-8")
    return path


def test_shorten_pauses_dry_run_and_cut(mock_bridge, tmp_path, monkeypatch, lock_sim, seconds_display):
    from neocp.tools import journal as J
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    rep = _report(tmp_path / "voice_report_v_20260101-000000.json", track="Test")
    (tmp_path / "voice_report_v_20260101-000000_markers.json").write_text("[]", encoding="utf-8")  # newer, not a report
    r = call(S.shorten_pauses)
    assert r["dry_run"] and r["count"] == 2 and r["removed_s"] == 6.4
    assert r["cuts"][0]["bars"] == [4.7, 5.8]  # 1 + (6.4 + 1) / 2
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    sim = lock_sim()
    r = call(S.shorten_pauses, track="Test", dry_run=False)
    assert r["done"] == 2 and r["fades"] == 2 and r["track"] == "Test", r
    assert r["timeline_check"]["check"] == "confirmed"
    assert r["lock_guard"] == {"existing_locks": False, "locks_cleared": False, "unlock_all": "dispatched", "unlock_verified": False}
    executed = mock_bridge.link.query()["executed"]
    assert executed.count("Edit/Delete Time") == 2 and executed.count("Audio/Crossfade") == 2
    assert "Edit/Select in Loop" not in executed
    # lock guard: everything locked (no Unlock first: a dialog would reveal locks set before), the lock
    # confirmed by a second Lock that opens the dialog, this track unlocked, everything unlocked at the end
    i = executed.index("Edit/Select All")
    assert executed[i:i + 6] == ["Edit/Select All", "Edit/Lock", "Edit/Lock", "Edit/Select None",
                                 "Edit/Select All on Tracks", "Edit/Unlock"]
    assert executed.index("Edit/Unlock") < executed.index("Edit/Delete Time")
    assert executed[-3:] == ["Edit/Select All", "Edit/Unlock", "Edit/Select None"]
    sim.windows()  # replay the last commands
    assert sim.locked == set() and sim.dialogs == 1
    assert executed.index("Edit/Delete Time") < executed.index("Audio/Crossfade")


def test_edit_range_without_fades(mock_bridge, monkeypatch, lock_sim, seconds_display):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False, fade_ms=0)
    assert r["done"] == 1 and r["fades"] == 0
    ex = mock_bridge.link.query()["executed"]
    assert "Audio/Crossfade" not in ex and ex.count("Edit/Lock") == 2  # lock + confirming probe
    r = call(S.edit_range, 2.0, 4.0, "delete", track="Test", dry_run=False)
    assert r["fades"] == 2
    assert mock_bridge.link.query()["executed"].count("Audio/Adjust Fades to Range") == 2


def test_edit_refuses_when_selection_is_wrong(mock_bridge, monkeypatch):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name, "Edited"])
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False)
    assert "error" in r
    assert "Edit/Delete Time" not in mock_bridge.link.query()["executed"]


def test_fix_spot_gain_and_mute(mock_bridge, monkeypatch, lock_sim, seconds_display):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()
    r = call(S.fix_spot, 10.0, 10.5, gain_db=-3.4, track="Test")
    assert r["dry_run"] and r["gain_db"] == -3 and r["bars"] == [6.0, 6.25]
    r = call(S.fix_spot, 10.0, 10.5, gain_db=-3.4, track="Test", dry_run=False, fade_mode="exact", verify=False)
    assert r["done"] == 1 and r["fades"] == 2
    ex = mock_bridge.link.query()["executed"]
    assert ex.count("Edit/Split at Cursor") == 2 and ex.count("Audio/Decrement Event Volume") == 3
    assert ex.count("Audio/Crossfade") == 2 and "Edit/Lock" in ex
    # fast mode: no lock guard, one crossfade command for every join of the track
    r = call(S.fix_spot, 12.0, 12.5, gain_db=2, track="Test", dry_run=False, verify=False)
    assert r["done"] == 1 and r["fades"] == 1 and "crossfades" in r
    ex = mock_bridge.link.query()["executed"]
    assert ex.count("Audio/Crossfade") == 3 and ex.count("Edit/Lock") == 2
    i = len(ex) - 1 - ex[::-1].index("Audio/Crossfade")
    assert ex[i - 1] == "Edit/Select All on Tracks" and ex.index("Audio/Increment Event Volume") < i
    assert "error" in call(S.fix_spot, 1.0, 2.0, track="Test", fade_mode="smooth")
    r = call(S.fix_spot, 20.0, 20.2, action="mute", track="Test", dry_run=False, fade_ms=0, verify=False)
    ex = mock_bridge.link.query()["executed"]
    assert r["fades"] == 0 and "Edit/Mute Events" in ex and "Edit/Mute" not in ex
    assert "error" in call(S.fix_spot, 1.0, 2.0, action="boost", track="Test")
    assert "gain_db" in call(S.fix_spot, 1.0, 2.0, gain_db=12, track="Test")["error"]  # refused, not clipped to +6


def test_edit_range_dry_run_and_errors(mock_bridge, monkeypatch):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    r = call(S.edit_range, 2.0, 4.0, "split", track="Test")
    assert r["dry_run"] and r["bars"] == [2.0, 3.0]
    assert "error" in call(S.edit_range, 2.0, 4.0, "explode", track="Test")
    assert "error" in call(S.edit_range, 4.0, 2.0, track="Test")



def test_level_voice_event_gain(mock_bridge, tmp_path, monkeypatch):
    from voice_synth import make
    from neocp.tools import voice as TV
    wav = str(tmp_path / "v.wav")
    truth = make(wav)
    r = call(S.level_voice, "Test", 0.0, 40.0, source_file=wav, method="event_gain")
    assert r["dry_run"] and r["count"] >= 1 and all(s["gain_db"] == int(s["gain_db"]) for s in r["spots"])
    loud = [s for s in r["spots"] if s["gain_db"] < 0][0]
    assert abs(loud["start_s"] - truth["loud"]) < 1.0
    monkeypatch.setattr(TV, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    r = call(S.level_voice, "Test", 0.0, 40.0, source_file=wav, method="event_gain", dry_run=False, max_spots=1,
             min_change_db=3, verify=False)
    assert ("done" in r and r["done"] == r["count"]) or "max_spots" in r.get("error", "")
    assert "error" in call(S.level_voice, "Test", 0.0, 40.0, source_file=wav, method="magic")


def test_editor_windows_are_closed(mock_bridge, monkeypatch, lock_sim):
    from neocp import winui
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    calls = []
    sim = lock_sim()

    def fake_close(prefixes, settle=0.4):
        calls.append(prefixes)
        got = sim.windows()
        return ["Crossfade: a -> b - Test"] if len(calls) == 4 else got  # 1: lock, 2: late look, 3: probe, 4: the edit
    monkeypatch.setattr(winui, "close_host_windows", fake_close)
    monkeypatch.setattr(winui, "activate_project", lambda: True)
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False)
    assert r["editors_closed"] == ["Crossfade: a -> b - Test"] and r["done"] == 1


def test_existing_locks_refuse_the_range_edit(mock_bridge, monkeypatch, lock_sim):
    """B-01: Lock on a project that has locked events opens the dialog: the edit is refused with nothing changed
    (no Unlock is ever sent, so the old locks survive)."""
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    sim = lock_sim(locked={"Other"})
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False)
    assert "locked events" in r["error"] and r["existing_locks"] is True
    ex = mock_bridge.link.query()["executed"][n0:]
    assert "Edit/Delete Time" not in ex and "Edit/Unlock" not in ex and ex[-1] == "Edit/Select None"
    sim.windows()
    assert sim.locked == {"Other"}


def test_existing_locks_cleared_on_purpose(mock_bridge, monkeypatch, lock_sim):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    sim = lock_sim(locked={"Other"})
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False, unlock_locked_events=True,
             fade_ms=0)
    assert r["done"] == 1 and r["lock_guard"]["locks_cleared"] and "warning_locks" in r
    sim.windows()
    assert sim.locked == set()


def test_unconfirmed_lock_guard_refuses(mock_bridge, monkeypatch, lock_sim):
    """B-01: without the confirming dialog (focus elsewhere: Lock did nothing) the guard is not in place, and
    NeoCP does not own any lock: no Unlock on every event follows."""
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    sim = lock_sim(locked={"Other"}, ignore={"Edit/Lock"})
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False)
    assert "could not be shown to take effect" in r["error"]
    ex = mock_bridge.link.query()["executed"]
    assert "Edit/Delete Time" not in ex and "Edit/Unlock" not in ex
    sim.windows()
    assert sim.locked == {"Other"}


def test_journal_and_stale_reports(mock_bridge, tmp_path, monkeypatch, lock_sim):
    import time
    from neocp.tools import journal as J
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    rep = _report(tmp_path / "voice_report_v_20260101-000000.json", created_at=time.time() - 100)
    lock_sim()
    call(S.fix_spot, 10.0, 10.5, gain_db=-2, track="Test", dry_run=False, fade_ms=0, verify=False)
    assert "warning" not in call(S.fix_spot, 10.0, 10.5, track="Test")  # gain changes do not move time
    call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False, fade_ms=0)
    j = call(S.edit_journal)
    assert j["count"] == 2 and j["time_moving_edits"] == 1 and j["pieces_changed"] == 1
    assert j["entries"][0]["gain_db"] == -2 and j["entries"][1]["seconds_removed"] == 2.0
    assert "no longer match" in call(S.fix_spot, 10.0, 10.5, track="Test")["warning"]
    r = call(S.shorten_pauses, track="Test")
    assert "older than 1 edit" in r["error"]
    assert call(S.shorten_pauses, track="Test", ignore_stale=True)["count"] == 2
    assert "older than" in call(S.mark_report_events)["error"]
    _report(rep)  # a new report (its provenance time counts, not the file's)
    assert call(S.shorten_pauses, track="Test")["count"] == 2
    monkeypatch.setattr(J, "_project", lambda: "Other")
    assert call(S.edit_journal)["count"] == 0 and call(S.edit_journal, all_projects=True)["count"] == 2


def test_remove_render_only_the_new_track(monkeypatch):
    from neocp.tools import voice as TV
    from neocp.tools import tracks as TT
    asked = []
    monkeypatch.setattr(TT.remove_tracks, "__wrapped__", lambda names, confirm=False: asked.append(names) or {"removed": names})
    res = {}
    TV._remove_render({"track": "Edited ", "render_track": "Edited  (R)"}, res)
    assert res["render_removed"] and asked == [["Edited  (R)"]]
    res = {}
    TV._remove_render({"track": "Edited ", "render_track": ["a (R)", "b (R)"]}, res)
    assert res["render_removed"] is False and len(asked) == 1


def test_journal_forget(tmp_path, monkeypatch):
    from neocp.tools import journal as J
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(J, "_project", lambda: "P")
    J.record("fix_spot", "Edited  (R)", "gain", [1, 2], gain_db=-1)
    J.record("fix_spot", "Edited ", "gain", [1, 2], gain_db=-1)
    assert J.forget("Edited  (R)") == 1
    assert [e["track"] for e in J.entries()] == ["Edited"]


def test_batches_run_in_the_script(mock_bridge):
    from neocp.bridge import CubaseError
    r = mock_bridge.seq([["c", "Edit", "Select None"], ["t", "cursor", "5.1.1.0", "primary"],
                         ["c", "Audio", "Decrement Event Volume"], ["c", "Audio", "Decrement Event Volume"],
                         ["i"], ["c", "Edit", "Select None"]])
    assert r["steps"] == 6 and r["idles"] >= 2
    ex = mock_bridge.link.query()["executed"]
    assert ex[-4:] == ["Edit/Select None", "Audio/Decrement Event Volume", "Audio/Decrement Event Volume",
                       "Edit/Select None"]
    with pytest.raises(CubaseError):
        mock_bridge.seq([["c", "Edit", "No Such Command"]])


def test_group_that_opened_an_editor_is_reported_not_replayed(mock_bridge, monkeypatch, lock_sim):
    """M-09: every fade group runs in a batch of its own and nothing is replayed; a group whose batch opened an
    editor is marked in the journal instead."""
    from neocp import winui
    from neocp.tools import journal as J
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    calls = []
    sim = lock_sim()

    def fake_close(prefixes, settle=0.4):
        calls.append(1)
        got = sim.windows()
        return ["Crossfade: a -> b - Test"] if len(calls) == 4 else got  # lock, late look, probe, then the spot
    monkeypatch.setattr(winui, "close_host_windows", fake_close)
    monkeypatch.setattr(winui, "activate_project", lambda: True)
    r = call(S.fix_spot, 10.0, 10.5, gain_db=-2, track="Test", dry_run=False, fade_mode="exact", verify=False)
    assert r["done"] == 1 and r["editors_closed"] and r["batches"] >= 5
    assert r["confirmation"].startswith("dispatched")
    assert mock_bridge.link.query()["executed"].count("Audio/Crossfade") == 2  # once per group, no replay
    e = J.entries("Test", project=None)[-1]
    assert e["status"] == "dispatched" and e["fades_unconfirmed"] == [0]


def test_level_voice_max_boost(mock_bridge, tmp_path):
    from voice_synth import make
    wav = str(tmp_path / "v.wav")
    make(wav)
    base = call(S.level_voice, "Test", 0.0, 40.0, source_file=wav, method="event_gain")
    r = call(S.level_voice, "Test", 0.0, 40.0, source_file=wav, method="event_gain", max_boost_db=0)
    assert r["dry_run"] and "skipped_quiet" in r and r["skipped_quiet_count"] == len(r["skipped_quiet"])
    assert all(s["gain_db"] <= 0 for s in r["spots"])
    assert r["count"] == sum(1 for s in base["spots"] if s["gain_db"] < 0) or r["count"] <= base["count"]
    for q in r["skipped_quiet"]:
        assert q["boost_needed_db"] > 0 and q["bars"][1] > q["bars"][0] and q["duration_s"] > 0
    assert "skipped_quiet" not in base
    a = call(S.level_voice, 0, 0.0, 40.0, source_file=wav, max_boost_db=0)
    assert "points" in a, a
    assert all(p["gain_db"] <= 0 for p in a["points"]) and "skipped_quiet_count" in a
    assert "error" in call(S.level_voice, "Test", 0.0, 40.0, source_file=wav, max_boost_db=-1)


def test_prepare_spots_skips_short_and_recuts_inside():
    # 120 bpm, 4/4: one bar = 2 s
    spots = [{"bars": [10.0, 10.0175], "action": "gain", "gain_db": -15},   # 35 ms
             {"bars": [20.0, 21.0], "action": "gain", "gain_db": -2},       # earlier cut at 20.5 inside
             {"bars": [30.0, 31.0], "action": "gain", "gain_db": 1}]        # earlier cut 10 ms from its end
    ok, skipped = ED._prepare_spots(spots, [20.5, 30.995], 120.0, 4, 40.0)
    assert [s["bars"] for s in skipped] == [[10.0, 10.0175], [30.0, 31.0]]
    assert "35 ms" in skipped[0]["reason"] and "earlier cuts" in skipped[1]["reason"]
    assert ok[0]["recut"] == [20.5] and ok[0]["parts"] == [[20.0, 20.5], [20.5, 21.0]]


def test_fix_spot_short_piece_is_skipped(mock_bridge, monkeypatch):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    r = call(S.fix_spot, 24.419, 24.454, gain_db=-15, track="Test", dry_run=False)
    assert r["skipped"] and "shorter than min_piece_ms" in r["reason"] and "done" not in r
    assert "Edit/Split at Cursor" not in mock_bridge.link.query()["executed"]


def test_spot_parts_each_get_the_change(mock_bridge, monkeypatch):
    from neocp.tools import journal as J
    monkeypatch.setattr(J, "_project", lambda: "Proj")  # earlier cuts count only in an identified project
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    J.record("fix_spot", "Test", "gain", [6.1, 6.2], gain_db=-1)
    r = call(S.fix_spot, 10.0, 10.5, gain_db=-2, track="Test", dry_run=False, verify=False, fade_ms=0)
    assert r["parts"] == [[6.0, 6.1], [6.1, 6.2], [6.2, 6.25]] and r["done"] == 1
    ex = mock_bridge.link.query()["executed"]
    assert ex.count("Edit/Split at Cursor") == 4 and ex.count("Audio/Decrement Event Volume") == 6


def test_edits_refuse_other_time_formats(mock_bridge, monkeypatch):
    import time as _t
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    mock_bridge.transport["cursor_format"] = "Timecode"
    t0 = _t.time()
    for r in (call(S.fix_spot, 10.0, 10.5, track="Test", dry_run=False),
              call(S.level_voice, "Test", 0.0, 10.0, method="event_gain"),
              call(S.edit_range, 2.0, 4.0, "split", track="Test", dry_run=False),
              call(S.render_range, 2.0, 4.0, track="Test")):
        assert "Bars+Beats" in r["error"]
    assert _t.time() - t0 < 5
    assert "Edit/Split at Cursor" not in mock_bridge.link.query()["executed"]


def test_self_check_finds_a_change_on_the_wrong_piece(tmp_path):
    import numpy as np
    import soundfile as sf
    from neocp.tools import selfcheck as SC
    sr = 8000
    rng = np.random.default_rng(1)
    t = np.arange(sr * 30) / sr
    ref = (0.01 * np.sin(2 * np.pi * 220 * t) * (1 + 0.3 * rng.standard_normal(t.size))).astype(np.float32)
    plan = [(5.0, 7.0, -4.0), (12.0, 12.5, 3.0), (20.0, 23.0, -2.0)]
    def render(pieces, offset_db=18.0):
        x = ref * 10 ** (offset_db / 20)
        for a, b, g in pieces:
            x[int(a * sr):int(b * sr)] *= 10 ** (g / 20)
        return x
    sf.write(tmp_path / "ref.wav", ref, sr, subtype="FLOAT")
    sf.write(tmp_path / "good.wav", render(plan), sr, subtype="FLOAT")
    sf.write(tmp_path / "bad.wav", render([plan[0], (12.5, 30.0, 3.0), plan[2]]), sr, subtype="FLOAT")  # gain on the next event
    ok = SC.compare(SC.Reader(str(tmp_path / "ref.wav"), 0.0), SC.Reader(str(tmp_path / "good.wav"), 0.0),
                    plan, [], 0.0, 30.0, check_at=[21.0])
    assert ok["ok"] and ok["offset_db"] == 18.0 and ok["check_at"][0]["expected_db"] == -0.4
    bad = SC.compare(SC.Reader(str(tmp_path / "ref.wav"), 0.0), SC.Reader(str(tmp_path / "bad.wav"), 0.0),
                     plan, [], 0.0, 30.0)
    assert not bad["ok"] and any(m["kind"] == "untouched" and m["diff_db"] == 3.0 for m in bad["mismatches"])


def test_failed_fade_after_delete_time_still_makes_reports_stale(mock_bridge, tmp_path, monkeypatch, lock_sim):
    """M-05: Delete Time ran, then its crossfade failed: the edit is in the journal (partial) and the older voice
    report is stale."""
    import time
    from neocp.tools import journal as J
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    _report(tmp_path / "voice_report_v_20260101-000000.json", created_at=time.time() - 100)
    lock_sim()
    mock_bridge.link._w("fail Audio/Crossfade")
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False, fade_ms=20)
    assert "error" in r and "Edit/Delete Time" in mock_bridge.link.query()["executed"]
    e = J.entries("Test")[-1]
    assert e["status"] == "partial" and e["shifts_time"] and "raised" in e["error"]
    assert "older than 1 edit" in call(S.shorten_pauses, track="Test")["error"]


def test_journal_status_of_a_failed_edit():
    from neocp.bridge import CubaseError, OutcomeUnknown
    assert ED._failed_status(CubaseError("refused", {"not_sent": True}), 0) is None
    assert ED._failed_status(CubaseError("x", {"batch": {"state": "cancelled", "dispatched": 0}}), 0) is None
    # a step that raised in Cubase counts as dispatched: it may have done part of its work
    assert ED._failed_status(CubaseError("x", {"batch": {"state": "failed", "dispatched": 1}}), 0) == "partial"
    assert ED._failed_status(OutcomeUnknown("x", {"batch": {"dispatched": None}}), 0) == "outcome_unknown"
    assert ED._failed_status(KeyboardInterrupt(), 0) == "outcome_unknown"
    assert ED._failed_status(CubaseError("refused", {"not_sent": True}), 1) == "partial"  # an earlier batch ran


def test_failed_lock_setup_is_cleaned_up(mock_bridge, monkeypatch, lock_sim):
    """M-06 / B-01: the lock batch fails half way: the context still deselects and restores the tool, but does not
    unlock every event (that would clear locks set before NeoCP started); the recovery is reported."""
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    lock_sim()
    mock_bridge.link._w("fail Edit/Lock")
    n0 = len(mock_bridge.link.query()["executed"])
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False)
    assert "raised" in r["error"] and "Edit > History" in r["cleanup_problems"][0]
    ex = mock_bridge.link.query()["executed"][n0:]
    assert "Edit/Delete Time" not in ex and "Edit/Unlock" not in ex and ex[-1] == "Edit/Select None"


def test_cleanup_is_not_sent_while_a_batch_outcome_is_unknown(mock_bridge, monkeypatch, lock_sim):
    from neocp.bridge import OutcomeUnknown
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    real = mock_bridge.seq

    def seq(steps, **kw):
        if ["c", "Edit", "Lock"] in steps:
            raise OutcomeUnknown("no final answer", {"batch": mock_bridge._fence("x-1", len(steps),
                                                                                 mock_bridge.boot, "test")})
        return real(steps, **kw)
    monkeypatch.setattr(mock_bridge, "seq", seq)
    monkeypatch.setattr(mock_bridge, "resolve_unknown", lambda: None)
    lock_sim()
    before = len(mock_bridge.link.query()["executed"])
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False)
    assert "no final answer" in r["error"]
    assert "cleanup skipped" in r["cleanup_problems"][0] and "Edit > History" in r["cleanup_problems"][0]
    assert mock_bridge.link.query()["executed"][before:] == ["Tool/Select Tool"]  # nothing after the lock batch
    mock_bridge.unknown = None


def test_fast_spot_edit_reports_cleanup_problems(mock_bridge, monkeypatch):
    """M-03 (round 2): the answer is built after the context, so a failed cleanup is in it."""
    from neocp.bridge import CubaseError
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    real_dismiss, real_seq = ED._dismiss_editors, mock_bridge.seq
    phase = {"exit": False}

    def dismiss(b, closed, **kw):
        if "settle" not in kw:  # only __exit__ calls it without a settle time
            phase["exit"] = True
        return real_dismiss(b, closed, **kw)

    def seq(steps, **kw):
        if phase["exit"]:
            raise CubaseError("cleanup batch refused")
        return real_seq(steps, **kw)
    monkeypatch.setattr(ED, "_dismiss_editors", dismiss)
    monkeypatch.setattr(mock_bridge, "seq", seq)
    r = call(S.fix_spot, 10.0, 10.5, gain_db=-2, track="Test", dry_run=False, fade_ms=0, verify=False)
    assert r["done"] == 1 and "cleanup batch refused" in r["cleanup_problems"][0]
