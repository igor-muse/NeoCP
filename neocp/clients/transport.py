"""Transport client: positions, locators and their display formats."""
from __future__ import annotations

import re
import time
from typing import Any, List, Optional

from ..bridge import CubaseBridge, CubaseError


def _is_musical(fmt: Any) -> bool:
    f = str(fmt or "").lower()
    return (not f) or "bar" in f or "beat" in f or "musical" in f


def _position_string(b: CubaseBridge, bar: Optional[float], beat: float = 1, position: Optional[str] = None,
                     beats_per_bar: int = 4) -> str:
    """Position string in the PRIMARY time format (bars.beats.16th.ticks, or seconds)."""
    if position:
        return position
    if bar is None:
        raise ValueError("give bar or position")
    # 480 ticks per quarter note = 120 per 16th: Cubase accepts the ticks field (verified on 16.0.5)
    ticks = max(0, int(round(((bar - 1) * beats_per_bar + (beat - 1)) * 480)))
    if _is_musical(b.transport.get("cursor_format")):
        bars_, rem = divmod(ticks, beats_per_bar * 480)
        beats_, rem = divmod(rem, 480)
        six, tk = divmod(rem, 120)
        return f"{bars_ + 1}.{beats_ + 1}.{six + 1}.{tk}"
    tempo = float(b.transport.get("tempo") or 120.0)
    secs = ticks / 480 * 60.0 / tempo
    h, rem = divmod(secs, 3600)
    m, s_ = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s_:06.3f}"


def _locate_step(b: CubaseBridge, locator: str, bar: Optional[float], beat: float = 1,
                 position: Optional[str] = None, beats_per_bar: int = 4) -> List[Any]:
    """The "time" step of a batch (CubaseBridge.seq) that sets a locator: ["t", locator, value, display]."""
    if position is None and not _is_musical(b.transport.get("cursor_format")) and \
            _is_musical(b.transport.get("cursor2_format")) and b.transport.get("cursor2_format"):
        total16 = max(0, int(round(((bar - 1) * beats_per_bar + (beat - 1)) * 4)))
        bars_, rem = divmod(total16, beats_per_bar * 4)
        beats_, six = divmod(rem, 4)
        return ["t", locator, f"{bars_ + 1}.{beats_ + 1}.{six + 1}.0", "secondary"]
    return ["t", locator, _position_string(b, bar, beat, position, beats_per_bar), "primary"]


def _locate(b: CubaseBridge, locator: str, bar: Optional[float], beat: float = 1, position: Optional[str] = None,
            beats_per_bar: int = 4) -> str:
    """Set a locator; uses the secondary display when only it is musical (e.g. primary = timecode)."""
    _, loc, pos, disp = _locate_step(b, locator, bar, beat, position, beats_per_bar)
    if disp == "secondary":
        b.request("time", locator=loc, value=pos, display="secondary")
    else:
        b.request("time", locator=loc, value=pos)
    return pos


def _bar_of(pos: Any, beats_per_bar: int) -> Optional[float]:
    """Bar number of a musical position string like '402. 3. 1.  0' (None for other formats)."""
    m = re.match(r"\s*(\d+)\.\s*(\d+)\.", str(pos or ""))
    return int(m.group(1)) + (int(m.group(2)) - 1) / beats_per_bar if m else None


def _set_locators(b: CubaseBridge, bar0: float, bar1: float, beats_per_bar: int = 4) -> None:
    """Set left/right locators, in an order Cubase accepts (left may not pass right), and check them."""
    for _ in range(2):
        right_now = _bar_of(b.transport.get("right"), beats_per_bar)
        order = (("right", bar1), ("left", bar0)) if right_now is not None and bar0 >= right_now \
            else (("left", bar0), ("right", bar1))
        for loc, bar in order:
            _locate(b, loc, bar, beats_per_bar=beats_per_bar)
            time.sleep(0.2)
        def placed() -> bool:
            got = [(_bar_of(b.transport.get(k), beats_per_bar), v) for k, v in (("left", bar0), ("right", bar1))]
            return all(g is None or abs(g - v) < 1.0 / beats_per_bar for g, v in got)
        ok = b.wait_for(placed, 1.5)
        if ok:
            return
    raise CubaseError(f"could not set the locators to bars {bar0:g}-{bar1:g}")
