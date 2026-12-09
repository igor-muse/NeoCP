import json

from neocp import server as S
from neocp.tools.markers import plan_markers


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


def _ev(t, **kw):
    return {"t_s": t, "tc": f"t{t}", "project_tc": f"p{t}", "bar": 1 + t / 2.0, **kw}


EVENTS = {
    "clicks": [_ev(10.0, excess_db=20), _ev(10.5, excess_db=30), _ev(40.0, excess_db=18)],
    "sibilance": [_ev(20.0, excess_db=-1), _ev(21.0, excess_db=2)],
    "jumps": [_ev(30.0, change_db=-9)],
}


def test_plan_takes_worst_in_turn_and_keeps_gap():
    plan = plan_markers(EVENTS, ["clicks", "sibilance", "jumps"], max_markers=4, min_gap_s=1.0)
    assert [p["t_s"] for p in plan] == [10.5, 21.0, 30.0, 40.0]  # 10.0 is too close to the worse 10.5
    assert [p["kind"] for p in plan] == ["clicks", "sibilance", "jumps", "clicks"]
    assert plan[0]["what"] == "click +30.0 dB" and plan[2]["what"] == "level jump -9 dB"


def test_tool_dry_run_and_insert(mock_bridge, tmp_path, monkeypatch):
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path))
    rep = tmp_path / "voice_report_x_20260101-000000.json"
    rep.write_text(json.dumps({"all_events": EVENTS}), encoding="utf-8")
    # newest report by default: one without provenance (older NeoCP) must be named
    assert "no provenance" in call(S.mark_report_events, kinds=["clicks", "jumps"])["error"]
    r = call(S.mark_report_events, report=str(rep), kinds=["clicks", "jumps"])
    assert r["dry_run"] and r["count"] == 3 and [m["n"] for m in r["markers"]] == [1, 2, 3]
    r = call(S.mark_report_events, report=str(rep), kinds=["clicks", "jumps"], dry_run=False, start_at=2)
    assert r["placed"] == 2 and "error" not in r
    executed = mock_bridge.link.query()["executed"]
    assert executed.count("Marker/Insert Marker") == 2
    assert json.loads((tmp_path / "voice_report_x_20260101-000000_markers.json").read_text())[0]["n"] == 1


def test_tool_refuses_report_without_bars(mock_bridge, tmp_path):
    rep = tmp_path / "voice_report_y.json"
    ev = {"clicks": [{"t_s": 1.0, "tc": "a", "project_tc": None, "bar": None, "excess_db": 20}]}
    rep.write_text(json.dumps({"all_events": ev}), encoding="utf-8")
    r = call(S.mark_report_events, report=str(rep))
    assert "error" in r and "bar" in r["error"]
