"""set_display_target against a Cubase that sends display strings late (mock display = value * 100)."""
import json
import time

import pytest

from neocp import server as S
from neocp.bridge import CubaseError, _parse_number

KEY = "sel.pre.gain"


@pytest.fixture(autouse=True)
def _fast_quiet(monkeypatch):
    """The mock runs its idle loop every 5 ms, so a short quiet window is enough (Cubase: ~0.1 s)."""
    from neocp.bridge import CubaseBridge
    monkeypatch.setattr(CubaseBridge, "DISPLAY_QUIET_S", 0.04)


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


def _record_writes(b, monkeypatch):
    writes = []
    orig_set = b.set

    def rec(key, value, **kw):
        writes.append((key, value))
        orig_set(key, value)
    monkeypatch.setattr(b, "set", rec)
    return writes


def _start(b, value):
    b.set_and_wait(KEY, value)
    assert b.settle_display(KEY, timeout=3.0)


@pytest.mark.parametrize("delay", [(50, 50), (200, 200), (700, 700), (0, 700)])
def test_late_display_still_lands_on_target(mock_bridge, monkeypatch, delay):
    b = mock_bridge
    _start(b, 0.30)
    b.link.display_delay(*delay)
    writes = _record_writes(b, monkeypatch)
    # same shape as the live check (3 -> 4.3 -> 0 -> -6 -> 0), in mock units
    targets = [43.0, 30.0, 24.0] if delay[1] >= 700 else [43.0, 30.0, 24.0, 30.0]
    prev = 30.0
    for t in targets:
        st = b.set_display_target(KEY, t, tolerance=0.1)
        assert abs(st["value"] * 100 - t) <= 0.1
        assert abs(_parse_number(b.display(KEY)) - t) <= 0.1
        # the search never swings far past the old and the new value
        lo_v, hi_v = min(prev, t) / 100 - 0.26, max(prev, t) / 100 + 0.26
        assert all(lo_v <= v <= hi_v for k, v in writes if k == KEY), writes
        writes.clear()
        prev = t
    b.link.display_delay(0)


def test_display_lagging_behind_value_is_not_taken_for_the_new_one(mock_bridge):
    """The old search read the display 30 ms after the value echo: with a late display it saw the previous
    string and drifted to the end of the range (live: 4.3 dB became +24.1 dB, 0 dB became -42 dB)."""
    b = mock_bridge
    _start(b, 0.30)
    b.link.display_delay(200)
    for t in (43.0, 30.0):
        st = b.set_display_target(KEY, t, tolerance=0.1)
        assert abs(st["value"] * 100 - t) <= 0.1
    b.link.display_delay(0)


def test_timeout_restores_and_raises(mock_bridge, monkeypatch):
    b = mock_bridge
    _start(b, 0.30)
    monkeypatch.setattr(b, "DISPLAY_TIMEOUT_S", 0.4)
    b.link.display_delay(1500)
    with pytest.raises(CubaseError) as e:
        b.set_display_target(KEY, 43.0, tolerance=0.1)
    assert "no display" in str(e.value)
    assert "Restored the previous value" in str(e.value)
    assert abs(b.value(KEY) - 0.30) <= 0.002
    b.link.display_delay(0)
    time.sleep(1.6)  # let the late strings arrive before the next test


def test_out_of_range_target_restores_and_raises(mock_bridge):
    b = mock_bridge
    _start(b, 0.30)
    with pytest.raises(CubaseError) as e:
        b.set_display_target(KEY, 150.0, tolerance=0.1)
    assert "above the range" in str(e.value)
    assert abs(b.value(KEY) - 0.30) <= 0.002


def test_tool_returns_error_instead_of_success(mock_bridge, monkeypatch):
    b = mock_bridge
    _start(b, 0.30)
    r = call(S.set_pre_filter, gain_db=43.0)
    assert abs(r["gain"]["value"] - 0.43) <= 0.001
    monkeypatch.setattr(b, "DISPLAY_TIMEOUT_S", 0.4)
    b.link.display_delay(1500)
    r = call(S.set_pre_filter, gain_db=30.0)
    assert "error" in json.dumps(r).lower()
    assert abs(b.value(KEY) - 0.43) <= 0.002
    b.link.display_delay(0)
    time.sleep(1.6)


def test_value_snapped_by_cubase_is_accepted(mock_bridge):
    """EQ gain snaps to 0 dB near the middle (live: 0.5041 read back as 0.5): the step takes Cubase's value."""
    b = mock_bridge
    b.set_and_wait("sel.eq1.on", 1.0)
    b.link.display_delay(100)
    b.set_display_target("sel.eq1.gain", -6.0, tolerance=0.1)
    st = b.set_display_target("sel.eq1.gain", 0.3, tolerance=0.4)
    assert st["value"] == 0.5 and _parse_number(b.display("sel.eq1.gain")) == 0.0
    b.link.display_delay(0)

