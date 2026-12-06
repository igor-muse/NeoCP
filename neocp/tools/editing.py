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
from . import journal as J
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


def _cmd(b: CubaseBridge, cat: str, cmd: str, pause: float = 0.15) -> None:
    b.command(cat, cmd)
    time.sleep(pause)


def _range(b: CubaseBridge, bar0: float, bar1: float, beats_per_bar: int) -> None:
    """With the Range Tool: a range from bar0 to bar1 (Select All on Tracks, then both edges moved with the
    cursor). Cubase spans it over every track; the lock guard keeps the others untouched."""
    _cmd(b, "Edit", "Select None")
    _cmd(b, "Edit", "Select All on Tracks", 0.2)
    _locate(b, "cursor", bar0, beats_per_bar=beats_per_bar)
    time.sleep(0.15)
    _cmd(b, "Edit", "Left Selection Side to Cursor")
    _locate(b, "cursor", bar1, beats_per_bar=beats_per_bar)
    time.sleep(0.15)
    _cmd(b, "Edit", "Right Selection Side to Cursor", 0.2)


EDITOR_PREFIXES = ("Crossfade", "Fade In", "Fade Out", "Lock Event Attributes")


def _dismiss_editors(b: CubaseBridge, closed: List[str]) -> None:
    """Audio > Crossfade on a range that already has a crossfade opens the Crossfade editor (on whatever
    monitor), which takes the keyboard focus: Cubase then ignores every following key command. Close such
    windows and give the focus back to the Project window."""
    from .. import winui
    got = winui.close_host_windows(EDITOR_PREFIXES)
    if got:
        closed.extend(got)
        winui.activate_project()
        time.sleep(0.2)


class _OneTrack:
    """Context for edits on one track only.

    Object edits (Select Tool: Select Events under Cursor, Split at Cursor, Mute Events, event volume) act on
    the selected track's events alone, so the track is just selected exclusively.
    Range edits (Range Tool: Delete Time, Crossfade, ...) span every track in Cubase 16, hidden ones too, even
    after 'Select All on Tracks' on one selected track. So with guard=True every event of the project is
    locked first (Select All, Lock), then the events of this track are unlocked (Select All on Tracks, Unlock):
    range commands skip locked events. On exit every event is unlocked again (so events that were locked
    before are unlocked too), the Select Tool is back and the cursor is where it was."""

    def __init__(self, b: CubaseBridge, name: str, idx: int, guard: bool) -> None:
        self.b, self.name, self.idx, self.guard = b, name, idx, guard
        self.cursor = None
        self.locked = False
        self.closed: List[str] = []

    def select(self) -> None:
        sel = _select_exclusive(self.b, self.name, self.idx)
        if [_norm_title(x) for x in sel] != [_norm_title(self.name)]:
            raise CubaseError(f"could not select only '{self.name}' (Cubase reports {sel} selected); "
                              "nothing was edited")

    def __enter__(self) -> "_OneTrack":
        b = self.b
        self.select()
        self.cursor = b.transport.get("cursor")
        _cmd(b, "Tool", "Select Tool")
        _dismiss_editors(b, self.closed)
        if self.guard:
            _cmd(b, "Edit", "Select All", 0.2)
            # Lock on events that are locked already opens the Lock Event Attributes dialog: unlock first
            _cmd(b, "Edit", "Unlock", 0.3)
            _cmd(b, "Edit", "Lock", 0.3)
            self.locked = True
            n = len(self.closed)
            _dismiss_editors(b, self.closed)
            if any(t.startswith("Lock Event Attributes") for t in self.closed[n:]):
                self.__exit__()
                raise CubaseError("Cubase opened the Lock Event Attributes dialog instead of locking the events "
                                  "(closed it); nothing was edited")
            _cmd(b, "Edit", "Select None")
            self.select()
            _cmd(b, "Edit", "Select All on Tracks", 0.2)
            _cmd(b, "Edit", "Unlock", 0.3)
            _cmd(b, "Edit", "Select None")
        return self

    def __exit__(self, *exc: Any) -> None:
        b = self.b
        _dismiss_editors(b, self.closed)
        try:
            _cmd(b, "Tool", "Select Tool")
            if self.locked:
                _cmd(b, "Edit", "Select All", 0.2)
                _cmd(b, "Edit", "Unlock", 0.3)
            _cmd(b, "Edit", "Select None")
        except CubaseError:
            pass
        if self.cursor:
            try:
                b.request("time", locator="cursor", value=self.cursor)
            except Exception:  # noqa: BLE001
                pass

    # --- range edits (need guard=True) ---
    def range_command(self, bar0: float, bar1: float, cat: str, cmd: str, beats_per_bar: int) -> None:
        if not self.guard:
            raise CubaseError("range edits need the lock guard")
        _cmd(self.b, "Tool", "Range Tool")
        _range(self.b, bar0, bar1, beats_per_bar)
        _cmd(self.b, cat, cmd, 0.3)
        if cat == "Audio":
            _dismiss_editors(self.b, self.closed)
        _cmd(self.b, "Edit", "Select None")

    def crossfade(self, bar: float, half_bars: float, beats_per_bar: int) -> None:
        """Crossfade the join at `bar` (range bar - half .. bar + half, Audio > Crossfade)."""
        self.range_command(bar - half_bars, bar + half_bars, "Audio", "Crossfade", beats_per_bar)

    def fade(self, bar0: float, bar1: float, beats_per_bar: int) -> None:
        """Fade in or out inside an event: Audio > Adjust Fades to Range on bar0..bar1."""
        self.range_command(bar0, bar1, "Audio", "Adjust Fades to Range", beats_per_bar)

    # --- object edits ---
    def events_at(self, bar: float, beats_per_bar: int) -> None:
        _cmd(self.b, "Tool", "Select Tool")
        _cmd(self.b, "Edit", "Select None")
        _locate(self.b, "cursor", bar, beats_per_bar=beats_per_bar)
        time.sleep(0.15)
        _cmd(self.b, "Edit", "Select Events under Cursor", 0.2)

    def split_at(self, bar: float, beats_per_bar: int) -> None:
        self.events_at(bar, beats_per_bar)
        _cmd(self.b, "Edit", "Split at Cursor", 0.3)


def _counts(t: "_OneTrack", done: int, fades: int) -> Dict[str, Any]:
    d: Dict[str, Any] = {"done": done, "fades": fades}
    if t.closed:
        d["editors_closed"] = t.closed
    return d


def _apply_on_track(b: CubaseBridge, name: str, idx: int, ranges: List[Tuple[float, float]], operation: str,
                    beats_per_bar: int, fade_ms: float = 0.0, tool_name: str = "edit_range") -> Dict[str, Any]:
    """Run one range operation on `name` only, once per (bar0, bar1) range, in the given order, under the lock
    guard (see _OneTrack). fade_ms > 0 smooths the edits: after delete_time a crossfade of fade_ms centred on
    the join; after delete a fade-out of fade_ms before the gap and a fade-in after it. Returns the counts of
    edits and fades done."""
    cat, cmd = OPERATIONS[operation]
    bpm = float(b.transport.get("tempo") or 120.0)
    fade_bars = max(0.0, float(fade_ms)) / 1000.0 * bpm / 60.0 / beats_per_bar
    done = fades = 0
    with _OneTrack(b, name, idx, guard=True) as t:
        for bar0, bar1 in ranges:
            t.range_command(bar0, bar1, cat, cmd, beats_per_bar)
            done += 1
            n = 0
            if fade_bars > 0 and operation == "delete_time":
                t.crossfade(bar0, fade_bars / 2, beats_per_bar)
                n = 1
            elif fade_bars > 0 and operation == "delete":
                t.fade(bar0 - fade_bars, bar0, beats_per_bar)
                t.fade(bar1, bar1 + fade_bars, beats_per_bar)
                n = 2
            fades += n
            J.record(tool_name, name, "shorten_pauses" if tool_name == "shorten_pauses" else operation,
                     [bar0, bar1], seconds_removed=round((bar1 - bar0) * 60.0 / bpm * beats_per_bar, 3)
                     if operation == "delete_time" else None, fade_ms=fade_ms if n else 0)
    return _counts(t, done, fades)


def _to_bars(b: CubaseBridge, start: float, end: float, unit: str, file_offset_s: float,
             beats_per_bar: int) -> Tuple[float, float]:
    if unit == "bars":
        return float(start), float(end)
    if unit != "seconds":
        raise ValueError("unit must be seconds or bars")
    bpm = float(b.transport.get("tempo") or 120.0)
    k = bpm / 60.0 / beats_per_bar
    return 1 + (start + file_offset_s) * k, 1 + (end + file_offset_s) * k


def _stale_warning(track: str) -> Optional[str]:
    """A warning when the newest voice report is older than an edit that moved time on this track."""
    try:
        rep = _latest_report()
    except ValueError:
        return None
    sh = J.stale_report(rep, track)
    return J.stale_error(f"the newest voice report ({rep.name})", sh) if sh else None


UNDO_NOTE = ("Edit > History shows the steps; locking and unlocking are undo steps too, so undo back to the "
             "step before 'Lock' to revert everything")


@tool
def edit_range(start: float, end: float, operation: str = "split", track: Optional[TrackRef] = None,
               unit: str = "seconds", file_offset_s: float = 0.0, dry_run: bool = True,
               beats_per_bar: int = 4, fade_ms: float = 20.0) -> Dict[str, Any]:
    """Edit a time range of ONE track with Cubase's range commands. operation: split (cut events at both edges),
    delete (remove, leave a gap), delete_time (remove and move later events on this track left), insert_silence
    (move later events right by the range length), crop (keep only the range). start/end in seconds of project
    time (unit='seconds'; add file_offset_s to use file times) or bars (unit='bars').
    Only this track is touched: every event of the project is locked, this track's events are unlocked, the
    range command runs, then all events are unlocked again (events that were locked before end up unlocked).
    fade_ms (default 20, 0 = none): after delete_time a crossfade of that length centred on the join; after
    delete a fade-out before the gap and a fade-in after it. dry_run=True (default) only returns the plan."""
    if operation not in OPERATIONS:
        raise ValueError(f"operation must be one of {sorted(OPERATIONS)}")
    if end <= start:
        raise ValueError("end must be after start")
    b = bridge()
    name, idx = _source_track(b, track)
    bar0, bar1 = _to_bars(b, start, end, unit, file_offset_s, beats_per_bar)
    res: Dict[str, Any] = {"track": name, "operation": operation, "bars": [round(bar0, 4), round(bar1, 4)],
                           "fade_ms": fade_ms, "dry_run": dry_run}
    if dry_run:
        res["note"] = "plan only; call again with dry_run=False to edit"
        return res
    res.update(_apply_on_track(b, name, idx, [(bar0, bar1)], operation, beats_per_bar, fade_ms))
    res["undo"] = UNDO_NOTE
    if operation in J.SHIFTING:
        res["note"] = "time moved on this track: voice reports made before this edit are out of date"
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
                   beats_per_bar: int = 4, fade_ms: float = 20.0, ignore_stale: bool = False) -> Dict[str, Any]:
    """Shorten long pauses of a voice track using a voice report's phrase list: every pause longer than
    min_pause_s is cut down to keep_s (half kept after the phrase, half before the next one) with Delete Time on
    that track only (all other events are locked meanwhile, see edit_range), from the last pause to the first
    so earlier positions stay valid, each join crossfaded over fade_ms (default 20, 0 = none). At most max_cuts
    (the longest). Refused when the report is older than an edit that moved time on the track (see
    edit_journal), unless ignore_stale. report: voice_report JSON made with Cubase connected and file_offset_s set (default: newest).
    Other tracks are not moved, so this is for a voice track that nothing else has to stay in sync with.
    dry_run=True (default) returns the plan with the total time saved. Try it on a copy of the track first."""
    path = Path(report) if report else _latest_report()
    sh = J.stale_report(path, track if isinstance(track, str) else None) if not ignore_stale else []
    if sh:
        raise ValueError(J.stale_error(f"the report {path.name}", sh))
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
    res.update(_apply_on_track(b, name, idx, ranges, "delete_time", beats_per_bar, fade_ms, "shorten_pauses"))
    res["undo"] = UNDO_NOTE
    res["note"] = "the voice report's times no longer match this track: make a new report before more edits"
    return res


MAX_EVENT_GAIN_DB = 6.0  # Cubase's event volume goes up to +6 dB


def _spot_plan(bar0: float, bar1: float, action: str, gain_db: float) -> Dict[str, Any]:
    if action not in ("gain", "mute"):
        raise ValueError("action must be gain or mute")
    if bar1 <= bar0:
        raise ValueError("end must be after start")
    d: Dict[str, Any] = {"bars": [round(bar0, 4), round(bar1, 4)], "action": action}
    if action == "gain":
        steps = int(round(max(-60.0, min(MAX_EVENT_GAIN_DB, float(gain_db)))))
        d["gain_db"] = steps  # Increment/Decrement Event Volume move 1 dB per step
    return d


def _apply_spots(b: CubaseBridge, name: str, idx: int, spots: List[Dict[str, Any]], fade_ms: float,
                 beats_per_bar: int, tool_name: str = "fix_spot") -> Dict[str, Any]:
    """Cut each spot out of the track's events (Split at Cursor on both edges, Select Tool, only this track's
    selected events are split) and change the middle event: Mute Events, or its event volume in 1 dB steps.
    fade_ms > 0: a gain change gets a crossfade of that length on both cuts, a muted part a fade-out before
    it and a fade-in after it (range commands, under the lock guard)."""
    bpm = float(b.transport.get("tempo") or 120.0)
    fade_bars = max(0.0, float(fade_ms)) / 1000.0 * bpm / 60.0 / beats_per_bar
    done = fades = 0
    with _OneTrack(b, name, idx, guard=fade_bars > 0) as t:
        for sp in spots:
            bar0, bar1 = sp["bars"]
            t.split_at(bar0, beats_per_bar)
            t.split_at(bar1, beats_per_bar)
            t.events_at((bar0 + bar1) / 2, beats_per_bar)
            if sp["action"] == "mute":
                _cmd(b, "Edit", "Mute Events", 0.2)
            else:
                g = int(sp["gain_db"])
                cmd = "Increment Event Volume" if g > 0 else "Decrement Event Volume"
                for _ in range(abs(g)):
                    b.command("Audio", cmd)
                time.sleep(0.2)
            _cmd(b, "Edit", "Select None")
            done += 1
            faded = fade_bars > 0 and not (sp["action"] == "gain" and not sp["gain_db"])
            if faded:
                half = min(fade_bars, (bar1 - bar0) / 2)
                if sp["action"] == "mute":
                    t.fade(bar0 - half, bar0, beats_per_bar)
                    t.fade(bar1, bar1 + half, beats_per_bar)
                else:
                    t.crossfade(bar0, half / 2, beats_per_bar)
                    t.crossfade(bar1, half / 2, beats_per_bar)
                fades += 2
            J.record(tool_name, name, sp["action"], [bar0, bar1], gain_db=sp.get("gain_db"),
                     fade_ms=fade_ms if faded else 0)
    return _counts(t, done, fades)


@tool
def fix_spot(start: float, end: float, action: str = "gain", gain_db: float = -6.0,
             track: Optional[TrackRef] = None, unit: str = "seconds", file_offset_s: float = 0.0,
             fade_ms: float = 10.0, dry_run: bool = True, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Spot fix of one short place on ONE track (a click, a bump, a cough, a too loud word), offline, without
    automation: the event is split at start and end and the middle piece is changed.
    action='gain': its event (clip) volume changes by gain_db, rounded to whole dB (Cubase steps of 1 dB,
    at most +6). action='mute': the piece is muted (Mute Events; the audio stays and can be unmuted).
    fade_ms (default 10, 0 = none) smooths the cuts: crossfades for a gain change, fade-out/fade-in around a
    muted piece; range commands run with every other event locked, as in edit_range.
    start/end in seconds of project time (unit='seconds'; add file_offset_s to use file times) or bars.
    dry_run=True (default) only returns the plan. The split, the change and each fade are Edit > Undo steps."""
    b = bridge()
    name, idx = _source_track(b, track)
    bar0, bar1 = _to_bars(b, start, end, unit, file_offset_s, beats_per_bar)
    sp = _spot_plan(bar0, bar1, action, gain_db)
    res: Dict[str, Any] = {"track": name, **sp, "fade_ms": fade_ms, "dry_run": dry_run}
    warn = _stale_warning(name)
    if warn:
        res["warning"] = warn
    if dry_run:
        res["note"] = "plan only; call again with dry_run=False to edit"
        return res
    res.update(_apply_spots(b, name, idx, [sp], fade_ms, beats_per_bar))
    res["undo"] = UNDO_NOTE
    return res
