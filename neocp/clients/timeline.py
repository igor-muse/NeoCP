"""Project time model: seconds <-> bars for one tempo and meter, and its check against Cubase.

Cubase does not give scripts its tempo track or its signature track. NeoCP converts project seconds to bars
with the current tempo and a beats_per_bar the caller gives (a quarter-note beat), which is only right for a
constant tempo and meter. Where an edit or a recording depends on that conversion, check_timeline() compares
it with Cubase itself: the cursor is put on the bar (primary display, Bars+Beats, read back at tick
precision) and the secondary time display, when it shows seconds, must read the seconds the model expects.
A tempo change, a signature change, another meter or a display offset makes them differ."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Optional, Tuple

from ..bridge import CubaseBridge, CubaseError
from ..outcome import Check
from .transport import _bar_of, _locate_verified, _pos_value, _same_position

TOLERANCE_S = 0.01


@dataclass(frozen=True)
class Timeline:
    bpm: float
    beats_per_bar: int = 4

    def __post_init__(self) -> None:
        if not self.bpm or self.bpm <= 0:
            raise ValueError("tempo must be positive")
        if int(self.beats_per_bar) < 1:
            raise ValueError("beats_per_bar must be 1 or more")

    @property
    def seconds_per_bar(self) -> float:
        return 60.0 / self.bpm * self.beats_per_bar

    def bar_at(self, seconds: float) -> float:
        """Bar position (1 = project start) of a project time in seconds."""
        return 1.0 + float(seconds) / self.seconds_per_bar

    def seconds_at(self, bar: float) -> float:
        return (float(bar) - 1.0) * self.seconds_per_bar

    def bars_for(self, seconds: float) -> float:
        """Length in bars of a duration in seconds."""
        return float(seconds) / self.seconds_per_bar

    def seconds_for(self, bars: float) -> float:
        return float(bars) * self.seconds_per_bar


def timeline(b: CubaseBridge, beats_per_bar: int = 4) -> Timeline:
    """The model for the project's current tempo (120 when Cubase has not reported one)."""
    return Timeline(float(b.transport.get("tempo") or 120.0), int(beats_per_bar))


class TimelineMismatch(CubaseError):
    """Cubase places a bar at another time than the constant tempo/meter model: an edit would land elsewhere."""


SETTLE_S = 0.12  # a reading counts once it has stayed the same this long


def _move(b: CubaseBridge, bar: float, tl: Timeline, point: Dict[str, Any]) -> None:
    try:
        _locate_verified(b, "cursor", bar, beats_per_bar=tl.beats_per_bar)
    except CubaseError as e:
        # Cubase did not put the cursor where it was asked: a host failure, not missing time information, so
        # no tempo assumption may cover it
        raise CubaseError(f"the cursor could not be put on bar {bar:g} for the time check ({e}); nothing was "
                          "changed", {"timeline_point": point}) from e


def _fresh_seconds(b: CubaseBridge, before: Any, tl: Timeline,
                   timeout: float = 1.0) -> Optional[Tuple[float, str]]:
    """A new reading of the Seconds display after a cursor move: it must differ from the reading taken before
    the move (a different position has a different time, so an unchanged value is an old one), be in seconds
    and stay the same for SETTLE_S. Returns (seconds, the display text) or None. A new, stable value can still
    belong to another move (a late callback): _correlated() ties it to the position."""
    import time

    def secs(v: Any) -> Optional[float]:
        p = _pos_value(v, tl.beats_per_bar)
        return p[1] if p and p[0] == "s" else None
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0 or not b.wait_for(lambda: b.transport.get("cursor2") != before
                                       and secs(b.transport.get("cursor2")) is not None, left):
            return None
        v = b.transport.get("cursor2")
        time.sleep(SETTLE_S)
        if b.transport.get("cursor2") == v:
            g = secs(v)
            return None if g is None else (g, str(v))


def _correlated(b: CubaseBridge, bar: float, text: str, tl: Timeline, point: Dict[str, Any]) -> bool:
    """Whether a Seconds reading belongs to `bar`, established by Cubase itself: the cursor is moved one bar on
    (read back there), then set through the Seconds display to that reading; Cubase must bring the primary
    display back to `bar` (within the display's millisecond rounding). A reading that belonged to any other
    position puts the cursor elsewhere. The arrival at `bar` is new: the primary showed bar + 1 just before."""
    _move(b, bar + 1.0, tl, point)
    try:
        b.request("time", locator="cursor", value=text, display="secondary")
    except CubaseError:
        return False
    want = (bar - 1.0) * tl.beats_per_bar * 480.0
    tol = 1.0 + 2.0 * 0.001 * tl.bpm * 480.0 / 60.0  # one tick plus twice a millisecond of display rounding

    def there() -> bool:
        v = _pos_value(b.transport.get("cursor"), tl.beats_per_bar)
        return bool(v and v[0] == "ticks" and abs(v[1] - want) <= tol)
    return bool(b.wait_for(there, 1.5))


def check_timeline(b: CubaseBridge, tl: Timeline, bars: Iterable[float]) -> Dict[str, Any]:
    """Compare the model with Cubase at each bar (cursor moved there, then put back and read back). Returns
    {"check": confirmed|rejected|unavailable, "points": [...], "why": ..., "cursor": restored|problem}.
    rejected: Cubase places some bar elsewhere (it wins over points that could not be read, in any order).
    A cursor that Cubase does not put on a bar raises CubaseError (a host failure, never "unavailable").
    Each reading must be fresh (see _fresh_seconds) and tied to its bar by Cubase (see _correlated): an old
    value or one from another move never confirms, also when it happens to match the model. Points carry "trusted": False after a reading that never arrived (a late one
    could pass for theirs): they can reject, never confirm, and give no verified time.
    unavailable: the secondary time display does not show seconds, a point could not be read, or the cursor
    has no position to come back to (then the cursor is not moved at all). A cursor that could not be put back
    is reported under "cursor_problem"."""
    bars = sorted({round(float(x), 6) for x in bars})
    fmt2 = str(b.transport.get("cursor2_format") or "")
    now = _pos_value(b.transport.get("cursor2"), tl.beats_per_bar)
    if "second" not in fmt2.lower() and (now is None or now[0] != "s"):
        return {"check": Check.UNAVAILABLE.value,
                "why": f"the secondary time display shows '{fmt2 or 'nothing'}', not Seconds, so Cubase's time of a "
                       "bar cannot be read"}
    saved = b.transport.get("cursor")
    if _pos_value(saved, tl.beats_per_bar) is None:
        return {"check": Check.UNAVAILABLE.value,
                "why": f"the cursor position ({saved!r}) cannot be read, so it could not be put back after the "
                       "check; the cursor was not moved"}
    points = []
    rejected = unavailable = False
    failed: Optional[CubaseError] = None
    out: Dict[str, Any] = {}
    try:
        # after a reading that never arrived, a late one could pass for a later point: later readings then
        # still count against the model (a rejection is safe) but never confirm it ("trusted": False)
        lost = False
        for bar in bars:
            want = tl.seconds_at(bar)
            point: Dict[str, Any] = {"bar": round(bar, 4), "model_s": round(want, 3), "cubase_s": None}
            points.append(point)
            point["trusted"] = not lost
            if lost:
                unavailable = True
            cur = _bar_of(b.transport.get("cursor"), tl.beats_per_bar)
            if cur is not None and abs(cur - bar) < 1e-6:
                # already there: the display would not change, so a fresh reading could not be told from an
                # old one; go one bar further first
                was = b.transport.get("cursor2")
                _move(b, bar + 1.0, tl, point)
                if _fresh_seconds(b, was, tl) is None:
                    point["note"] = "the Seconds display did not follow a move of the cursor"
                    point["trusted"] = False
                    unavailable = lost = True
                    continue
            before = b.transport.get("cursor2")
            _move(b, bar, tl, point)
            got = _fresh_seconds(b, before, tl)
            if got is None:
                # no new reading (late, missing or the same as before the move): an old value is never used
                point["note"] = "the Seconds display did not show a new value for this position"
                point["trusted"] = False
                unavailable = lost = True
                continue
            g, text = got
            point["cubase_s"] = round(g, 3)
            point["fresh"] = True
            if abs(g - want) > TOLERANCE_S:
                rejected = True  # safe even if the reading were not this bar's: it only refuses
            if not _correlated(b, bar, text, tl, point):
                # the reading may belong to another move: it confirms nothing and gives no verified time, and
                # a late value may still be on its way
                point["note"] = "the Seconds reading could not be tied to this bar (Cubase did not return to it)"
                point["correlated"] = False
                point["trusted"] = False
                unavailable = lost = True
                continue
            point["correlated"] = True
    except CubaseError as e:
        failed = e
        raise
    finally:
        problem = None
        try:
            b.request("time", locator="cursor", value=saved)
            if not b.wait_for(lambda: _same_position(str(saved), b.transport.get("cursor"),
                                                     tl.beats_per_bar) is True, 1.5):
                problem = f"Cubase shows {b.transport.get('cursor')!r}, not {saved!r}"
        except CubaseError as e:
            problem = str(e)
        if problem:
            out["cursor_problem"] = (f"the cursor could not be put back to {saved!r} after the time check "
                                     f"({problem})")
            if failed is not None:
                failed.details.setdefault("cleanup_problems", []).append(out["cursor_problem"])
        else:
            out["cursor"] = "restored"
    result = Check.REJECTED if rejected else Check.UNAVAILABLE if unavailable else Check.CONFIRMED
    out.update({"check": result.value, "points": points})
    if result is Check.REJECTED:
        out["why"] = ("Cubase places these bars at other times than a constant tempo of "
                      f"{tl.bpm:g} BPM with {tl.beats_per_bar} beats per bar (tempo track, signature changes, another "
                      "meter or a display offset)")
    elif result is Check.UNAVAILABLE:
        out["why"] = "Cubase's time of some bars could not be read in seconds"
    return out


def _unchanged(res: Dict[str, Any]) -> str:
    return (f"nothing was edited, but {res['cursor_problem']}" if res.get("cursor_problem")
            else "nothing was changed")


def require_timeline(b: CubaseBridge, tl: Timeline, bars: Iterable[float], allow_unverified: bool) -> Dict[str, Any]:
    """check_timeline for an edit placed from seconds: a mismatch always refuses (TimelineMismatch); a check
    that cannot be made refuses unless allow_unverified (the caller then reports the time model as assumed)."""
    res = check_timeline(b, tl, bars)
    if res["check"] == Check.REJECTED.value:
        raise TimelineMismatch(f"{res['why']}; {_unchanged(res)}. Give the range in bars (unit='bars'), or fix "
                               "beats_per_bar", {"timeline_check": res})
    if res["check"] == Check.UNAVAILABLE.value and not allow_unverified:
        raise TimelineMismatch(
            f"NeoCP cannot verify where Cubase puts these seconds ({res['why']}); {_unchanged(res)}. Set the "
            "secondary time display to Seconds (Transport panel), give the range in bars (unit='bars'), or pass "
            "assume_constant_tempo=True for a project with one tempo and one meter", {"timeline_check": res})
    if res["check"] != Check.CONFIRMED.value:
        res["assumed"] = "constant tempo and meter (assume_constant_tempo=True)"
    return res
