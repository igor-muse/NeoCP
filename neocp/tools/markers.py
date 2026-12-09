"""Markers from a voice report: put the worst problems of a recording on the project's Marker track."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import validate as V
from ..app import _ok, bridge, tool
from ..bridge import CubaseBridge, CubaseError
from ..clients.transport import _locate_verified
from .common import _export_dir

# event kinds of voice_report's all_events and how bad an event is (bigger = worse)
SEVERITY = {
    "clipping": lambda e: 100.0 + float(e.get("clipped_samples", 0)),
    "clicks": lambda e: float(e.get("excess_db", 0)),
    "plosives": lambda e: float(e.get("excess_db", 0)) + 10.0,
    "sibilance": lambda e: float(e.get("excess_db", 0)) + 10.0,
    "spikes": lambda e: float(e.get("over_phrase_db", 0)),
    "jumps": lambda e: abs(float(e.get("change_db", 0))),
    "breaths": lambda e: 25.0 - float(e.get("below_speech_db", 25)),
    "bumps": lambda e: 25.0 - float(e.get("below_speech_db", 25)),
    "noises": lambda e: 25.0 - float(e.get("below_speech_db", 25)),
}
DEFAULT_KINDS = ["clipping", "clicks", "plosives", "sibilance", "spikes", "jumps", "breaths", "bumps"]
_ADD_TRACK_DIALOG = "Add Track"


def _latest_report() -> Path:
    # mark_report_events saves "<report>_markers.json" next to the report: not a report itself
    files = sorted((p for p in _export_dir().glob("voice_report_*.json") if not p.stem.endswith("_markers")),
                   key=lambda p: p.stat().st_mtime)
    if not files:
        raise ValueError("no saved voice report: run voice_report first (or pass report=<its saved_to path>)")
    return files[-1]


def _describe(kind: str, e: Dict[str, Any]) -> str:
    if kind == "clipping":
        return f"clipping, {e.get('clipped_samples')} samples"
    if kind in ("clicks", "plosives", "sibilance"):
        return f"{kind[:-1] if kind != 'sibilance' else 'sibilant'} {float(e.get('excess_db', 0)):+.1f} dB"
    if kind == "spikes":
        return f"spike {float(e.get('over_phrase_db', 0)):+.1f} dB over the phrase"
    if kind == "jumps":
        return f"level jump {e.get('change_db'):+} dB"
    return f"{kind[:-1]} {e.get('below_speech_db')} dB below the voice"


def plan_markers(events: Dict[str, List[Dict[str, Any]]], kinds: List[str], max_markers: int,
                 min_gap_s: float) -> List[Dict[str, Any]]:
    """Pick the worst events, alternating between kinds so every kind gets places, at least min_gap_s apart.
    Returned in time order."""
    queues = {k: sorted(events.get(k) or [], key=lambda e: -SEVERITY[k](e)) for k in kinds}
    chosen: List[Dict[str, Any]] = []
    while len(chosen) < max_markers and any(queues.values()):
        for k in kinds:
            q = queues[k]
            while q:
                e = q.pop(0)
                t = float(e["t_s"])
                if all(abs(t - c["t_s"]) >= min_gap_s for c in chosen):
                    chosen.append({"t_s": t, "tc": e.get("tc"), "project_tc": e.get("project_tc"),
                                   "bar": e.get("bar"), "kind": k, "what": _describe(k, e)})
                    break
            if len(chosen) >= max_markers:
                break
    return sorted(chosen, key=lambda c: c["t_s"])


def _add_track_dialog_open() -> bool:
    from .. import winui
    return winui.find_host_window(_ADD_TRACK_DIALOG) is not None


@tool
def mark_report_events(report: Optional[str] = None, kinds: Optional[List[str]] = None, max_markers: int = 30,
                       min_gap_s: float = 1.0, dry_run: bool = True, start_at: int = 1,
                       beats_per_bar: int = 4, ignore_stale: bool = False,
                       assume_constant_tempo: bool = False) -> Dict[str, Any]:
    """Put the worst problems of a voice report on the project's Marker track, so you can jump between them
    (Transport > Locate Next/Previous Marker, or the Markers window).
    report: a voice_report JSON (its saved_to path); default = the newest one. The report must have been made
    with project time codes (file_offset_s set and Cubase connected, so every event has a bar).
    kinds: any of clipping, clicks, plosives, sibilance, spikes, jumps, breaths, bumps, noises (default all but
    noises). The worst events are taken in turn from each kind, at most max_markers, at least min_gap_s apart.
    Markers get no names (Cubase names them only through a dialog): the answer lists what each one marks, in
    time order, and saves that list next to the report.
    Needs a Marker track in the project. Without one, Cubase opens its Add Track dialog on the first marker:
    click Add Track there (Cubase then places that first marker itself) and call again with start_at=2.
    Refused when the report is older than an edit that moved time on a track (see edit_journal), or was made in
    another project (its provenance; the newest report without provenance must be named explicitly), unless
    ignore_stale. dry_run=True (default) only returns the plan. Each marker is one Edit > Undo step.
    The report's bars come from project seconds at a constant tempo; before inserting, Cubase must place every
    marker bar at its event's project second (secondary time display in Seconds), else nothing is inserted
    (a tempo change: refused; no Seconds display: refused unless assume_constant_tempo=True)."""
    from . import journal as J
    # every argument that needs no Cubase is checked before the report is read or Cubase is contacted
    start_at = V.count("start_at", start_at, 100000)
    max_markers = V.count("max_markers", max_markers, 1000)
    min_gap_s = V.non_negative("min_gap_s", min_gap_s)
    V.beats_per_bar(beats_per_bar)
    path = Path(report) if report else _latest_report()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not ignore_stale:
        why = J.report_problems(path, data, None, explicit=report is not None)
        if why:
            raise ValueError("; ".join(why) + " (ignore_stale=True uses it anyway)")
        prov = data.get("provenance") or {}
        sh = J.stale_report(path, prov.get("track"), data)
        if sh:
            raise ValueError(J.stale_error(f"the report {path.name}", sh))
    events = data.get("all_events") or {}
    if not events:
        raise ValueError(f"{path} has no event list (all_events): use a JSON saved by voice_report")
    kinds = kinds or DEFAULT_KINDS
    bad = [k for k in kinds if k not in SEVERITY]
    if bad:
        raise ValueError(f"unknown kinds {bad}; use {sorted(SEVERITY)}")
    plan = plan_markers(events, kinds, max_markers, min_gap_s)
    missing = [p for p in plan if p.get("bar") is None]
    if missing:
        raise ValueError("the report has no project positions (bar): make it again with Cubase connected "
                         "and file_offset_s set")
    for i, p in enumerate(plan, 1):
        p["n"] = i
    res: Dict[str, Any] = {"report": str(path), "markers": plan, "count": len(plan), "dry_run": dry_run}
    if dry_run:
        res["note"] = "plan only; call again with dry_run=False to insert the markers"
        return res
    b = bridge()
    if _add_track_dialog_open():
        raise CubaseError("Cubase's Add Track dialog is open: close it first")
    todo = [p for p in plan if p["n"] >= start_at]
    if todo:
        res["timeline_check"] = _check_marker_bars(b, data, todo, beats_per_bar, assume_constant_tempo)
    cursor = b.transport.get("cursor")
    used = ((res.get("timeline_check") or {}).get("mapping_used") or {}).get("beats_per_bar") or beats_per_bar
    placed = _insert_markers(b, todo, used)
    res["placed"] = placed
    if todo and placed == 0:
        # the cursor stays on the first event: Cubase places that marker once the dialog is confirmed
        res["error"] = ("there is no Marker track: Cubase opened its Add Track dialog. Click Add Track there "
                        f"(Cubase then places marker {todo[0]['n']} itself) and call again with "
                        f"start_at={todo[0]['n'] + 1}")
    elif cursor:
        try:
            b.request("time", locator="cursor", value=cursor)  # the exact string, ticks included
        except CubaseError:
            pass
    saved = path.with_name(path.stem + "_markers.json")
    saved.write_text(_ok(plan), encoding="utf-8")
    res["saved_to"] = str(saved)
    res["next"] = "Transport > Locate Next Marker (or the Markers window) to step through them"
    return res


def _check_marker_bars(b: CubaseBridge, data: Dict[str, Any], todo: List[Dict[str, Any]], beats_per_bar: int,
                       assume_constant_tempo: bool) -> Dict[str, Any]:
    """Cubase must put every marker bar at its event's project second. The report's own mapping is used (its
    tempo, its meter and its file offset): an event's project second is t_s + file_offset_s, and its bar was
    computed from that second with that tempo and meter. A render whose start in project time was not read
    from Cubase needs assume_constant_tempo=True."""
    from ..clients.timeline import Timeline, TimelineMismatch, require_timeline
    prov = data.get("provenance") or {}
    mapping = prov.get("mapping") or {}
    bpm = mapping.get("bpm") or prov.get("bpm") or b.transport.get("tempo")
    bpb = int(mapping.get("beats_per_bar") or beats_per_bar)  # the report's meter wins over the caller's
    if not bpm:
        raise CubaseError("the report does not say at which tempo its bars were computed; nothing was inserted")
    if mapping.get("kind") == "render" and mapping.get("verified") is not True and not assume_constant_tempo:
        raise TimelineMismatch(
            "the report comes from a render whose start in project time was not read from Cubase, so its event "
            "times rest on a constant tempo; nothing was inserted. Set the secondary time display to Seconds and "
            "make the report again, or pass assume_constant_tempo=True", {"report_mapping": mapping})
    tl = Timeline(float(bpm), bpb)
    off = mapping.get("file_offset_s", prov.get("file_offset_s"))
    # reports round bars to 0.001 bar and times to 1 ms: allow exactly that much (plus float noise)
    tol = 0.0005 * tl.seconds_per_bar + 0.0005 + 1e-6
    if off is not None:
        for p in todo:
            project_s = float(p["t_s"]) + float(off)
            if abs(tl.seconds_at(float(p["bar"])) - project_s) > tol:
                raise CubaseError(f"marker {p['n']}: bar {p['bar']} is not at the event's project time "
                                  f"{project_s:.3f} s under the report's own mapping ({bpm:g} BPM, {bpb} beats per "
                                  "bar); nothing was inserted")
    res = require_timeline(b, tl, [float(p["bar"]) for p in todo], assume_constant_tempo)
    res["mapping_used"] = {"bpm": float(bpm), "beats_per_bar": bpb, "file_offset_s": off}
    return res


def _insert_markers(b: CubaseBridge, plan: List[Dict[str, Any]], beats_per_bar: int) -> int:
    """Insert one marker per plan entry, each only after Cubase shows the cursor on its bar (read back): a
    move that Cubase delays or ignores stops the run (OperationError with how many were inserted), never a
    marker at the previous position."""
    from ..outcome import OperationError
    placed = 0
    for i, p in enumerate(plan):
        try:
            _locate_verified(b, "cursor", float(p["bar"]), beats_per_bar=beats_per_bar)
        except CubaseError as e:
            raise OperationError(
                f"marker {p['n']}: the cursor could not be put on bar {p['bar']} ({e}); stopped, {placed} "
                "marker(s) inserted before it (Edit > Undo removes them one by one)",
                {"placed": placed, "placed_markers": [q["n"] for q in plan[:placed]],
                 "failed_marker": p["n"]}) from e
        b.command("Marker", "Insert Marker")
        if i == 0:
            time.sleep(0.8)
            if _add_track_dialog_open():
                return 0
        placed += 1
        time.sleep(0.15)
    return placed
