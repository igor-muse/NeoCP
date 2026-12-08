"""Self-check of event volume edits: render the track with its insert plug-ins bypassed and compare every
changed piece and the untouched audio around it with a reference (the raw recording, or a render made before
the edits). Cubase does not let scripts read events, so the audio is the only way to see where a change
really landed."""
from __future__ import annotations

import math
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ..bridge import CubaseBridge, CubaseError

TOLERANCE_DB = 1.0
QUIET_DBFS = -100.0     # pieces quieter than this in the reference are not judged (digital silence); a gain
                        # change scales room noise exactly like speech, so pauses are judged too
EDGE_S = 0.025          # trimmed at each cut: crossfades (30 ms by default) blend the neighbours there
MAX_UNTOUCHED_S = 10.0  # longest stretch of untouched audio measured between two changed pieces
CHECK_AT_S = 10.0       # window measured at each check_at time


def fmt_time(s: float) -> str:
    sign = "-" if s < 0 else ""
    s = abs(s)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{sign}{int(h)}:{int(m):02d}:{sec:04.1f}" if h >= 1 else f"{sign}{int(m)}:{sec:04.1f}"


class Reader:
    """Mono samples of an audio file by project time: file time = project time - origin_s."""

    def __init__(self, path: str, origin_s: float) -> None:
        import soundfile as sf
        self.f = sf.SoundFile(os.path.expanduser(path))
        self.sr = self.f.samplerate
        self.origin_s = origin_s

    def read(self, a: float, b: float) -> np.ndarray:
        i0 = int(round((a - self.origin_s) * self.sr))
        i1 = int(round((b - self.origin_s) * self.sr))
        if i1 <= 0 or i0 >= self.f.frames:
            return np.zeros(0, dtype=np.float32)
        i0 = max(0, i0)
        self.f.seek(i0)
        x = self.f.read(max(0, min(i1, self.f.frames) - i0), dtype="float32", always_2d=True)
        return x.mean(axis=1) if x.size else np.zeros(0, dtype=np.float32)

    def energy(self, a: float, b: float) -> Tuple[float, int]:
        x = self.read(a, b)
        return float(np.dot(x.astype(np.float64), x.astype(np.float64))), int(x.size)

    def close(self) -> None:
        self.f.close()


def find_lag(ref: Reader, after: Reader, a: float, b: float, search_s: float = 0.5, hop_s: float = 0.001) -> float:
    """Shift (s) to add to reference times so they line up with the render (envelope cross-correlation)."""
    x = after.read(a, b)
    y = ref.read(a - search_s, b + search_s)
    hop = max(1, int(after.sr * hop_s))
    if x.size < hop * 100 or y.size < x.size:
        return 0.0

    def env(v: np.ndarray) -> np.ndarray:
        n = v.size // hop
        e = np.sqrt((v[:n * hop].reshape(n, hop) ** 2).mean(axis=1))
        e = e - e.mean()
        return e / (np.linalg.norm(e) or 1.0)

    ex, ey = env(x), env(y)
    best, best_k = -2.0, 0
    for k in range(0, ey.size - ex.size + 1):
        c = float(np.dot(ex, ey[k:k + ex.size]))
        if c > best:
            best, best_k = c, k
    return best_k * hop / after.sr - search_s


def gain_at(gmap: Sequence[Tuple[float, float, Optional[float]]], t: float) -> Optional[float]:
    """Total gain (dB) at project time t; None when a muted piece covers it."""
    g = 0.0
    for a, b, v in gmap:
        if a <= t < b:
            if v is None:
                return None
            g += v
    return g


def judge(ref: Reader, after: Reader, a: float, b: float, gmap: Sequence[Tuple[float, float, Optional[float]]],
          lag: float) -> Optional[Dict[str, Any]]:
    """Measure one stretch: the expected change is the gain map weighted by the reference's energy in each part
    (parts between the map's edges, EDGE_S trimmed around every edge). None when too short or too quiet."""
    cuts = {x for g in gmap for x in g[:2]}
    edges = sorted({a, b, *[x for x in cuts if a < x < b]})
    e_ref = e_exp = e_aft = 0.0
    n_tot = 0
    muted = False
    for p0, p1 in zip(edges, edges[1:]):
        # crossfades blend the neighbours around every cut: leave them out (at most a third of a short piece)
        trim = min(EDGE_S, (p1 - p0) / 3)
        near = lambda x: any(abs(x - c) < 1e-6 for c in cuts)  # noqa: E731
        q0 = p0 + (trim if p0 > a or near(p0) else 0.0)
        q1 = p1 - (trim if p1 < b or near(p1) else 0.0)
        if q1 - q0 < 0.005:
            continue
        g = gain_at(gmap, (p0 + p1) / 2)
        er, n = ref.energy(q0 - lag, q1 - lag)
        ea, _ = after.energy(q0, q1)
        e_ref += er
        e_aft += ea
        n_tot += n
        if g is None:
            muted = True
        else:
            e_exp += er * 10 ** (g / 10.0)
    if n_tot < ref.sr * 0.005 or e_ref <= 0:
        return None
    ref_db = 10 * math.log10(e_ref / n_tot)
    if ref_db < QUIET_DBFS:
        return None
    raw = 10 * math.log10(max(e_aft, 1e-20) / e_ref)
    exp = 10 * math.log10(e_exp / e_ref) if e_exp > 0 else None
    return {"ref_dbfs": round(ref_db, 1), "raw_db": raw, "expected_db": exp, "muted": muted}


def stretches(changed: List[Tuple[float, float]], lo: float, hi: float) -> List[Tuple[float, float, str]]:
    """Changed pieces plus the untouched stretches between them (middle MAX_UNTOUCHED_S at most)."""
    out: List[Tuple[float, float, str]] = []
    prev = lo
    for a, b in sorted(changed) + [(hi, hi)]:
        if a - prev > 0.2:
            mid = (a + prev) / 2
            half = min(MAX_UNTOUCHED_S, a - prev) / 2
            out.append((max(prev, mid - half), min(a, mid + half), "untouched"))
        if b > a:
            out.append((a, b, "changed"))
        prev = max(prev, b)
    return out


def compare(ref: Reader, after: Reader, changed: List[Tuple[float, float, Optional[float]]],
            prior: List[Tuple[float, float, Optional[float]]], lo: float, hi: float,
            check_at: Sequence[float] = (), time_base_s: float = 0.0, align: bool = True,
            tolerance_db: float = TOLERANCE_DB, bars_of=None) -> Dict[str, Any]:
    """changed: this run's pieces (project seconds, gain dB or None = muted); prior: earlier changes the
    reference does not have (raw recording as reference). The constant difference between the reference and
    the render (input gain, fader) is the median of the first three untouched stretches."""
    gmap = list(changed) + list(prior)
    lag = 0.0
    if align:
        a0 = lo + 1.0
        lag = find_lag(ref, after, a0, min(hi, a0 + 20.0))
    rows = []
    for a, b, kind in stretches([(x[0], x[1]) for x in changed], lo, hi):
        r = judge(ref, after, a, b, gmap, lag)
        if r:
            rows.append({"a": a, "b": b, "kind": kind, **r})
    for t in check_at:
        r = judge(ref, after, t, min(hi, t + CHECK_AT_S), gmap, lag)
        rows.append({"a": t, "b": min(hi, t + CHECK_AT_S), "kind": "check_at", **(r or {"note": "too quiet"})})
    # The constant difference (input gain, fader) is taken from the earliest untouched stretches: a change that
    # lands on the long event after a piece shifts everything after it, so a median over the whole range could
    # take the shifted level for the normal one.
    base = [r["raw_db"] - r["expected_db"] for r in sorted(rows, key=lambda r: r["a"])
            if r.get("kind") == "untouched" and r.get("expected_db") is not None][:3]
    if not base:
        base = [r["raw_db"] - r["expected_db"] for r in sorted(rows, key=lambda r: r["a"])
                if "raw_db" in r and r.get("expected_db") is not None][:3]
    offset = float(np.median(base)) if base else 0.0
    checks, bad = [], []
    for r in rows:
        if "raw_db" not in r:
            checks.append({"at": fmt_time(r["a"] - time_base_s), "kind": r["kind"], "note": r.get("note")})
            continue
        got = r["raw_db"] - offset
        d: Dict[str, Any] = {"at": fmt_time(r["a"] - time_base_s), "to": fmt_time(r["b"] - time_base_s),
                             "kind": r["kind"]}
        if bars_of:
            d["bars"] = [round(bars_of(r["a"]), 3), round(bars_of(r["b"]), 3)]
        if r["expected_db"] is None:
            d.update(expected_db="muted", measured_db=round(got, 1), ok=got <= -30.0)
        else:
            d.update(expected_db=round(r["expected_db"], 1), measured_db=round(got, 1),
                     diff_db=round(got - r["expected_db"], 1), ok=abs(got - r["expected_db"]) <= tolerance_db)
        checks.append(d)
        if not d["ok"]:
            bad.append(d)
    judged = [c for c in checks if "ok" in c]
    good = [c for c in judged if c["ok"] and c["kind"] != "check_at"]
    step = max(1, len(good) // 12)
    return {"ok": not bad, "tolerance_db": tolerance_db, "offset_db": round(offset, 1),
            "lag_ms": round(lag * 1000, 1), "checked": len(judged), "mismatch_count": len(bad),
            "mismatches": bad[:40], "check_at": [c for c in checks if c["kind"] == "check_at"],
            "sample_ok": good[::step][:12]}


# ----------------------------------------------------------------------------- renders in Cubase

def render_dry(b: CubaseBridge, name: str, bar0: float, bar1: float, tag: str,
               timeout: Optional[float] = None, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Render bar0..bar1 of `name` with every insert plug-in bypassed (bypass states restored), move the copy
    to a unique file and delete the '(R)' track the render added. Returns file, seconds and clean-up info.
    Each restore step runs on its own (one failing does not skip the others) and every failure is reported;
    a failure of the render keeps its own error, with the restore problems attached."""
    from ..clients.timeline import timeline
    from ..files import unique_path
    from ..outcome import Cleanup, OperationError
    from .common import _select
    from .render import render_range
    from .voice import _insert_slots_with_plugins, _remove_render
    from ..clients.mixer import _flag
    t0 = time.monotonic()
    _select(b, name)
    targets = _insert_slots_with_plugins(b)
    before = {i: _flag(b, f"sel.ins{i}.bypass") for i in targets}
    unknown = [i + 1 for i, was in before.items() if was is None]
    if unknown:
        raise CubaseError(f"the bypass state of insert(s) {unknown} of '{name}' is unknown (Cubase has not reported "
                          "it), so it could not be restored after the check render; nothing was changed")
    info: Dict[str, Any] = {"bypassed_inserts": len(targets)}
    secs = timeline(b, beats_per_bar).seconds_for(bar1 - bar0)
    r: Dict[str, Any] = {}
    failure: Optional[BaseException] = None
    try:
        for i in targets:
            b.set_and_wait(f"sel.ins{i}.bypass", 1.0, strict=True)
        r = render_range.__wrapped__(bar0, bar1, unit="bars", track=name, analyze=False,
                                     timeout=timeout or max(120.0, secs / 4), beats_per_bar=beats_per_bar)
    except BaseException as e:  # noqa: BLE001 - raised again after the restore
        failure = e
    cleanup = Cleanup()
    # the bypass of each slot is restored only on the source track: when it cannot be selected again, the
    # slots are left alone (writing them would hit whatever track is selected) and that is reported
    if cleanup.run("select the source track again", lambda: _select(b, name)):
        for i, was in before.items():
            cleanup.run(f"restore the bypass of insert {i + 1}",
                        lambda i=i, was=was: b.set_and_wait(f"sel.ins{i}.bypass", 1.0 if was else 0.0,
                                                             strict=True))
    else:
        cleanup.problems.append(f"the inserts of '{name}' are still bypassed: switch them back on by hand")
    if failure is not None:
        cleanup.attach(failure)
        raise failure
    if cleanup.problems:
        # the track may still sound different (inserts bypassed): nothing further is built on it
        raise OperationError(f"the bypass states of '{name}' could not be confirmed as restored after the check "
                             "render; NeoCP stopped", cleanup.report({"render": r}))
    if not r.get("file"):
        raise CubaseError(f"the check render failed: {r}")
    src = Path(r["file"])
    dest = unique_path(src.parent, f"{src.stem}_{tag}", src.suffix)
    os.replace(src, dest)
    info["file"] = str(dest)
    _remove_render(r, info)
    # let Cubase finish the render and the track removal before the next edit (key commands sent while it is
    # still busy are the suspected cause of a change that landed on the next event, seen once live)
    time.sleep(1.0)
    try:
        b.request("ping", timeout=5.0)
    except CubaseError:
        pass
    info["seconds"] = round(time.monotonic() - t0, 1)
    return info


def drop_file(path: Optional[str]) -> None:
    try:
        if path:
            os.remove(path)
    except OSError:
        pass
