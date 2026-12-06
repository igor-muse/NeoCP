import json

from neocp import server as S


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


def test_control_room_general_and_channels(mock_bridge):
    r = call(S.control_room, listen=True, listen_level=0.4, alert_dim=True, click_pan=0.25, next_downmix=True)
    assert "error" not in r, r
    assert r["listen"]["value"] == 1.0 and abs(r["listenlevel"]["value"] - 0.4) < 1e-3
    assert r["alertdim"]["value"] == 1.0 and abs(r["clickpan"]["value"] - 0.25) < 1e-3
    assert set(r["channels"]) >= {"phones", "cue", "monitor", "extin", "talkback"}
    for kind in ("monitor", "extin", "talkback"):
        r = call(S.control_room_channel, kind, 0, level=0.3, bypass_inserts=True)
        assert "error" not in r, r
        assert abs(r["level"]["value"] - 0.3) < 1e-3 and r["bypassinserts"]["value"] == 1.0
        assert "click" not in r
    r = call(S.control_room_channel, "phones", 1, listen=True, dim=True)
    assert r["listen"]["value"] == 1.0 and r["dim"]["value"] == 1.0 and "srccue0" in r["cue_sources"]


def test_control_room_source(mock_bridge):
    r = call(S.control_room_source, "external", 2, monitor=1)
    assert "error" not in r, r
    assert r["srcext"]["value"] == 1.0 and r["external_inputs"]["selext2"]["value"] == 1.0
    assert r["monitors"]["selmon1"]["value"] == 1.0
    r = call(S.control_room_source, "cue", 0, channel="phones0")
    assert r["srccue0"]["value"] == 1.0
    assert "error" in call(S.control_room_source, "cue", 0, channel="speakers")


def test_channel_meters_and_insert_viewer(mock_bridge):
    for k in ("sel.meterch0", "sel.metermaxch0", "sel.meterch1"):
        call(S.set_control, k, 0.5)
    r = call(S.channel_meters)
    assert "error" not in r, r
    assert {"meter", "peak", "max"} <= set(r)
    assert [c["channel"] for c in r["channels"]][:2] == [0, 1]
    assert r["channels"][0] == {"channel": 0, "meter": 0.5, "max": 0.5}
    r = call(S.insert_viewer, "focus", params_page="next", bypass=True)
    assert "error" not in r, r
    assert r["bypass"] is True and len(r["parameters"]) == 16
    assert "error" in call(S.insert_viewer, "empty", move="next")


def test_parameter_lock_and_changes(mock_bridge):
    r = call(S.parameter_edit_lock, 2, 10, lock=True)
    assert r["locked"] is True
    assert call(S.parameter_edit_lock, 2, 10)["locked"] is True
    assert call(S.parameter_edit_lock, 2, 10, lock=False)["locked"] is False
    r = call(S.host_object_changes)
    assert "changes" in r and r["count"] == len(r["changes"])
