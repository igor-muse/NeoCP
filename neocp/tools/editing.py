"""Range editing of one track: split, delete, delete time, and shortening long pauses from a voice report."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..app import TrackRef, bridge, tool
from ..bridge import CubaseBridge, CubaseError
from ..clients.directaccess import _norm_title, _selected_channels
from ..clients.transport import _locate
from .common import _resolve_track, _select_exclusive, _sync_tracks
from .markers import _latest_report

# operation name -> (command category, command)
OPERATIONS = {
    "split": ("Edit", "Split Range"),            # cut the events at both range edges
    "delete": ("Edit", "Delete"),                # remove the range, leave a gap
    "delete_time": ("Edit", "Delete Time"),      # remove the range and move later events left
    "insert_silence": ("Edit", "Insert Silence"),  # push later events right by the range length
    "crop": ("Edit", "Crop Range"),              # keep only the range
}


def _source_track(b: CubaseBridge, track: Optional[TrackRef]) -> Tuple[str, int]:
    _sync_tracks(b)
    if track is None:
        sel = _selected_channels(b)
        if len(sel) != 1:
            raise CubaseError(f"pass track=... or select exactly one track (Cubase reports {sel} selected)")
        name = sel[0]
        idx = next((c["index"] for c in b.bank_channels() if _norm_title(c["name"]) == _norm_title(name)), -1)
        return name, idx
    idx = _resolve_track(b, track)
    name = next((c["name"] for c in b.bank_channels() if c["index"] == idx), None)
    if not name:
        raise CubaseError(f"track '{track}' is not in the track bank")
    return name, idx


def _apply_on_track(b: CubaseBridge, name: str, idx: int, ranges: List[Tuple[float, float]], operation: str,
                    beats_per_bar: int) -> int:
    """Run one range operation on `name` only, once per (bar0, bar1) range, in the given order.
    The range must not reach other tracks: 'Select in Loop' spans every track (hidden ones too), so it is not
    used. Instead the track is selected exclusively and, with the Range Tool, 'Select All on Tracks' puts a
    range on that track alone; its edges are then moved with the cursor ('Left/Right Selection Side to
    Cursor'). The edit tool and cursor are restored. Returns how many ranges were done."""
    cat, cmd = OPERATIONS[operation]
    sel = _select_exclusive(b, name, idx)
    if [_norm_title(x) for x in sel] != [_norm_title(name)]:
        raise CubaseError(f"could not select only '{name}' (Cubase reports {sel} selected); nothing was edited")
    cursor = b.transport.get("cursor")
    done = 0
    try:
        b.command("Tool", "Range Tool")
        time.sleep(0.15)
        for bar0, bar1 in ranges:
            b.command("Edit", "Select None")
            time.sleep(0.15)
            b.command("Edit", "Select All on Tracks")
            time.sleep(0.2)
            _locate(b, "cursor", bar0, beats_per_bar=beats_per_bar)
            time.sleep(0.15)
            b.command("Edit", "Left Selection Side to Cursor")
            time.sleep(0.15)
            _locate(b, "cursor", bar1, beats_per_bar=beats_per_bar)
            time.sleep(0.15)
            b.command("Edit", "Right Selection Side to Cursor")
            time.sleep(0.2)
            b.command(cat, cmd)
            time.sleep(0.3)
            done += 1
    finally:
        try:
            b.command("Edit", "Select None")
            b.command("Tool", "Select Tool")
        except CubaseError:
            pass
        if cursor:
            try:
                b.request("time", locator="cursor", value=cursor)
            except Exception:  # noqa: BLE001
                pass
    return done


def _to_bars(b: CubaseBridge, start: float, end: float, unit: str, file_offset_s: float,
             beats_per_bar: int) -> Tuple[float, float]:
    if unit == "bars":
        return float(start), float(end)
    if unit != "seconds":
        raise ValueError("unit must be seconds or bars")
    bpm = float(b.transport.get("tempo") or 120.0)
    k = bpm / 60.0 / beats_per_bar
    return 1 + (start + file_offset_s) * k, 1 + (end + file_offset_s) * k


@tool
def edit_range(start: float, end: float, operation: str = "split", track: Optional[TrackRef] = None,
               unit: str = "seconds", file_offset_s: float = 0.0, dry_run: bool = True,
               beats_per_bar: int = 4) -> Dict[str, Any]:
    """Edit a time range of ONE track with Cubase's range commands. operation: split (cut events at both edges),
    delete (remove, leave a gap), delete_time (remove and move later events on this track left), insert_silence
    (move later events right by the range length), crop (keep only the range). start/end in seconds of project
    time (unit='seconds'; add file_offset_s to use file times) or bars (unit='bars'). Only this track is touched:
    the range is made on it alone (Select All on Tracks, then its edges moved to the times). Every operation is one Edit > Undo step.
    dry_run=True (default) only returns the plan."""
    if operation not in OPERATIONS:
        raise ValueError(f"operation must be one of {sorted(OPERATIONS)}")
    if end <= start:
        raise ValueError("end must be after start")
    b = bridge()
    name, idx = _source_track(b, track)
    bar0, bar1 = _to_bars(b, start, end, unit, file_offset_s, beats_per_bar)
    res: Dict[str, Any] = {"track": name, "operation": operation, "bars": [round(bar0, 3), round(bar1, 3)],
                           "dry_run": dry_run}
    if dry_run:
        res["note"] = "plan only; call again with dry_run=False to edit (Edit > Undo reverts it)"
        return res
    res["done"] = _apply_on_track(b, name, idx, [(bar0, bar1)], operation, beats_per_bar)
    res["undo"] = "Edit > Undo reverts it"
    return res


def _fit_bars(phrases: List[Dict[str, Any]]) -> Tuple[float, float]:
    """bar = a + k * t_s, fitted on phrases that carry both (the report keeps file time and bar)."""
    pts = [(float(p["t_s"]), float(p["bar"])) for p in phrases if p.get("bar") is not None]
    if len(pts) < 2:
        raise ValueError("the report has no project positions (bar): make it again with Cubase connected "
                         "and file_offset_s set")
    n = len(pts)
    mt = sum(t for t, _ in pts) / n
    mb = sum(x for _, x in pts) / n
    var = sum((t - mt) ** 2 for t, _ in pts)
    k = sum((t - mt) * (x - mb) for t, x in pts) / var if var > 0 else 0.0
    if k <= 0:
        raise ValueError("cannot map the report's times to bars")
    return mb - k * mt, k


def plan_pause_cuts(phrases: List[Dict[str, Any]], min_pause_s: float, keep_s: float,
                    max_cuts: Optional[int] = None) -> List[Dict[str, Any]]:
    """Pauses between phrases longer than min_pause_s, shortened to keep_s (half kept on each side).
    Longest first if max_cuts limits them; returned in time order."""
    ph = sorted(phrases, key=lambda p: float(p["t_s"]))
    cuts = []
    for a, nb in zip(ph, ph[1:]):
        e, s = float(a["end_s"]), float(nb["t_s"])
        gap = s - e
        if gap >= min_pause_s and gap > keep_s:
            cuts.append({"pause_from_s": round(e, 3), "pause_s": round(gap, 2),
                         "cut_from_s": round(e + keep_s / 2, 3), "cut_to_s": round(s - keep_s / 2, 3),
                         "removed_s": round(gap - keep_s, 2)})
    if max_cuts is not None and len(cuts) > max_cuts:
        cuts = sorted(sorted(cuts, key=lambda c: -c["pause_s"])[:max_cuts], key=lambda c: c["cut_from_s"])
    return cuts


@tool
def shorten_pauses(report: Optional[str] = None, track: Optional[TrackRef] = None, min_pause_s: float = 2.0,
                   keep_s: float = 0.8, max_cuts: int = 20, dry_run: bool = True,
                   beats_per_bar: int = 4) -> Dict[str, Any]:
    """Shorten long pauses of a voice track using a voice report's phrase list: every pause longer than
    min_pause_s is cut down to keep_s (half kept after the phrase, half before the next one) with Delete Time on
    that track only (the range is made on that track alone), from the last pause to the first so earlier positions stay valid. At most max_cuts (the
    longest). report: voice_report JSON made with Cubase connected and file_offset_s set (default: newest).
    Other tracks are not moved, so this is for a voice track that nothing else has to stay in sync with.
    dry_run=True (default) returns the plan with the total time saved. Each cut is one Edit > Undo step; try it
    on a copy of the track first."""
    path = Path(report) if report else _latest_report()
    data = json.loads(path.read_text(encoding="utf-8"))
    phrases = (data.get("all_events") or {}).get("phrases") or []
    if len(phrases) < 2:
        raise ValueError(f"{path} has no phrase list (all_events.phrases): use a JSON saved by voice_report")
    a, k = _fit_bars(phrases)
    cuts = plan_pause_cuts(phrases, float(min_pause_s), float(keep_s), max(0, int(max_cuts)))
    for i, c in enumerate(cuts, 1):
        c["n"] = i
        c["bars"] = [round(a + k * c["cut_from_s"], 4), round(a + k * c["cut_to_s"], 4)]
    res: Dict[str, Any] = {"report": str(path), "cuts": cuts, "count": len(cuts),
                           "removed_s": round(sum(c["removed_s"] for c in cuts), 1), "dry_run": dry_run}
    if dry_run or not cuts:
        res["note"] = "plan only; call again with dry_run=False (and track=...) to cut"
        return res
    b = bridge()
    name, idx = _source_track(b, track)
    ranges = [tuple(c["bars"]) for c in reversed(cuts)]
    res["track"] = name
    res["done"] = _apply_on_track(b, name, idx, ranges, "delete_time", beats_per_bar)
    res["undo"] = f"{res['done']} Edit > Undo steps revert it"
    res["note"] = "the voice report's times no longer match this track: make a new report before more edits"
    return res
