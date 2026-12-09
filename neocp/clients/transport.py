"""Transport client: positions, locators and their display formats."""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Tuple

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
        # same tick precision as the primary path (480 per quarter note), not rounded to sixteenths
        ticks = max(0, int(round(((bar - 1) * beats_per_bar + (beat - 1)) * 480)))
        bars_, rem = divmod(ticks, beats_per_bar * 480)
        beats_, rem = divmod(rem, 480)
        six, tk = divmod(rem, 120)
        return ["t", locator, f"{bars_ + 1}.{beats_ + 1}.{six + 1}.{tk}", "secondary"]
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


def _locate_target(b: CubaseBridge, locator: str, bar: Optional[float], beat: float = 1,
                   beats_per_bar: int = 4) -> Tuple[str, str, str, str]:
    """(locator, position written, display written, transport key read back) of a verified locate."""
    _, loc, pos, disp = _locate_step(b, locator, bar, beat, None, beats_per_bar)
    # the cursor has two displays: read the one written; left/right have one, compared in its own format
    key = "cursor2" if (disp == "secondary" and locator == "cursor") else locator
    return loc, pos, disp, key


def _already_at(b: CubaseBridge, locator: str, bar: Optional[float], beat: float = 1,
                beats_per_bar: int = 4) -> bool:
    """Whether _locate_verified() would accept the current read-back without any movement: the same
    formatted destination and the same comparison (tick rounding and its one-tick tolerance included)."""
    _, pos, _, key = _locate_target(b, locator, bar, beat, beats_per_bar)
    return _same_position(pos, b.transport.get(key), beats_per_bar) is True


def _locate_verified(b: CubaseBridge, locator: str, bar: Optional[float], beat: float = 1,
                     beats_per_bar: int = 4, timeout: float = 2.0) -> str:
    """Set a locator and require Cubase to show exactly that position on the display the position was written
    to (the secondary display when only it is musical). A read-back in another or unknown format, an empty
    one, or a different position raises CubaseError: the position is then not established."""
    loc, pos, disp, key = _locate_target(b, locator, bar, beat, beats_per_bar)
    if disp == "secondary":
        b.request("time", locator=loc, value=pos, display="secondary")
    else:
        b.request("time", locator=loc, value=pos)
    if not b.wait_for(lambda: _same_position(pos, b.transport.get(key), beats_per_bar) is True, timeout):
        got = b.transport.get(key)
        why = "in a format NeoCP cannot compare" if _same_position(pos, got, beats_per_bar) is None else "elsewhere"
        raise CubaseError(f"the {locator} did not verifiably move to {pos}: Cubase shows {got!r} ({why}); "
                          "nothing was recorded")
    return pos


def _bar_of(pos: Any, beats_per_bar: int) -> Optional[float]:
    """Bar position of a musical position string like '402. 3. 2. 60' at full precision (sixteenths and
    ticks included; None for other formats)."""
    v = _pos_value(pos, beats_per_bar)
    if v is None or v[0] != "ticks":
        m = re.match(r"\s*(\d+)\.\s*(\d+)\.?\s*$", str(pos or ""))
        return int(m.group(1)) + (int(m.group(2)) - 1) / beats_per_bar if m else None
    return 1.0 + v[1] / (beats_per_bar * 480.0)


def _pos_value(pos: Any, beats_per_bar: int) -> Optional[Tuple[str, float]]:
    """A position string at full precision: ("ticks", n) for bars.beats.16ths.ticks (480 per quarter), or
    ("s", seconds) for h:mm:ss.fff. None for anything else (timecode, samples, empty)."""
    t = str(pos or "").strip()
    m = re.fullmatch(r"(\d+)\.\s*(\d+)\.\s*(\d+)\.\s*(\d+)", t)
    if m:
        bar, beat, six, tick = (int(x) for x in m.groups())
        return "ticks", float(((bar - 1) * beats_per_bar + (beat - 1)) * 480 + (six - 1) * 120 + tick)
    m = re.fullmatch(r"(?:(\d+):)?(\d+):(\d+(?:[.,]\d+)?)", t)
    if m:
        h, mi, sec = int(m.group(1) or 0), int(m.group(2)), float(m.group(3).replace(",", "."))
        return "s", h * 3600 + mi * 60 + sec
    return None


def _same_position(sent: str, got: Any, beats_per_bar: int) -> Optional[bool]:
    """True/False when the read-back locator can be compared with what was sent (1 tick or 2 ms tolerance),
    None when the two are in different or unknown formats."""
    a, g = _pos_value(sent, beats_per_bar), _pos_value(got, beats_per_bar)
    if a is None or g is None or a[0] != g[0]:
        return None
    return abs(a[1] - g[1]) <= (1.0 if a[0] == "ticks" else 0.002)


def _set_locators(b: CubaseBridge, bar0: float, bar1: float, beats_per_bar: int = 4,
                  strict: bool = True) -> Dict[str, Any]:
    """Set left/right locators, in an order Cubase accepts (left may not pass right), and check both read-backs
    against the positions sent, at full precision. A wrong or missing read-back raises CubaseError. A read-back
    in a format NeoCP cannot compare (e.g. timecode) raises with strict=True and is reported as
    verified=False otherwise."""
    sent: Dict[str, str] = {}
    for _ in range(2):
        right_now = _pos_value(b.transport.get("right"), beats_per_bar)
        want0 = _pos_value(_position_string(b, bar0, beats_per_bar=beats_per_bar), beats_per_bar)
        left_first = not (right_now is not None and want0 is not None and right_now[0] == want0[0]
                          and want0[1] >= right_now[1])
        order = (("left", bar0), ("right", bar1)) if left_first else (("right", bar1), ("left", bar0))
        for loc, bar in order:
            sent[loc] = _locate(b, loc, bar, beats_per_bar=beats_per_bar)
            time.sleep(0.2)

        def checks() -> List[Optional[bool]]:
            return [_same_position(sent[k], b.transport.get(k), beats_per_bar) for k in ("left", "right")]
        if b.wait_for(lambda: all(c is True for c in checks()), 1.5):
            return {"verified": True, "left": b.transport.get("left"), "right": b.transport.get("right")}
        c = checks()
        if any(x is None for x in c) and not any(x is False for x in c):
            got = {k: b.transport.get(k) for k in ("left", "right")}
            if not all(got.values()):
                continue  # nothing read back at all: retry once, then fail
            if strict:
                raise CubaseError(f"could not verify the locators: Cubase reports {got} in a format NeoCP cannot "
                                  "compare with bars. Switch the primary time display to Bars+Beats")
            return {"verified": False, **got}
    raise CubaseError(f"could not set the locators to bars {bar0:g}-{bar1:g} (Cubase reports left "
                      f"{b.transport.get('left')!r}, right {b.transport.get('right')!r})")
