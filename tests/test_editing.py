import json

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
    r = call(S.shorten_pauses)
    assert r["dry_run"] and r["count"] == 2 and r["removed_s"] == 6.4
    assert r["cuts"][0]["bars"] == [4.7, 5.8]  # 1 + (6.4 + 1) / 2
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    monkeypatch.setattr(ED, "_select_exclusive", lambda b, name, idx: [name])
    r = call(S.shorten_pauses, track="Test", dry_run=False)
    assert r["done"] == 2 and r["track"] == "Test"
    executed = mock_bridge.link.query()["executed"]
    assert executed.count("Edit/Delete Time") == 2 and "Channel & Track Visibility/ShowSelected" in executed
    assert executed[-1] != "Edit/Delete Time"  # visibility and tool restored afterwards


def test_edit_range_dry_run_and_errors(mock_bridge, monkeypatch):
    monkeypatch.setattr(ED, "_source_track", lambda b, t: ("Test", 0))
    r = call(S.edit_range, 2.0, 4.0, "split", track="Test")
    assert r["dry_run"] and r["bars"] == [2.0, 3.0]
    assert "error" in call(S.edit_range, 2.0, 4.0, "explode", track="Test")
    assert "error" in call(S.edit_range, 4.0, 2.0, track="Test")


def test_cue_send_and_control_room_channel(mock_bridge):
    r = call(S.set_cue_send, 0, on=True, pre_fader=True, normalized=0.6, pan=0.25)
    assert "error" not in r, r
    assert r["on"] is True and r["pre_fader"] is True and abs(r["level"]["value"] - 0.6) < 1e-3
    assert abs(r["pan"]["value"] - 0.25) < 1e-3
    r = call(S.control_room_channel, "phones", 0, level=0.5, click=True)
    if "error" not in r:  # the mock may have no Control Room
        assert abs(r["level"]["value"] - 0.5) < 1e-3 and r["click"]["value"] == 1.0
    assert "error" in call(S.control_room_channel, "monitor", 0)
