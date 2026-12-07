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


def test_shorten_pauses_dry_run_and_cut(mock_bridge, tmp_path, monkeypatch):
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    rep = tmp_path / "voice_report_v_20260101-000000.json"
    rep.write_text(json.dumps({"all_events": {"phrases": PHRASES}}), encoding="utf-8")
    (tmp_path / "voice_report_v_20260101-000000_markers.json").write_text("[]", encoding="utf-8")  # newer, not a report
    r = call(S.shorten_pauses)
    assert r["dry_run"] and r["count"] == 2 and r["removed_s"] == 6.4
    assert r["cuts"][0]["bars"] == [4.7, 5.8]  # 1 + (6.4 + 1) / 2
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    r = call(S.shorten_pauses, track="Test", dry_run=False)
    assert r["done"] == 2 and r["fades"] == 2 and r["track"] == "Test"
    executed = mock_bridge.link.query()["executed"]
    assert executed.count("Edit/Delete Time") == 2 and executed.count("Audio/Crossfade") == 2
    assert "Edit/Select in Loop" not in executed
    # lock guard: everything locked before the first range edit, unlocked at the end
    assert executed[:4] == ["Tool/Select Tool", "Edit/Select All", "Edit/Unlock", "Edit/Lock"]
    assert executed.index("Edit/Lock") < executed.index("Edit/Unlock", 3) < executed.index("Edit/Delete Time")
    assert executed[-3:] == ["Edit/Select All", "Edit/Unlock", "Edit/Select None"]
    assert executed.index("Edit/Delete Time") < executed.index("Audio/Crossfade")


def test_edit_range_without_fades(mock_bridge, monkeypatch):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False, fade_ms=0)
    assert r["done"] == 1 and r["fades"] == 0
    ex = mock_bridge.link.query()["executed"]
    assert "Audio/Crossfade" not in ex and ex.count("Edit/Lock") == 1
    r = call(S.edit_range, 2.0, 4.0, "delete", track="Test", dry_run=False)
    assert r["fades"] == 2
    assert mock_bridge.link.query()["executed"].count("Audio/Adjust Fades to Range") == 2


def test_edit_refuses_when_selection_is_wrong(mock_bridge, monkeypatch):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name, "Edited"])
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False)
    assert "error" in r
    assert "Edit/Delete Time" not in mock_bridge.link.query()["executed"]


def test_fix_spot_gain_and_mute(mock_bridge, monkeypatch):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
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
    assert ex.count("Audio/Crossfade") == 3 and ex.count("Edit/Lock") == 1
    i = len(ex) - 1 - ex[::-1].index("Audio/Crossfade")
    assert ex[i - 1] == "Edit/Select All on Tracks" and ex.index("Audio/Increment Event Volume") < i
    assert "error" in call(S.fix_spot, 1.0, 2.0, track="Test", fade_mode="smooth")
    r = call(S.fix_spot, 20.0, 20.2, action="mute", track="Test", dry_run=False, fade_ms=0, verify=False)
    ex = mock_bridge.link.query()["executed"]
    assert r["fades"] == 0 and "Edit/Mute Events" in ex and "Edit/Mute" not in ex
    assert "error" in call(S.fix_spot, 1.0, 2.0, action="boost", track="Test")
    assert call(S.fix_spot, 1.0, 2.0, gain_db=12, track="Test")["gain_db"] == 6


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


def test_editor_windows_are_closed(mock_bridge, monkeypatch):
    from neocp import winui
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    calls = []

    def fake_close(prefixes, settle=0.4):
        calls.append(prefixes)
        return ["Crossfade: a -> b - Test"] if len(calls) == 2 else []
    monkeypatch.setattr(winui, "close_host_windows", fake_close)
    monkeypatch.setattr(winui, "activate_project", lambda: True)
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False)
    assert r["editors_closed"] == ["Crossfade: a -> b - Test"] and r["done"] == 1


def test_lock_dialog_aborts(mock_bridge, monkeypatch):
    from neocp import winui
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    seq = iter([["Lock Event Attributes"]])
    monkeypatch.setattr(winui, "close_host_windows", lambda p, settle=0.4: next(seq, []))
    monkeypatch.setattr(winui, "activate_project", lambda: True)
    r = call(S.edit_range, 2.0, 4.0, "delete_time", track="Test", dry_run=False)
    assert "Lock Event Attributes" in r["error"]
    ex = mock_bridge.link.query()["executed"]
    assert "Edit/Delete Time" not in ex and ex[-2:] == ["Edit/Unlock", "Edit/Select None"]


def test_journal_and_stale_reports(mock_bridge, tmp_path, monkeypatch):
    import os
    import time
    from neocp.tools import journal as J
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    monkeypatch.setattr(J, "_project", lambda: "Proj")
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    rep = tmp_path / "voice_report_v_20260101-000000.json"
    rep.write_text(json.dumps({"all_events": {"phrases": PHRASES}}), encoding="utf-8")
    old = time.time() - 100
    os.utime(rep, (old, old))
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
    rep.touch()  # a new report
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


def test_batches_fall_back_on_an_old_script(mock_bridge, monkeypatch):
    from neocp.bridge import CubaseError
    real = mock_bridge.request

    def old_script(op, timeout=5.0, **kw):
        if op == "seq":
            raise CubaseError("unknown op seq")
        return real(op, timeout=timeout, **kw)
    monkeypatch.setattr(mock_bridge, "request", old_script)
    r = mock_bridge.seq([["c", "Edit", "Split at Cursor"], ["t", "cursor", "3.1.1.0", "primary"]])
    assert r["fallback"] and mock_bridge.link.query()["executed"][-1] == "Edit/Split at Cursor"


def test_groups_after_an_editor_window_run_again(mock_bridge, monkeypatch):
    from neocp import winui
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    calls = []

    def fake_close(prefixes, settle=0.4):
        calls.append(1)
        return ["Crossfade: a -> b - Test"] if len(calls) == 2 else []  # after the spot's batch
    monkeypatch.setattr(winui, "close_host_windows", fake_close)
    monkeypatch.setattr(winui, "activate_project", lambda: True)
    r = call(S.fix_spot, 10.0, 10.5, gain_db=-2, track="Test", dry_run=False, fade_mode="exact", verify=False)
    assert r["done"] == 1 and r["editors_closed"] and r["batches"] >= 5
    assert mock_bridge.link.query()["executed"].count("Audio/Crossfade") == 3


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
