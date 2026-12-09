"""Project time model: seconds <-> bars for one tempo and meter, and its check against Cubase.

Cubase does not give scripts its tempo track or its signature track. NeoCP converts project seconds to bars
with the current tempo and a beats_per_bar the caller gives (a quarter-note beat), which is only right for a
constant tempo and meter. Where an edit or a recording depends on that conversion, check_timeline() compares
it with Cubase itself: the model's seconds of a bar are typed into the secondary time display (set to
Seconds) and Cubase must put the cursor on that bar (primary display, Bars+Beats, read at tick precision).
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


SETTLE_S = 0.12  # a primary reading counts once it has stayed the same this long
MAX_STEPS = 5  # inputs per bar when looking for the seconds that land exactly on it


def _move(b: CubaseBridge, bar: float, tl: Timeline, point: Dict[str, Any]) -> None:
    try:
        _locate_verified(b, "cursor", bar, beats_per_bar=tl.beats_per_bar)
    except CubaseError as e:
        # Cubase did not put the cursor where it was asked: a host failure, not missing time information, so
        # no tempo assumption may cover it
        raise CubaseError(f"the cursor could not be put on bar {bar:g} for the time check ({e}); nothing was "
                          "changed", {"timeline_point": point}) from e


def _secs_text(seconds: float) -> str:
    """Seconds as the Seconds display takes them (H:MM:SS.mmm)."""
    ms = int(round(max(0.0, float(seconds)) * 1000.0))
    h, r = divmod(ms, 3600000)
    m, r = divmod(r, 60000)
    s, ms = divmod(r, 1000)
    return f"{h}:{m:02d}:{s:02d}.{ms:03d}"


def _tick_tolerance(tl: Timeline) -> float:
    """Where a typed time lands, in ticks: one tick plus twice a millisecond (the input is rounded to ms)."""
    return 1.0 + 2.0 * 0.001 * tl.bpm * 480.0 / 60.0


def _landing(b: CubaseBridge, seconds: float, tl: Timeline, away: float, point: Dict[str, Any],
             timeout: float = 1.5) -> Optional[float]:
    """The bar where Cubase puts a time typed into the Seconds display. The cursor is first put on `away`
    (read back there), so the primary display must change to show the new position: a reading taken before
    the input can never pass for its result. Returns the bar once the primary display has changed and stayed
    the same for SETTLE_S, or None when it did not move."""
    import time
    _move(b, away, tl, point)
    start = b.transport.get("cursor")
    try:
        b.request("time", locator="cursor", value=_secs_text(seconds), display="secondary")
    except CubaseError:
        return None
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0 or not b.wait_for(lambda: b.transport.get("cursor") != start
                                       and _bar_of(b.transport.get("cursor"), tl.beats_per_bar) is not None, left):
            return None
        v = b.transport.get("cursor")
        time.sleep(SETTLE_S)
        if b.transport.get("cursor") == v:
            return _bar_of(v, tl.beats_per_bar)


# A typed time that Cubase did not follow in time may still move the cursor later, also during a later
# check (another tool call). It is kept here, for the process, until a check has reconciled it.
_PENDING: Dict[str, Any] = {"since": None, "inputs": 0}
RECONCILE_QUIET_S = 2.0  # the cursor must stay put this long before an unresolved input counts as resolved
RECONCILE_ROUNDS = 3


def _put_back(b: CubaseBridge, saved: Any, tl: Timeline) -> Optional[str]:
    """Put the cursor on `saved` and read it back there; the problem, or None."""
    try:
        b.request("time", locator="cursor", value=saved)
        if not b.wait_for(lambda: _same_position(str(saved), b.transport.get("cursor"),
                                                 tl.beats_per_bar) is True, 1.5):
            return f"Cubase shows {b.transport.get('cursor')!r}, not {saved!r}"
    except CubaseError as e:
        return str(e)
    return None


def _reconcile(b: CubaseBridge, saved: Any, tl: Timeline) -> Optional[str]:
    """Before anything is verified: resolve typed times of earlier checks that Cubase never followed. The
    cursor is put on `saved` (read back) and must then stay there for RECONCILE_QUIET_S; a late movement that
    arrives meanwhile is that earlier input landing, and the wait starts again. Cubase handles requests in
    order, so a cursor that stays put after a read-back request has no earlier input left to apply. Returns
    None when resolved (or nothing was pending), else why not (the pending state is kept)."""
    if _PENDING["since"] is None:
        return None
    for _ in range(RECONCILE_ROUNDS):
        problem = _put_back(b, saved, tl)
        if problem:
            return f"the cursor could not be put back while waiting for earlier time inputs ({problem})"
        start = b.transport.get("cursor")
        if not b.wait_for(lambda: b.transport.get("cursor") != start, RECONCILE_QUIET_S):
            _PENDING.update(since=None, inputs=0)
            return None
    return "the cursor kept moving after earlier time inputs that Cubase had not followed in time"


def _land(b: CubaseBridge, seconds: float, tl: Timeline, bar: float, point: Dict[str, Any],
          state: Dict[str, bool]) -> Optional[float]:
    """_landing from one bar after `bar`, and from two bars after it when the cursor did not move (the time
    may belong to that very bar, so the display had nothing to change). None: Cubase did not follow the input
    from either. Any input that was not followed in time sets state["lost"]: its result may still arrive and
    pass for a later input's, so from then on landings can reject the model but never verify a time."""
    for away in (bar + 1.0, bar + 2.0):
        got = _landing(b, seconds, tl, away, point)
        if got is not None:
            return got
        state["lost"] = True
        # it may still land after this check has ended: the next check reconciles it first
        import time
        _PENDING["since"] = time.monotonic()
        _PENDING["inputs"] += 1
    return None


def check_timeline(b: CubaseBridge, tl: Timeline, bars: Iterable[float]) -> Dict[str, Any]:
    """Compare the model with Cubase at each bar. Cubase 16 does not report the Seconds display's own text to
    scripts (its callback repeats the primary display), so Cubase is asked the other way round: the model's
    seconds of the bar are typed into the secondary time display (which must be set to Seconds) and the bar
    Cubase moves the cursor to is read on the primary display (Bars+Beats, tick precision). A landing more than
    TOLERANCE_S away from the bar rejects the model. The input is then corrected until it lands on the bar
    (within the input's millisecond rounding): those seconds are Cubase's time of the bar ("cubase_s",
    "verified": True). The cursor is put back and read back afterwards.
    Returns {"check": confirmed|rejected|unavailable, "points": [...], "why": ..., "cursor": restored|problem}.
    rejected wins over points that could not be checked. A cursor that Cubase does not put on a bar raises
    CubaseError (a host failure, never "unavailable"). An input that Cubase did not follow in time is kept
    for the process (_PENDING): the next check first reconciles it (_reconcile) and checks nothing until it
    has. unavailable: the secondary display is not set to
    Seconds, Cubase did not follow a typed time (after that, later landings are not trusted: see _land), no
    input landed exactly on a bar, or the cursor has no position to come back to (then the cursor is not moved
    at all). A cursor that could not be put back is reported under "cursor_problem"."""
    bars = sorted({round(float(x), 6) for x in bars})
    fmt2 = str(b.transport.get("cursor2_format") or "")
    if "second" not in fmt2.lower():
        return {"check": Check.UNAVAILABLE.value,
                "why": f"the secondary time display shows '{fmt2 or 'nothing'}', not Seconds, so Cubase cannot be "
                       "asked where a time in seconds is"}
    saved = b.transport.get("cursor")
    if _pos_value(saved, tl.beats_per_bar) is None:
        return {"check": Check.UNAVAILABLE.value,
                "why": f"the cursor position ({saved!r}) cannot be read, so it could not be put back after the "
                       "check; the cursor was not moved"}
    pending = _reconcile(b, saved, tl)
    if pending:
        out0: Dict[str, Any] = {"check": Check.UNAVAILABLE.value, "points": [],
                                "why": f"{pending}; no bar was checked"}
        problem = _put_back(b, saved, tl)
        if problem:
            out0["cursor_problem"] = f"the cursor could not be put back to {saved!r} ({problem})"
        else:
            out0["cursor"] = "restored"
        return out0
    points = []
    rejected = unavailable = False
    failed: Optional[CubaseError] = None
    out: Dict[str, Any] = {}
    tol_bars = _tick_tolerance(tl) / (480.0 * tl.beats_per_bar)
    state = {"lost": False}
    try:
        for bar in bars:
            want = tl.seconds_at(bar)
            point: Dict[str, Any] = {"bar": round(bar, 4), "model_s": round(want, 3), "cubase_s": None,
                                     "verified": False}
            points.append(point)
            s = want
            prev: Optional[Tuple[float, float]] = None
            for step in range(MAX_STEPS):
                got = _land(b, s, tl, bar, point, state)
                if got is None:
                    point["note"] = "Cubase did not move the cursor to a time typed into the Seconds display"
                    break
                if step == 0:
                    point["cubase_bar_at_model_s"] = round(got, 4)
                    if abs(got - bar) * tl.seconds_per_bar > TOLERANCE_S:
                        rejected = True  # Cubase puts the model's time of the bar somewhere else
                if abs(got - bar) <= tol_bars:
                    if state["lost"]:
                        # an earlier input's late result could be this landing: it may reject, never verify
                        point["trusted"] = False
                        point["note"] = "an earlier typed time was not followed in time, so this landing is not trusted"
                    else:
                        point["cubase_s"] = round(s, 3)
                        point["verified"] = True
                    break
                # secant step on Cubase's own landings (the model's slope for the first correction)
                slope = tl.seconds_per_bar
                if prev is not None and abs(got - prev[1]) > 1e-9:
                    slope = (s - prev[0]) / (got - prev[1])
                    if slope <= 0:
                        slope = tl.seconds_per_bar
                prev = (s, got)
                s += (bar - got) * slope
                if s < 0:
                    break
            if point["verified"]:
                if abs(point["cubase_s"] - want) > TOLERANCE_S:
                    rejected = True
            else:
                point.setdefault("note", "no typed time landed exactly on this bar")
                unavailable = True
    except CubaseError as e:
        failed = e
        raise
    finally:
        problem = _put_back(b, saved, tl)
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
        out["why"] = "Cubase's time of some bars could not be established through the Seconds display"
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
