"""Range editing of one track: split, delete, delete time, and shortening long pauses from a voice report."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import config
from .. import validate as V
from ..app import TrackRef, bridge, tool
from ..bridge import CubaseBridge, CubaseError
from ..clients.directaccess import _norm_title, _selected_channels
from ..clients.timeline import Timeline, TimelineMismatch, require_timeline, require_unblocked, timeline
from ..clients.transport import _locate_step
from .common import _require_bars_format, _resolve_track, _select_exclusive, _sync_tracks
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


logger = logging.getLogger(__name__)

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


# presses of the same command allowed in one Cubase idle cycle: the script has CMD_COPIES (6) bindings for
# the commands edits repeat, and Cubase runs several of them in one cycle (seen live: 3 x Decrement Event
# Volume in one cycle = -3 dB)
# (NEOCP_SEQ_PER_IDLE, see config.seq_per_idle)


class _Batch:
    """Steps sent to Cubase as one batch (CubaseBridge.seq): Cubase runs several different commands of one
    idle cycle (~0.1 s) in order, each seeing what the previous ones did, so a whole edit takes a few cycles
    instead of one request and a pause per command."""

    def __init__(self, b: CubaseBridge, beats_per_bar: int) -> None:
        self.b, self.bpb = b, beats_per_bar
        self.per_idle = config.seq_per_idle()
        self.steps: List[List[Any]] = []

    def cmd(self, cat: str, cmd: str, times: int = 1) -> "_Batch":
        self.steps.extend(["c", cat, cmd] for _ in range(max(0, times)))
        return self

    def at(self, bar: float, locator: str = "cursor") -> "_Batch":
        """Move the cursor (or a locator). Cubase applies the new position only from the next idle cycle on
        (seen live: Select Events under Cursor in the same cycle used the old position), so the cycle ends
        here."""
        self.steps.append(_locate_step(self.b, locator, bar, beats_per_bar=self.bpb))
        self.steps.append(["i"])
        return self

    def raw_time(self, value: str, locator: str = "cursor") -> "_Batch":
        self.steps.append(["t", locator, str(value), "primary"])
        return self

    def extend(self, other: "_Batch") -> "_Batch":
        self.steps.extend(other.steps)
        return self

    def run(self) -> Dict[str, Any]:
        steps, self.steps = self.steps, []
        if not steps:
            return {"steps": 0, "idles": 0}
        return self.b.seq(steps, per_idle=self.per_idle)


EDITOR_SETTLE_S = 0.2  # wait for an editor window after a batch that ends with an Audio command
LOCK_SETTLE_S = 0.4  # wait for the Lock Event Attributes dialog after a Lock (it decides what the guard does)
LOCK_LATE_S = 0.6  # a second look after a Lock without a dialog: a late dialog must not pass for "no locks"
EDITOR_PREFIXES = ("Crossfade", "Fade In", "Fade Out", "Lock Event Attributes")


def _dismiss_editors(b: CubaseBridge, closed: List[str], settle: float = 0.4) -> List[str]:
    """Audio > Crossfade on a range that already has a crossfade opens the Crossfade editor (on whatever
    monitor), which takes the keyboard focus: Cubase then ignores every following key command. Close such
    windows and give the focus back to the Project window. Returns the windows closed now."""
    from .. import winui
    try:
        got = winui.close_host_windows(EDITOR_PREFIXES, settle=settle)
    except winui.WindowStillOpen as e:
        raise CubaseError(f"{e}; NeoCP stopped (Cubase ignores key commands while such a window is open)",
                          {"windows_still_open": e.titles}) from e
    if got:
        closed.extend(got)
        _regain_project(winui)
    return got or []


def _regain_project(winui) -> None:
    """After closing a Cubase window, the Project window must have the keyboard again (foreground, enabled)
    before any further key command: else they would go elsewhere. Raises CubaseError when it does not."""
    st: Dict[str, Any] = {}
    for _ in range(3):
        winui.activate_project()
        time.sleep(0.2)
        st = winui.project_window_state()
        if st.get("found") and st.get("enabled") and st.get("foreground"):
            return
    raise CubaseError(f"after closing a Cubase window the Project window did not get the keyboard back ({st}); "
                      "NeoCP stopped sending key commands. Click the Project window's track list, then check "
                      "Edit > History", {"project_window": st})


class ExistingLocks(CubaseError):
    """The project already has locked events: the lock guard cannot restore them, so nothing was changed."""


LOCK_DIALOG = "Lock Event Attributes"


def _lock_dialog(closed: List[str]) -> bool:
    return any(t.startswith(LOCK_DIALOG) for t in closed)


class _OneTrack:
    """Context for edits on one track only.

    Object edits (Select Tool: Select Events under Cursor, Split at Cursor, Mute Events, event volume) act on
    the selected track's events alone, so the track is just selected exclusively.
    Range edits (Range Tool: Delete Time, Crossfade, ...) span every track in Cubase 16, hidden ones too, even
    after 'Select All on Tracks' on one selected track. So with guard=True every event of the project is
    locked first (Select All, Lock), then the events of this track are unlocked (Select All on Tracks, Unlock):
    range commands skip locked events.
    Cubase does not report lock states to scripts, but Edit > Lock on a selection that holds any locked event
    opens the Lock Event Attributes dialog instead of locking (seen live on 16.0.5, also when only one of many
    selected events is locked), and cancelling that dialog changes nothing. The guard uses this twice:
    - before: Select All, Lock (the Project window must be foreground and enabled, on Windows only: elsewhere
      NeoCP cannot see the dialog and refuses). A dialog means the project already has locked events; it is
      cancelled (and must be gone) and the edit is refused (ExistingLocks), nothing changed, unless
      unlock_existing=True (then those locks are cleared on purpose and the answer says so). No dialog, none
      on a second look and the Project window still enabled (no modal dialog) establish that no event was
      locked, so unlocking every event at the end restores the project's lock state. Anything else is
      uncertain: refused, and no Unlock on every event is sent.
    - after locking: Lock again on the same selection must open the dialog (it shows that Lock took effect);
      it is cancelled. No dialog: nothing is edited. It does not show that every event outside the track is
      locked: that rests on Select All acting in the Project window, which scripts cannot observe.
    On exit every event is unlocked again (only when it is established that the guard locked them), the Select
    Tool is back and the cursor is where it was.
    Edits are built as batches (see _Batch): one batch per edit, Audio commands at its end, because an editor
    window opened by one of them makes Cubase ignore the rest of the batch."""

    def __init__(self, b: CubaseBridge, name: str, idx: int, guard: bool, beats_per_bar: int = 4,
                 unlock_existing: bool = False) -> None:
        self.b, self.name, self.idx, self.guard, self.bpb = b, name, idx, guard, beats_per_bar
        self.unlock_existing = unlock_existing
        self.cursor = None
        # lock state the guard is responsible for: None (nothing locked by NeoCP), "ours" (NeoCP locked every
        # event of a project that had no locked event, so Unlock on all restores it) or "unknown" (a lock batch
        # failed half way: whether locks were there before is not known, so nothing is unlocked blindly)
        self.locked: Optional[str] = None
        self.existing_locks: Optional[bool] = None
        self.locks_cleared = False
        self.unlock = "not sent"  # Unlock on every event at the end: not sent / dispatched / failed
        self.closed: List[str] = []
        self.batches = 0
        self.idles = 0
        self.started = False  # set once the setup may have changed something
        self.cleanup_problems: List[str] = []

    def batch(self) -> _Batch:
        return _Batch(self.b, self.bpb)

    def run(self, bt: _Batch, settle: float = EDITOR_SETTLE_S) -> List[str]:
        """Run a batch, then close editor windows it opened; returns the windows closed."""
        opens = any(st[0] == "c" and (st[1] == "Audio" or st[2] == "Lock") for st in bt.steps)
        r = bt.run()
        self.batches += 1
        self.idles += int(r.get("idles") or 0)
        # only Audio commands and Lock open windows; the reply comes one cycle after the last press
        return _dismiss_editors(self.b, self.closed, settle=settle) if opens else []

    def run_groups(self, prefix: _Batch, groups: List[_Batch]) -> List[int]:
        """prefix with the first group in one batch, then every further group in a batch of its own. Each group
        ends with an Audio command that may open an editor window (which makes Cubase ignore the commands after
        it in the same batch), so a group never shares a batch with a later one, and nothing is ever run again:
        a group whose batch opened an editor is reported (its edit may not have happened) instead of replayed.
        Returns the indexes of those groups."""
        uncertain: List[int] = []
        first = prefix.extend(groups[0]) if groups else prefix
        if self.run(first) and groups:
            uncertain.append(0)
        for i, g in enumerate(groups[1:], start=1):
            if self.run(_Batch(self.b, self.bpb).extend(g)):
                uncertain.append(i)
        return uncertain

    def select(self) -> None:
        sel = _select_exclusive(self.b, self.name, self.idx)
        if [_norm_title(x) for x in sel] != [_norm_title(self.name)]:
            raise CubaseError(f"could not select only '{self.name}' (Cubase reports {sel} selected); "
                              "nothing was edited")

    def __enter__(self) -> "_OneTrack":
        # the mutation boundary: whatever was checked before (a render for a dry run included) may have left a
        # cursor request unresolved, so the block is checked here, before anything is sent
        require_unblocked()
        # the setup is inside the restore scope: a setup batch that fails after some of its steps ran (locks
        # included) is cleaned up like a failed edit
        try:
            self._setup()
        except BaseException as e:
            self.__exit__(type(e), e, e.__traceback__)
            raise
        return self

    def _setup(self) -> None:
        b = self.b
        _require_bars_format(b)
        self.select()
        self.cursor = b.transport.get("cursor")
        self.started = True
        self.run(self.batch().cmd("Tool", "Select Tool"))
        if self.guard:
            self._lock_all_but_this_track()

    def _lock_run(self, bt: _Batch) -> List[str]:
        """A lock batch: the Lock dialogs it opened are the guard's own signal, not editor windows to report."""
        got = self.run(bt, settle=LOCK_SETTLE_S)
        self.closed[:] = [t for t in self.closed if not t.startswith(LOCK_DIALOG)]
        return got

    def _require_project_window(self) -> None:
        """Key commands go to the foreground window: the Project window must be it, and enabled (no modal
        dialog of Cubase open). Refuses otherwise, before any lock command."""
        from .. import winui
        st = winui.project_window_state()
        if st.get("found") and not st.get("foreground"):
            winui.activate_project()
            st = winui.project_window_state()
        if not (st.get("found") and st.get("enabled") and st.get("foreground")):
            raise CubaseError(f"the Cubase Project window is not ready for key commands ({st}): bring it to the "
                              "front and close open dialogs; nothing was edited")

    def _lock_run_windows(self, settle: float) -> List[str]:
        got = _dismiss_editors(self.b, self.closed, settle=settle)
        self.closed[:] = [t for t in self.closed if not t.startswith(LOCK_DIALOG)]
        return got

    def _lock_all_but_this_track(self) -> None:
        from .. import winui
        if not winui.watch_supported():
            raise CubaseError("range edits need the lock guard, which watches Cubase's Lock dialog; NeoCP can only "
                              "see Cubase's windows on Windows, so nothing was edited")
        self._require_project_window()
        # "unknown" while a lock batch runs: if it fails half way, no blind Unlock on every event follows
        self.locked = "unknown"
        # Select None first: if Cubase ignores Select All, the selection is empty, Lock does nothing and the
        # probe below fails, instead of locking whatever happened to be selected
        got = self._lock_run(self.batch().cmd("Edit", "Select None").cmd("Edit", "Select All").cmd("Edit", "Lock"))
        dialog = _lock_dialog(got)
        if not dialog:
            late = self._lock_run_windows(LOCK_LATE_S)
            dialog = _lock_dialog(late)
            if not dialog:
                st = winui.project_window_state()
                if not (st.get("found") and st.get("enabled")):
                    # whether Lock locked anything or a dialog is pending cannot be told: keep "unknown"
                    raise CubaseError(f"after Edit > Lock the Project window reports {st}: NeoCP cannot tell whether "
                                      "the project had locked events, so nothing was edited")
        if dialog:
            # the dialog was cancelled (closed and gone, else WindowStillOpen was raised): nothing changed
            self.locked = None
            self.existing_locks = True
            if not self.unlock_existing:
                raise ExistingLocks(
                    "the project has locked events (Edit > Lock opened the Lock Event Attributes dialog; it was "
                    "cancelled): NeoCP cannot restore them after a range edit, so nothing was edited. Unlock them "
                    "first (Edit > Select All, Edit > Unlock), or pass unlock_locked_events=True to clear every "
                    "lock of the project on purpose", {"existing_locks": True})
            self.locked = "unknown"
            got = self._lock_run(self.batch().cmd("Edit", "Select None").cmd("Edit", "Select All")
                                 .cmd("Edit", "Unlock").cmd("Edit", "Lock"))
            if _lock_dialog(got) or _lock_dialog(self._lock_run_windows(LOCK_LATE_S)):
                raise CubaseError("Cubase opened the Lock Event Attributes dialog again after unlocking every "
                                  "event (closed it); nothing was edited")
            self.locks_cleared = True
        else:
            self.existing_locks = False
        # Lock must be shown to have taken effect before NeoCP owns the locks: a Lock that Cubase ignored (focus
        # elsewhere) opens no dialog either, so "no dialog" alone proves nothing. Until the probe below opens the
        # dialog the state stays "unknown" (no Unlock on every event on exit).
        probe = self._lock_run(self.batch().cmd("Edit", "Lock"))
        if not _lock_dialog(probe):
            raise CubaseError("Edit > Lock could not be shown to take effect (a second Lock opened no Lock Event "
                              "Attributes dialog: the key commands probably went to another panel); nothing was "
                              "edited" + ("; the locks the project had were cleared on purpose (unlock_locked_events)"
                                          if self.locks_cleared else ""),
                              {"locks_cleared": self.locks_cleared})
        # no event was locked before (no dialog, none later, no modal state) or every lock was cleared on
        # purpose, and the Lock took effect: Unlock on every event restores the project's lock state
        self.locked = "ours"
        # the probe shows that Lock took effect on the selection; that the selection was every event of the
        # project rests on Select All acting in the Project window (checked as foreground above): Cubase cannot
        # report event selection or per-event locks to scripts
        self.run(self.batch().cmd("Edit", "Select None"))
        self.select()
        self.run(self.batch().cmd("Edit", "Select All on Tracks").cmd("Edit", "Unlock")
                 .cmd("Edit", "Select None"))

    def __exit__(self, *exc: Any) -> None:
        """Put the project back (every event unlocked, Select Tool, cursor). Never replayed against a batch
        whose outcome is unknown: while writes are fenced the cleanup is skipped and the recovery steps are
        reported instead. Problems go to cleanup_problems, and onto the error in flight."""
        if not self.started:
            return
        if self.locked == "ours":
            recovery = ("Edit > Select All, then Edit > Unlock (or undo back to the step before 'Lock' in "
                        "Edit > History)")
        elif self.locked == "unknown":
            recovery = ("undo back to the step before 'Lock' in Edit > History (events that were locked before "
                        "must stay locked, so a plain Unlock on every event is not done)")
        else:
            recovery = "Edit > Select None"
        focus_lost = None
        try:
            _dismiss_editors(self.b, self.closed)
        except Exception as e:  # noqa: BLE001 - reported below
            focus_lost = e
        from .. import winui
        if focus_lost is None and winui.watch_supported():
            st = winui.project_window_state()
            if not (st.get("found") and st.get("enabled") and st.get("foreground")):
                try:
                    _regain_project(winui)
                except CubaseError as e:
                    focus_lost = e
        if focus_lost is not None:
            # a window is still open or the Project window lost the keyboard: key commands would go elsewhere
            self.cleanup_problems.append(
                f"cleanup skipped: {focus_lost}" + ("; the project's events may still be locked" if self.locked
                                                    else "") + f". Then: {recovery}")
            self.unlock = "not sent"
        elif getattr(self.b, "unknown", None) is not None and not self.b.resolve_unknown():
            self.cleanup_problems.append(
                "cleanup skipped: an edit batch has an unknown outcome, so nothing more is sent to Cubase"
                + (" and the project's events may still be locked" if self.locked else "")
                + f"; once Cubase answers again: {recovery}")
        else:
            bt = self.batch().cmd("Tool", "Select Tool")
            if self.locked == "ours":
                bt.cmd("Edit", "Select All").cmd("Edit", "Unlock")
            elif self.locked == "unknown":
                self.cleanup_problems.append(
                    "a lock step failed half way: the project's events may still be locked, and NeoCP does not "
                    f"unlock every event blindly (that would clear locks set before): {recovery}")
            bt.cmd("Edit", "Select None")
            if self.cursor:
                bt.raw_time(self.cursor)
            try:
                self.run(bt)
                if self.locked == "ours":
                    self.unlock = "dispatched"
            except Exception as e:  # noqa: BLE001 - reported, never retried blindly
                if self.locked == "ours":
                    self.unlock = "failed"
                self.cleanup_problems.append(
                    f"cleanup failed ({e})" + ("; the project's events may still be locked" if self.locked else "")
                    + f": {recovery}")
        err = exc[1] if len(exc) > 1 else None
        if self.cleanup_problems and isinstance(err, CubaseError):
            err.details.setdefault("cleanup_problems", []).extend(self.cleanup_problems)

    # --- batch builders ---
    def range_steps(self, bar0: float, bar1: float, cat: str, cmd: str) -> _Batch:
        """Range Tool, a range bar0..bar1 on this track (Select All on Tracks, both edges moved with the cursor;
        Cubase spans it over every track, the lock guard keeps the others untouched), then the command."""
        if not self.guard:
            raise CubaseError("range edits need the lock guard")
        return (self.batch().cmd("Tool", "Range Tool").cmd("Edit", "Select None")
                .cmd("Edit", "Select All on Tracks").at(bar0).cmd("Edit", "Left Selection Side to Cursor")
                .at(bar1).cmd("Edit", "Right Selection Side to Cursor").cmd(cat, cmd))

    def crossfade_steps(self, bar: float, half_bars: float) -> _Batch:
        """Crossfade the join at `bar` (range bar - half .. bar + half, Audio > Crossfade)."""
        return self.range_steps(bar - half_bars, bar + half_bars, "Audio", "Crossfade")

    def fade_steps(self, bar0: float, bar1: float) -> _Batch:
        """Fade in or out inside an event: Audio > Adjust Fades to Range on bar0..bar1."""
        return self.range_steps(bar0, bar1, "Audio", "Adjust Fades to Range")

    def events_at_steps(self, bt: _Batch, bar: float) -> _Batch:
        return bt.cmd("Edit", "Select None").at(bar).cmd("Edit", "Select Events under Cursor")

    def split_steps(self, bt: _Batch, bar: float) -> _Batch:
        return self.events_at_steps(bt, bar).cmd("Edit", "Split at Cursor")


def _failed_status(e: BaseException, batches_done: int) -> Optional[str]:
    """Journal status of an edit whose batches raised, or None when it is established that none of its steps
    ran. partial: some steps were dispatched; outcome_unknown: Cubase did not say how many."""
    if batches_done:
        return "partial"
    d = getattr(e, "details", None) or {}
    if d.get("not_sent"):
        return None
    bt = d.get("batch")
    if isinstance(bt, dict) and isinstance(bt.get("dispatched"), int):
        return "partial" if bt["dispatched"] > 0 else None
    return "outcome_unknown"


def _journal_failed(e: BaseException, batches_done: int, write: Any) -> None:
    """Record an edit that failed after it may have changed the project (write(status=..., error=...)), so a
    time-moving edit makes older voice reports stale even when its operation raised."""
    st = _failed_status(e, batches_done)
    if st is None:
        return
    try:
        write(status=st, error=str(e)[:300])
    except Exception:  # noqa: BLE001 - the journal must never hide the edit's own error
        logger.exception("journal entry of a failed edit")


def _unsure_fades(groups: List[int]) -> Dict[str, Any]:
    """Journal fields for fade groups whose batch opened an editor window (Cubase may have skipped them)."""
    return {"fades_unconfirmed": groups} if groups else {}


# What a finished edit means: Cubase does not report events back to scripts, so NeoCP knows that the key
# commands were pressed in order (dispatched), not that each edit took effect (verified).
EDIT_CONFIRMATION = ("dispatched: every key command was pressed in order; Cubase does not report the edits back, "
                     "check them by ear, with verify=True or with a render")


def _counts(t: "_OneTrack", done: int, fades: int, t0: float) -> Dict[str, Any]:
    d: Dict[str, Any] = {"done": done, "fades": fades, "seconds": round(time.monotonic() - t0, 2),
                         "batches": t.batches, "cubase_cycles": t.idles, "confirmation": EDIT_CONFIRMATION}
    if t.closed:
        d["editors_closed"] = t.closed
    if t.cleanup_problems:
        d["cleanup_problems"] = t.cleanup_problems
    if t.guard:
        d["lock_guard"] = {"existing_locks": t.existing_locks, "locks_cleared": t.locks_cleared,
                           # Cubase does not report locks: the final Unlock is known to be sent, not applied
                           "unlock_all": t.unlock, "unlock_verified": False}
        if t.locks_cleared:
            d["warning_locks"] = ("the project had locked events; unlock_locked_events=True cleared every lock of "
                                  "the project (Edit > History can undo it)")
    return d


def _apply_on_track(b: CubaseBridge, name: str, idx: int, ranges: List[Tuple[float, float]], operation: str,
                    beats_per_bar: int, fade_ms: float = 0.0, tool_name: str = "edit_range",
                    unlock_existing: bool = False) -> Dict[str, Any]:
    """Run one range operation on `name` only, once per (bar0, bar1) range, in the given order, under the lock
    guard (see _OneTrack), one batch per range. fade_ms > 0 smooths the edits: after delete_time a crossfade of
    fade_ms centred on the join; after delete a fade-out of fade_ms before the gap and a fade-in after it.
    Returns the counts of edits and fades done."""
    t0 = time.monotonic()
    cat, cmd = OPERATIONS[operation]
    tl = timeline(b, beats_per_bar)
    fade_bars = tl.bars_for(V.non_negative("fade_ms", fade_ms, MAX_FADE_MS) / 1000.0)
    done = fades = 0
    with _OneTrack(b, name, idx, guard=True, beats_per_bar=beats_per_bar, unlock_existing=unlock_existing) as t:
        for bar0, bar1 in ranges:
            groups: List[_Batch] = []
            if fade_bars > 0 and operation == "delete_time":
                groups = [t.crossfade_steps(bar0, fade_bars / 2)]
            elif fade_bars > 0 and operation == "delete":
                groups = [t.fade_steps(bar0 - fade_bars, bar0), t.fade_steps(bar1, bar1 + fade_bars)]
            def entry(_b0: float = bar0, _b1: float = bar1, _g: int = len(groups), **kw: Any) -> None:
                J.record(tool_name, name, "shorten_pauses" if tool_name == "shorten_pauses" else operation,
                         [_b0, _b1], seconds_removed=round(tl.seconds_for(_b1 - _b0), 3)
                         if operation == "delete_time" else None, fade_ms=fade_ms if _g else 0, **kw)
            before = t.batches
            try:
                unsure = t.run_groups(t.range_steps(bar0, bar1, cat, cmd), groups)
            except BaseException as e:
                _journal_failed(e, t.batches - before, entry)
                raise
            done += 1
            fades += len(groups)
            entry(**_unsure_fades(unsure))
    return _counts(t, done, fades, t0)


def _check_range(start: Any, end: Any, unit: str, file_offset_s: Any, beats_per_bar: Any) -> Tuple[float, float, float]:
    """A range argument as the range tools take it, checked without Cubase: finite, end after start, not
    before the project start (bar 1, or second 0 after file_offset_s)."""
    if unit not in ("seconds", "bars"):
        raise ValueError("unit must be seconds or bars")
    start, end = V.span("start", start, "end", end)
    V.beats_per_bar(beats_per_bar)
    off = V.finite("file_offset_s", file_offset_s)
    if unit == "bars" and start < 1.0:
        raise ValueError(f"start must be bar 1 or later (got {start:g})")
    if unit == "seconds" and start + off < 0:
        raise ValueError(f"start + file_offset_s is before the project start ({start + off:g} s)")
    return start, end, off


def _to_bars(b: CubaseBridge, start: float, end: float, unit: str, file_offset_s: float,
             beats_per_bar: int) -> Tuple[float, float]:
    """The range in bars (arguments checked again, see _check_range)."""
    start, end, file_offset_s = _check_range(start, end, unit, file_offset_s, beats_per_bar)
    if unit == "bars":
        return start, end
    tl = timeline(b, beats_per_bar)
    return tl.bar_at(start + file_offset_s), tl.bar_at(end + file_offset_s)


def _checked_time(b: CubaseBridge, bars: List[float], unit: str, beats_per_bar: int,
                  assume_constant_tempo: bool) -> Optional[Dict[str, Any]]:
    """Before an edit placed from seconds: Cubase must put these bars at the seconds the tempo model gives
    (see clients.timeline). Bars given by the caller need no conversion and no check, but no edit at all goes
    ahead while an earlier typed time may still move the cursor (require_unblocked)."""
    require_unblocked()
    if unit != "seconds":
        return None
    return require_timeline(b, timeline(b, beats_per_bar), bars, assume_constant_tempo)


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


LOCK_NOTE = ("Range edits refuse a project that already has locked events (unlock_locked_events=True clears "
             "every lock of the project on purpose instead): NeoCP cannot restore them")
TIME_NOTE = ("A range in seconds is checked against Cubase first (secondary time display = Seconds): a tempo "
             "track, signature changes or another meter refuse the edit; assume_constant_tempo=True skips the check "
             "when the display shows something else")


@tool
def edit_range(start: float, end: float, operation: str = "split", track: Optional[TrackRef] = None,
               unit: str = "seconds", file_offset_s: float = 0.0, dry_run: bool = True,
               beats_per_bar: int = 4, fade_ms: float = 20.0, unlock_locked_events: bool = False,
               assume_constant_tempo: bool = False) -> Dict[str, Any]:
    """Edit a time range of ONE track with Cubase's range commands. operation: split (cut events at both edges),
    delete (remove, leave a gap), delete_time (remove and move later events on this track left), insert_silence
    (move later events right by the range length), crop (keep only the range). start/end in seconds of project
    time (unit='seconds'; add file_offset_s to use file times) or bars (unit='bars').
    Only this track is touched: every event of the project is locked, this track's events are unlocked, the
    range command runs, then all events are unlocked again. The project must have no locked events before
    (Cubase cannot report which ones were locked, so they could not be restored): such a project is refused
    with nothing changed, unless unlock_locked_events=True (every lock of the project is cleared, on purpose).
    A range in seconds is first checked against Cubase (secondary time display set to Seconds): if a tempo
    track, a signature change or another meter puts the bars elsewhere, nothing is edited;
    assume_constant_tempo=True allows the edit when the display cannot be read in seconds.
    fade_ms (default 20, 0 = none): after delete_time a crossfade of that length centred on the join; after
    delete a fade-out before the gap and a fade-in after it. dry_run=True (default) only returns the plan."""
    if operation not in OPERATIONS:
        raise ValueError(f"operation must be one of {sorted(OPERATIONS)}")
    _check_range(start, end, unit, file_offset_s, beats_per_bar)
    V.non_negative("fade_ms", fade_ms, MAX_FADE_MS)
    b = bridge()
    _require_bars_format(b)
    name, idx = _source_track(b, track)
    bar0, bar1 = _to_bars(b, start, end, unit, file_offset_s, beats_per_bar)
    res: Dict[str, Any] = {"track": name, "operation": operation, "bars": [round(bar0, 4), round(bar1, 4)],
                           "fade_ms": fade_ms, "dry_run": dry_run}
    if dry_run:
        res["note"] = "plan only; call again with dry_run=False to edit"
        return res
    tc = _checked_time(b, [bar0, bar1], unit, beats_per_bar, assume_constant_tempo)
    if tc:
        res["timeline_check"] = tc
    res.update(_apply_on_track(b, name, idx, [(bar0, bar1)], operation, beats_per_bar, fade_ms,
                               unlock_existing=unlock_locked_events))
    res["undo"] = UNDO_NOTE
    if operation in J.SHIFTING:
        res["note"] = "time moved on this track: voice reports made before this edit are out of date"
    return res


FIT_TOLERANCE_S = 0.01


def _fit_bars(phrases: List[Dict[str, Any]]) -> Tuple[float, float]:
    """bar = a + k * t_s, fitted on phrases that carry both (the report keeps file time and bar). The bars were
    placed with one tempo, so every phrase must lie on the line: one that does not (a report made across a
    tempo change, or edited by hand) refuses the fit."""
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
    a = mb - k * mt
    worst = max(abs((a + k * t) - x) / k for t, x in pts)  # in seconds
    if worst > FIT_TOLERANCE_S:
        raise ValueError(f"the report's bars do not follow one tempo (a phrase is {worst * 1000:.0f} ms off the "
                         "line through the others): its positions cannot be trusted for cuts; make a new report")
    return a, k


def plan_pause_cuts(phrases: List[Dict[str, Any]], min_pause_s: float, keep_s: float,
                    max_cuts: Optional[int] = None) -> List[Dict[str, Any]]:
    """Pauses between phrases longer than min_pause_s, shortened to keep_s (half kept on each side).
    Longest first if max_cuts limits them; returned in time order."""
    min_pause_s = V.positive("min_pause_s", min_pause_s, 3600.0)
    keep_s = V.non_negative("keep_s", keep_s, 3600.0)
    if keep_s >= min_pause_s:
        raise ValueError(f"keep_s ({keep_s:g}) must be shorter than min_pause_s ({min_pause_s:g})")
    if max_cuts is not None:
        max_cuts = V.integer("max_cuts", max_cuts, 0, 10000)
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
                   beats_per_bar: int = 4, fade_ms: float = 20.0, ignore_stale: bool = False,
                   unlock_locked_events: bool = False, assume_constant_tempo: bool = False) -> Dict[str, Any]:
    """Shorten long pauses of a voice track using a voice report's phrase list: every pause longer than
    min_pause_s is cut down to keep_s (half kept after the phrase, half before the next one) with Delete Time on
    that track only (all other events are locked meanwhile, see edit_range, which also explains
    unlock_locked_events and assume_constant_tempo), from the last pause to the first so earlier positions stay
    valid, each join crossfaded over fade_ms (default 20, 0 = none). At most max_cuts (the longest).
    report: voice_report JSON made with Cubase connected and file_offset_s set (default: the newest). The report
    must come from the project open in Cubase and from this track (its provenance), and must not be older than
    an edit that moved time on the track (see edit_journal); the newest report without provenance (older NeoCP)
    must be named explicitly. ignore_stale=True skips these checks (e.g. after the edits were undone).
    Other tracks are not moved, so this is for a voice track that nothing else has to stay in sync with.
    dry_run=True (default) returns the plan with the total time saved. Try it on a copy of the track first."""
    plan_pause_cuts([], min_pause_s, keep_s, max_cuts)  # argument check before anything else
    V.non_negative("fade_ms", fade_ms, MAX_FADE_MS)
    V.beats_per_bar(beats_per_bar)
    path = Path(report) if report else _latest_report()
    data = json.loads(path.read_text(encoding="utf-8"))
    tname = track if isinstance(track, str) else None
    b = None
    if not dry_run or track is not None:
        b = bridge()
        tname = _source_track(b, track)[0] if (track is not None or not dry_run) else tname
    if not ignore_stale:
        why = J.report_problems(path, data, tname, explicit=report is not None, require_track=not dry_run)
        if why:
            raise ValueError("; ".join(why) + " (ignore_stale=True uses it anyway)")
        sh = J.stale_report(path, tname, data)
        if sh:
            raise ValueError(J.stale_error(f"the report {path.name}", sh))
    mapping = (data.get("provenance") or {}).get("mapping") or {}
    unverified_origin = mapping.get("kind") == "render" and mapping.get("verified") is not True
    phrases = (data.get("all_events") or {}).get("phrases") or []
    if len(phrases) < 2:
        raise ValueError(f"{path} has no phrase list (all_events.phrases): use a JSON saved by voice_report")
    a, k = _fit_bars(phrases)
    cuts = plan_pause_cuts(phrases, min_pause_s, keep_s, max_cuts)
    for i, c in enumerate(cuts, 1):
        c["n"] = i
        c["bars"] = [round(a + k * c["cut_from_s"], 4), round(a + k * c["cut_to_s"], 4)]
    res: Dict[str, Any] = {"report": str(path), "cuts": cuts, "count": len(cuts),
                           "removed_s": round(sum(c["removed_s"] for c in cuts), 1), "dry_run": dry_run}
    if dry_run or not cuts:
        res["note"] = "plan only; call again with dry_run=False (and track=...) to cut"
        return res
    if unverified_origin and not assume_constant_tempo:
        raise TimelineMismatch(
            "the report comes from a render whose start in project time could not be read from Cubase (secondary "
            "time display not in Seconds), so its positions rest on a constant tempo; nothing was changed. Set the "
            "secondary display to Seconds and make the report again, or pass assume_constant_tempo=True for a "
            "project with one tempo and one meter", {"report_mapping": mapping})
    name, idx = _source_track(b, track)
    ranges = [tuple(c["bars"]) for c in reversed(cuts)]
    res["track"] = name
    # the bars come from the report's tempo model (fitted: bar = a + k * file seconds, so project seconds =
    # (bar - 1) / k): Cubase must place every cut boundary at the same project seconds
    report_tl = Timeline(60.0 * beats_per_bar * k, beats_per_bar)
    res["timeline_check"] = require_timeline(b, report_tl, [x for r in ranges for x in r], assume_constant_tempo)
    res.update(_apply_on_track(b, name, idx, ranges, "delete_time", beats_per_bar, fade_ms, "shorten_pauses",
                               unlock_existing=unlock_locked_events))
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
        steps = int(round(V.finite("gain_db", gain_db, -60.0, MAX_EVENT_GAIN_DB)))
        d["gain_db"] = steps  # Increment/Decrement Event Volume move 1 dB per step
    return d


FADE_MODES = ("track", "exact")
SPOTS_PER_BATCH = 10


MAX_FADE_MS = 2000.0  # longest fade or crossfade a tool accepts
MIN_PIECE_MS = 40.0  # shortest piece whose middle is selected safely (see _prepare_spots)


def _known_cuts(name: str) -> List[float]:
    """Where earlier NeoCP edits of this track cut its events (edit journal, this project), in bars. Edits
    that moved time make older positions meaningless, so only cuts made after the last such edit count."""
    es = J.entries(name)
    last_shift = max((i for i, e in enumerate(es) if e.get("shifts_time")), default=-1)
    cuts = set()
    for e in es[last_shift + 1:]:
        if e.get("operation") in ("gain", "mute") and len(e.get("bars") or []) == 2:
            cuts.update(round(float(x), 4) for x in e["bars"])
    return sorted(cuts)


def _prepare_spots(spots: List[Dict[str, Any]], known_cuts: List[float], bpm: float, beats_per_bar: int,
                   min_piece_ms: float) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split each spot into the events it really covers and drop the ones that cannot be changed safely.

    A spot is changed by selecting the event under the cursor in its middle. When earlier edits cut the track
    inside the spot, the spot is several events: each one is cut again (a no-op where the cut exists, a new cut
    where it was undone) and changed from its own middle, so no part is missed and none is changed twice.
    A piece shorter than min_piece_ms is skipped and reported: its middle lies so close to the cuts that the
    selection could pick the event next to it (joins with crossfades overlap), and a change of the
    neighbouring event is the error this guards against. Returns (spots to apply, skipped spots)."""
    sec_per_bar = 60.0 / bpm * beats_per_bar
    eps = 0.0005 / sec_per_bar  # 0.5 ms
    ok: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for sp in spots:
        bar0, bar1 = sp["bars"]
        inner = [c for c in known_cuts if bar0 + eps < c < bar1 - eps]
        edges = [bar0] + inner + [bar1]
        parts = list(zip(edges, edges[1:]))
        short = min((b1 - b0) * sec_per_bar * 1000.0 for b0, b1 in parts)
        if short < min_piece_ms:
            d = dict(sp)
            d["duration_ms"] = round((bar1 - bar0) * sec_per_bar * 1000.0, 1)
            if inner:
                d["reason"] = (f"earlier cuts inside it ({len(inner)}) leave a part of {short:.0f} ms, shorter "
                               f"than min_piece_ms={min_piece_ms:g}: its middle cannot be selected without risking "
                               "the event next to it")
            else:
                d["reason"] = (f"the piece is {short:.0f} ms, shorter than min_piece_ms={min_piece_ms:g}: its "
                               "middle cannot be selected without risking the event next to it")
            skipped.append(d)
            continue
        d = dict(sp)
        if inner:
            d["recut"] = inner
            d["parts"] = [[round(a, 4), round(b_, 4)] for a, b_ in parts]
        ok.append(d)
    return ok, skipped


def _spot_steps(t: "_OneTrack", bt: _Batch, sp: Dict[str, Any]) -> _Batch:
    """Steps that cut one spot out and change it: split at the end, split at the start (and again at earlier
    cuts inside it, see _prepare_spots), then for each event of the spot move the cursor into its middle,
    select it and change it. Selecting with the cursor exactly on a cut picked the piece before it, so a piece
    is selected from its middle (seen live). The script waits until Cubase shows the cursor at each new
    position before the next command (a selection with the old position changed the wrong event)."""
    bar0, bar1 = sp["bars"]
    t.split_steps(bt, bar1)
    t.split_steps(bt, bar0)
    for c in sp.get("recut") or []:
        t.split_steps(bt, c)
    for a, b_ in sp.get("parts") or [[bar0, bar1]]:
        t.events_at_steps(bt, (a + b_) / 2)
        if sp["action"] == "mute":
            bt.cmd("Edit", "Mute Events")
        else:
            g = int(sp["gain_db"])
            bt.cmd("Audio", "Increment Event Volume" if g > 0 else "Decrement Event Volume", abs(g))
    return bt.cmd("Edit", "Select None")


def _apply_spots(b: CubaseBridge, name: str, idx: int, spots: List[Dict[str, Any]], fade_ms: float,
                 beats_per_bar: int, tool_name: str = "fix_spot", fade_mode: str = "track",
                 unlock_existing: bool = False) -> Dict[str, Any]:
    """Cut each spot out of the track's events (Split at Cursor on both edges, Select Tool, only this track's
    selected events are split) and change the middle event: Mute Events, or its event volume in 1 dB steps.
    Joins (fade_ms > 0):
    fade_mode='track' (fast): the spots run in batches of SPOTS_PER_BATCH, about 0.3 s each, then every join
    of the track gets Cubase's own crossfade in one command (Select All on Tracks, Audio > Crossfade: object
    selection, this track only; length = Cubase's default crossfade, fade_ms is not used). Joins that were
    there before get it too.
    fade_mode='exact': each cut gets a crossfade of fade_ms (a muted part a fade-out before it and a fade-in
    after it) with range commands under the lock guard, one batch per spot, about 1 s each."""
    if fade_mode not in FADE_MODES:
        raise ValueError(f"fade_mode must be one of {FADE_MODES}")
    t0 = time.monotonic()
    fade_bars = timeline(b, beats_per_bar).bars_for(V.non_negative("fade_ms", fade_ms, MAX_FADE_MS) / 1000.0)
    exact = fade_mode == "exact" and fade_bars > 0
    done = fades = 0
    with _OneTrack(b, name, idx, guard=exact, beats_per_bar=beats_per_bar, unlock_existing=unlock_existing) as t:
        if not exact:
            for i in range(0, len(spots), SPOTS_PER_BATCH):
                chunk = spots[i:i + SPOTS_PER_BATCH]
                bt = t.batch().cmd("Tool", "Select Tool")
                for sp in chunk:
                    _spot_steps(t, bt, sp)
                try:
                    t.run(bt)
                except BaseException as e:
                    _journal_failed(e, 0, lambda **kw: [J.record(tool_name, name, sp["action"], sp["bars"],
                                                                  gain_db=sp.get("gain_db"), fade_ms=0, **kw)
                                                         for sp in chunk])
                    raise
                for sp in chunk:
                    J.record(tool_name, name, sp["action"], sp["bars"], gain_db=sp.get("gain_db"),
                             fade_ms=0)
                done += len(chunk)
            if fade_bars > 0 and spots:
                t.run(t.batch().cmd("Tool", "Select Tool").cmd("Edit", "Select None")
                      .cmd("Edit", "Select All on Tracks").cmd("Audio", "Crossfade"))
                t.run(t.batch().cmd("Edit", "Select None"))
                fades = 1
                J.record(tool_name, name, "crossfade_all_joins", [min(s["bars"][0] for s in spots),
                                                                   max(s["bars"][1] for s in spots)])
        for sp in (spots if exact else []):
            bar0, bar1 = sp["bars"]
            bt = _spot_steps(t, t.batch().cmd("Tool", "Select Tool"), sp)
            faded = not (sp["action"] == "gain" and not sp["gain_db"])
            groups: List[_Batch] = []
            if faded:
                half = min(fade_bars, (bar1 - bar0) / 2)
                if sp["action"] == "mute":
                    groups = [t.fade_steps(bar0 - half, bar0), t.fade_steps(bar1, bar1 + half)]
                else:
                    groups = [t.crossfade_steps(bar0, half / 2), t.crossfade_steps(bar1, half / 2)]
            before = t.batches
            try:
                unsure = t.run_groups(bt, groups)
            except BaseException as e:
                _journal_failed(e, t.batches - before,
                                lambda **kw: J.record(tool_name, name, sp["action"], [bar0, bar1],
                                                      gain_db=sp.get("gain_db"), fade_ms=fade_ms if faded else 0,
                                                      **kw))
                raise
            done += 1
            fades += len(groups)
            J.record(tool_name, name, sp["action"], [bar0, bar1], gain_db=sp.get("gain_db"),
                     fade_ms=fade_ms if faded else 0, **_unsure_fades(unsure))
    # built after the context: its cleanup problems (found on exit) belong in the answer
    res = _counts(t, done, fades, t0)
    if fades and not exact:
        res["crossfades"] = "every join of the track, Cubase's default crossfade length"
    return res


@tool
def fix_spot(start: float, end: float, action: str = "gain", gain_db: float = -6.0,
             track: Optional[TrackRef] = None, unit: str = "seconds", file_offset_s: float = 0.0,
             fade_ms: float = 10.0, dry_run: bool = True, beats_per_bar: int = 4,
             fade_mode: str = "track", min_piece_ms: float = MIN_PIECE_MS, verify: bool = True,
             unlock_locked_events: bool = False, assume_constant_tempo: bool = False) -> Dict[str, Any]:
    """Spot fix of one short place on ONE track (a click, a bump, a cough, a too loud word), offline, without
    automation: the event is split at start and end and the middle piece is changed.
    action='gain': its event (clip) volume changes by gain_db, rounded to whole dB (Cubase steps of 1 dB,
    at most +6). action='mute': the piece is muted (Mute Events; the audio stays and can be unmuted).
    Only that piece changes. A piece shorter than min_piece_ms (default 40), or one that earlier cuts split
    into such parts, is not edited: the answer says skipped with the reason (widen the range instead).
    fade_ms (0 = none) smooths the cuts. fade_mode='track' (default, fast): every join of the track gets
    Cubase's default crossfade in one command (its length is Cubase's setting, not fade_ms; joins made before
    get it too). fade_mode='exact': crossfades of fade_ms (default 10) for a gain change, fade-out/fade-in
    around a muted piece, with range commands while every other event is locked, as in edit_range (slower).
    verify=True (default): a second around the spot is rendered with the insert plug-ins bypassed before and
    after the edit, and self_check compares the piece (expected: the change) and its neighbours (expected:
    no change); the render tracks are deleted. Adds about 15-20 s.
    start/end in seconds of project time (unit='seconds'; add file_offset_s to use file times) or bars.
    A range in seconds is checked against Cubase before the edit, and fade_mode='exact' refuses a project with
    locked events, as in edit_range (assume_constant_tempo, unlock_locked_events).
    dry_run=True (default) only returns the plan. The split, the change and each fade are Edit > Undo steps."""
    _check_range(start, end, unit, file_offset_s, beats_per_bar)
    V.non_negative("fade_ms", fade_ms, MAX_FADE_MS)
    V.non_negative("min_piece_ms", min_piece_ms, 10000.0)
    if fade_mode not in FADE_MODES:
        raise ValueError(f"fade_mode must be one of {FADE_MODES}")
    _spot_plan(1.0, 2.0, action, gain_db)  # action and gain_db, checked before Cubase is contacted
    b = bridge()
    _require_bars_format(b)
    name, idx = _source_track(b, track)
    bar0, bar1 = _to_bars(b, start, end, unit, file_offset_s, beats_per_bar)
    sp = _spot_plan(bar0, bar1, action, gain_db)
    if fade_mode not in FADE_MODES:
        raise ValueError(f"fade_mode must be one of {FADE_MODES}")
    tl = timeline(b, beats_per_bar)
    todo, skipped = _prepare_spots([sp], _known_cuts(name), tl.bpm, beats_per_bar, min_piece_ms)
    res: Dict[str, Any] = {"track": name, **sp, "fade_ms": fade_ms, "fade_mode": fade_mode, "dry_run": dry_run}
    if todo and todo[0].get("parts"):
        res["parts"] = todo[0]["parts"]
    warn = _stale_warning(name)
    if warn:
        res["warning"] = warn
    if skipped:
        res["skipped"] = True
        res["reason"] = skipped[0]["reason"]
        res["note"] = "nothing was edited"
        return res
    if dry_run:
        res["note"] = "plan only; call again with dry_run=False to edit"
        return res
    tc = _checked_time(b, [bar0, bar1], unit, beats_per_bar, assume_constant_tempo)
    if tc:
        res["timeline_check"] = tc
    win = tl.bars_for(1.0)  # one second around the spot, in bars
    check = {"bars": (max(1.0, bar0 - win), bar1 + win), "file_offset_s": file_offset_s if unit == "seconds" else 0.0}
    pre = None
    if verify:
        from .selfcheck import render_dry
        pre = render_dry(b, name, *check["bars"], tag="before", beats_per_bar=beats_per_bar)
    res.update(_apply_spots(b, name, idx, todo, fade_ms, beats_per_bar, fade_mode=fade_mode,
                            unlock_existing=unlock_locked_events))
    res["undo"] = UNDO_NOTE
    if verify:
        from .voice import _self_check
        res["self_check"] = _self_check(b, name, todo, check, pre, beats_per_bar)
    return res
