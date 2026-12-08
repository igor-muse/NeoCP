"""Project time model: seconds <-> bars for one tempo and meter, and its check against Cubase.

Cubase does not give scripts its tempo track or its signature track. NeoCP converts project seconds to bars
with the current tempo and a beats_per_bar the caller gives (a quarter-note beat), which is only right for a
constant tempo and meter. Where an edit or a recording depends on that conversion, check_timeline() compares
it with Cubase itself: the cursor is put on the bar (primary display, Bars+Beats, read back at tick
precision) and the secondary time display, when it shows seconds, must read the seconds the model expects.
A tempo change, a signature change, another meter or a display offset makes them differ."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Optional

from ..bridge import CubaseBridge, CubaseError
from ..outcome import Check
from .transport import _locate_verified, _pos_value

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


def check_timeline(b: CubaseBridge, tl: Timeline, bars: Iterable[float]) -> Dict[str, Any]:
    """Compare the model with Cubase at each bar (cursor moved there, then put back). Returns
    {"check": confirmed|rejected|unavailable, "points": [...], "why": ...}. unavailable: the secondary time
    display does not show seconds (or the cursor cannot be read), so nothing can be compared."""
    fmt2 = str(b.transport.get("cursor2_format") or "")
    now = _pos_value(b.transport.get("cursor2"), tl.beats_per_bar)
    if "second" not in fmt2.lower() and (now is None or now[0] != "s"):
        return {"check": Check.UNAVAILABLE.value,
                "why": f"the secondary time display shows '{fmt2 or 'nothing'}', not Seconds, so Cubase's time of a "
                       "bar cannot be read"}
    saved = b.transport.get("cursor")
    points = []
    result = Check.CONFIRMED
    try:
        for bar in bars:
            _locate_verified(b, "cursor", float(bar), beats_per_bar=tl.beats_per_bar)
            want = tl.seconds_at(float(bar))

            def got() -> Optional[float]:
                v = _pos_value(b.transport.get("cursor2"), tl.beats_per_bar)
                return v[1] if v and v[0] == "s" else None
            b.wait_for(lambda: got() is not None and abs(got() - want) <= TOLERANCE_S, 1.0)
            g = got()
            points.append({"bar": round(float(bar), 4), "model_s": round(want, 3),
                           "cubase_s": None if g is None else round(g, 3)})
            if g is None:
                result = Check.UNAVAILABLE
            elif abs(g - want) > TOLERANCE_S and result is Check.CONFIRMED:
                result = Check.REJECTED
    finally:
        if saved:
            try:
                b.request("time", locator="cursor", value=saved)
            except CubaseError:
                pass
    out: Dict[str, Any] = {"check": result.value, "points": points}
    if result is Check.REJECTED:
        out["why"] = ("Cubase places these bars at other times than a constant tempo of "
                      f"{tl.bpm:g} BPM with {tl.beats_per_bar} beats per bar (tempo track, signature changes, another "
                      "meter or a display offset)")
    elif result is Check.UNAVAILABLE:
        out["why"] = "the secondary time display could not be read in seconds"
    return out


def require_timeline(b: CubaseBridge, tl: Timeline, bars: Iterable[float], allow_unverified: bool) -> Dict[str, Any]:
    """check_timeline for an edit placed from seconds: a mismatch always refuses (TimelineMismatch); a check
    that cannot be made refuses unless allow_unverified (the caller then reports the time model as assumed)."""
    res = check_timeline(b, tl, bars)
    if res["check"] == Check.REJECTED.value:
        raise TimelineMismatch(f"{res['why']}; nothing was changed. Give the range in bars (unit='bars'), or fix "
                               "beats_per_bar", {"timeline_check": res})
    if res["check"] == Check.UNAVAILABLE.value and not allow_unverified:
        raise TimelineMismatch(
            f"NeoCP cannot verify where Cubase puts these seconds ({res['why']}); nothing was changed. Set the "
            "secondary time display to Seconds (Transport panel), give the range in bars (unit='bars'), or pass "
            "assume_constant_tempo=True for a project with one tempo and one meter", {"timeline_check": res})
    if res["check"] != Check.CONFIRMED.value:
        res["assumed"] = "constant tempo and meter (assume_constant_tempo=True)"
    return res
