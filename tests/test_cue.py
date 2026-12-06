import json

from neocp import server as S


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


def test_cue_send_and_control_room_channel(mock_bridge):
    r = call(S.set_cue_send, 0, on=True, pre_fader=True, normalized=0.6, pan=0.25)
    assert "error" not in r, r
    assert r["on"] is True and r["pre_fader"] is True and abs(r["level"]["value"] - 0.6) < 1e-3
    assert abs(r["pan"]["value"] - 0.25) < 1e-3
    r = call(S.control_room_channel, "phones", 0, level=0.5, click=True)
    if "error" not in r:  # the mock may have no Control Room
        assert abs(r["level"]["value"] - 0.5) < 1e-3 and r["click"]["value"] == 1.0
    assert "error" in call(S.control_room_channel, "speakers", 0)
