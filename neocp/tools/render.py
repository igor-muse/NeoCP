"""Render in Place of fragments and speech segment search."""
from __future__ import annotations

import os
import re
import shutil
import time
from typing import Any, Dict, List, Optional

from .. import validate as V
from ..bridge import CubaseError
from ..app import TrackRef, bridge, tool
from ..clients.directaccess import _mixer_tracks, _norm_title, _selected_channels
from ..clients.timeline import TimelineMismatch, check_timeline, timeline
from ..clients.transport import _pos_value, _same_position, _set_locators
from ..files import safe_part, unique_path
from ..outcome import Check, Cleanup, OperationError
from .common import _export_dir, _require_bars_format, _resolve_track, _select_exclusive, _sync_tracks


@tool
def find_speech_segments(path: Optional[str] = None, length_s: float = 20.0, project_dir: Optional[str] = None,
                         threshold_db: Optional[float] = None) -> Dict[str, Any]:
    """Scan a long voice recording (hours are fine: it is streamed) and pick representative fragments of
    length_s seconds: loudest, quietest, most sibilant and one with pauses (noise floor). Times are seconds
    from the start of the file. path defaults to the largest audio file in the project's Audio folder."""
    from .. import render as R
    if path:
        p = os.path.expanduser(path)
    else:
        files = R.audio_files(R.project_dir(project_dir) / "Audio")
        if not files:
            raise CubaseError("no audio files in the project's Audio folder; pass path")
        p = max(files, key=lambda k: files[k][0])
    return R.speech_segments(p, length_s=length_s, threshold_db=threshold_db)


RENDER_NOTE = ("Render in Place added the track '{made}' to the project; the file was copied, so it can be removed "
               "with remove_tracks after the user agrees (it is not removed automatically)")


def _restore_locators(b, saved: Dict[str, Any], beats_per_bar: int, cleanup: Cleanup) -> None:
    """Put left, right and cursor back, left/right in an order Cubase accepts (left may not pass right), and
    check each read-back; a locator that cannot be restored or verified is a cleanup problem."""
    left = _pos_value(saved.get("left"), beats_per_bar)
    cur_right = _pos_value(b.transport.get("right"), beats_per_bar)
    # moving left first past the current right would be refused: then right goes first
    order = ["left", "right"]
    if left and cur_right and left[0] == cur_right[0] and left[1] >= cur_right[1]:
        order = ["right", "left"]
    for k in order + ["cursor"]:
        if not saved.get(k):
            cleanup.problems.append(f"{k} locator: its position before the render was unknown, not restored")
            continue

        def put(k: str = k) -> None:
            b.request("time", locator=k, value=saved[k])
            # only a read-back that matches counts: one in another format cannot be compared, so not verified
            if not b.wait_for(lambda: _same_position(str(saved[k]), b.transport.get(k), beats_per_bar) is True,
                              1.5):
                raise CubaseError(f"Cubase shows {b.transport.get(k)!r}, not {saved[k]!r}")
        cleanup.run(f"restore the {k} locator", put)


def _render_of(track: str, src: str) -> bool:
    """Whether a new track is named as Cubase names a Render in Place of src: '<src> (R)', with a number when
    that name exists already."""
    return re.fullmatch(re.escape(_norm_title(src).strip()) + r" \(R\)(?:[ _]?\d+)?", _norm_title(track).strip(),
                        flags=re.IGNORECASE) is not None


def _file_of(stem: str, src: str) -> bool:
    """Whether a rendered file is named as Cubase names a render of src: the track name, then optionally
    '_<n>' and/or '-<n>' (seen live: 'Synth-08', 'Test A_01-02'). Unicode is kept (Cyrillic names work);
    characters Windows does not allow in file names may stand replaced by any one character."""
    name = _norm_title(src).strip()
    if not name:
        return False
    pat = "".join("." if ch in '\\/:*?"<>|' else re.escape(ch) for ch in name)
    return re.fullmatch(pat + r"(?:_\d+)?(?:-\d+)?", _norm_title(stem).strip(), flags=re.IGNORECASE) is not None


@tool
def render_range(start: float, end: float, unit: str = "seconds", track: Optional[TrackRef] = None,
                 file_offset_s: float = 0.0, project_dir: Optional[str] = None, analyze: bool = True,
                 timeout: float = 120.0, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Offline-render a fragment of a track through its whole channel (inserts, strip, EQ) with Cubase's
    Render in Place (current Render Settings), copy the result to the NeoCP export folder (a new, unique file
    per call) and analyse it.
    start/end are seconds (unit='seconds', converted with the project tempo and beats_per_bar; when the
    secondary time display shows Seconds, Cubase must place the bars at those seconds, else the render is
    refused) or bars (unit='bars'). file_offset_s: project time at which the recording starts, to use times from
    find_speech_segments. project_dir: folder of the open project (default: found from Cubase's settings; it
    must hold the open project's .cpr). Recommended Render Settings: Processing = Channel Settings, Source
    Events = Keep Source Events Unchanged (Mute Source Events mutes the source on every render).
    Only this track is rendered: 'Select in Loop' covers every visible track, so the track is selected
    exclusively and shown alone (Show Only Selected Tracks) while the range is made and rendered; the previous
    track visibility is then restored (Undo Visibility Change). Cubase does not report track visibility, so the
    isolation is checked afterwards: exactly one new track must appear, else an error lists what was added
    (nothing is deleted). The render file must be the only audio file that changed in the project's Audio
    folder, readable, and as long as the range. The Project window must have focus. Locators, cursor, track
    visibility and the edit tool are restored; restore problems are listed in cleanup_problems. The rendered
    "<track> (R)" track is left in the project on purpose (deleting tracks automatically is too risky); delete
    it when done. Keep it short (tens of seconds): rendering is faster than real time but not instant."""
    from .. import render as R
    from .editing import _check_range
    start, end, file_offset_s = _check_range(start, end, unit, file_offset_s, beats_per_bar)
    V.positive("timeout", timeout, 3600.0)
    b = bridge()
    _require_bars_format(b)
    _sync_tracks(b)
    if track is not None:
        idx = _resolve_track(b, track)
        src = next((c["name"] for c in b.bank_channels() if c["index"] == idx), None)
        if not src:
            raise CubaseError(f"track '{track}' is not in the track bank")
    else:
        sel = _selected_channels(b)
        if len(sel) != 1:
            raise CubaseError(f"pass track=... or select exactly one track (Cubase reports {sel} selected)")
        src = sel[0]
        idx = next((c["index"] for c in b.bank_channels() if _norm_title(c["name"]) == _norm_title(src)), -1)
    folder = R.project_dir(project_dir) / "Audio"
    tl = timeline(b, beats_per_bar)
    if unit == "seconds":
        bar0, bar1 = tl.bar_at(start + file_offset_s), tl.bar_at(end + file_offset_s)
    else:
        bar0, bar1 = float(start), float(end)
    expected_s = tl.seconds_for(bar1 - bar0)
    res: Dict[str, Any] = {"track": src, "bars": [round(bar0, 3), round(bar1, 3)]}
    # Where the file starts in the project: Cubase's own time of bar0 (secondary display in Seconds), not the
    # constant-tempo model, which earlier tempo changes would make wrong. Checked for bar ranges too.
    tc = check_timeline(b, tl, [bar0, bar1])
    if unit == "seconds" and tc["check"] == Check.REJECTED.value:
        raise TimelineMismatch(f"{tc['why']}; nothing was rendered"
                               + (f", but {tc['cursor_problem']}" if tc.get("cursor_problem") else "")
                               + ". Give the range in bars (unit='bars')", {"timeline_check": tc})
    res["timeline_check"] = tc
    # only seconds that Cubase put exactly on the bar establish where the file starts
    pts = {p["bar"]: p.get("cubase_s") for p in tc.get("points") or [] if p.get("verified")}
    s0, s1 = pts.get(round(bar0, 4)), pts.get(round(bar1, 4))
    if s0 is not None:
        origin = {"project_s": s0, "verified": True,
                  "source": "Cubase: the time typed into the Seconds display that lands on the first bar"}
        if s1 is not None and s1 > s0:
            expected_s = s1 - s0
    else:
        origin = {"project_s": tl.seconds_at(bar0), "verified": False,
                  "source": "constant tempo and meter (Cubase's time of the first bar could not be established)"}
        if unit == "seconds":
            tc["assumed"] = (f"bars {bar0:.3f}-{bar1:.3f} computed from the seconds at a constant tempo and "
                             "meter (not checked against Cubase); the file starts at that bar (origin)")
    # file second 0 is bar0 (exact); project_s is where that bar is in project time
    res["origin"] = {"bar": bar0, **origin, "bpm": tl.bpm, "beats_per_bar": beats_per_bar}
    # Render in Place renders every track inside the range and the range commands ignore the track selection
    # ('Select in Loop' covers every visible track), so the source is selected exclusively and shown alone.
    sel = _select_exclusive(b, src, idx)
    if [_norm_title(x) for x in sel] != [_norm_title(src)]:
        raise CubaseError(f"could not select only '{src}' (Cubase reports {sel} selected); nothing was rendered")
    saved = {k: b.transport.get(k) for k in ("left", "right", "cursor")}
    try:
        tracks_before: Optional[List[str]] = [c["title"] for c in _mixer_tracks(b)]
    except CubaseError:
        tracks_before = None
    before_files = R.audio_files(folder)
    t0 = time.time()
    hidden = False
    failure: Optional[BaseException] = None
    f = None
    try:
        _set_locators(b, bar0, bar1, beats_per_bar=beats_per_bar)
        b.command("Channel & Track Visibility", "ShowSelected")
        hidden = True
        time.sleep(0.3)
        b.command("Tool", "Range Tool")
        time.sleep(0.15)
        b.command("Edit", "Select None")
        time.sleep(0.15)
        b.command("Edit", "Select in Loop")
        time.sleep(0.3)
        b.command("Render in Place", "Render")
        f = R.wait_new_file(folder, before_files, t0, timeout=timeout, min_bytes=1024)
        if not f:
            raise CubaseError(f"no rendered file appeared in {folder}: make sure the Project window has focus "
                              "(click its track list once) and Render in Place settings don't ask questions")
        res["cubase_file"] = str(f)
        got_s = R.wait_readable(f)
        if abs(got_s - expected_s) > max(0.5, 0.05 * expected_s):
            raise CubaseError(f"the render is {got_s:.1f} s long, expected {expected_s:.1f} s: the range selection "
                              "did not follow the requested times (usually the Project window had no focus, or the "
                              "track has no audio there). Click the track list once and retry. A '(R)' track with "
                              f"the wrong render was added to the project ({f.name}).")
    except R.RenderFileError as e:
        failure = CubaseError(f"{e}; nothing was copied")
    except BaseException as e:  # noqa: BLE001 - raised again after the restore
        failure = e
    cleanup = Cleanup()
    # Cubase is busy while it renders and does not answer the script; wait until the new track shows up (or a
    # few seconds) before sending more commands
    if tracks_before is not None and (f is not None or failure is not None):
        deadline = time.monotonic() + (15.0 if f is not None else 3.0)
        while time.monotonic() < deadline:
            try:
                if len(_mixer_tracks(b)) > len(tracks_before):
                    break
            except CubaseError:
                pass
            time.sleep(0.5)
    if hidden:
        if not cleanup.run("restore the track visibility",
                           lambda: b.command("Channel & Track Visibility", "channelOrganizerUndo")):
            cleanup.problems.append("only the source track may still be shown: use Visibility > Undo (or Show All "
                                    "Channels/Tracks) in Cubase")
    cleanup.run("back to the Select Tool", lambda: b.command("Tool", "Select Tool"))
    _restore_locators(b, saved, beats_per_bar, cleanup)
    new: Optional[List[str]] = None
    if tracks_before is not None:
        try:
            rest = list(tracks_before)
            new = [t for t in (c["title"] for c in _mixer_tracks(b)) if not (t in rest and not rest.remove(t))]
        except CubaseError as e:
            cleanup.problems.append(f"the tracks after the render could not be read: {e}")
        cleanup.run("resync the track bank", lambda: _sync_tracks(b))
    if new:
        res["render_track"] = new[0] if len(new) == 1 else new
    if failure is not None:
        if new and isinstance(failure, CubaseError):
            failure.details.setdefault("render_track", res["render_track"])
        cleanup.attach(failure)
        raise failure
    # identity: Render in Place makes one track per rendered track, named after its source ('<source> (R)') and
    # writes a file named after it. Exactly one new track, named for the source, and a file named for it tie
    # the copied file to this source; anything less is not published (Cubase reports no visibility or render
    # source, so this is checked afterwards)
    made = {"render_track": new, "cubase_file": str(f)}
    if new is None:
        raise OperationError("the track list could not be read before or after the render, so NeoCP cannot tell "
                             "which track Cubase rendered; the file was not copied (it is in the project's Audio "
                             "folder)", cleanup.report(made))
    if len(new) != 1:
        raise OperationError(f"Cubase added {len(new)} tracks ({new}) instead of one: other tracks were inside the "
                             "range, so the render is not this track alone; nothing was copied or deleted",
                             cleanup.report(made))
    if not _render_of(new[0], src):
        raise OperationError(f"the new track '{new[0]}' is not named as a render of '{src}' ('{src.strip()} (R)'): "
                             "it may be another track's render; nothing was copied or deleted",
                             cleanup.report(made))
    if not _file_of(f.stem, src):
        raise OperationError(f"the rendered file '{f.name}' is not named after '{src}': it may not be this "
                             "track's render; nothing was copied or deleted", cleanup.report(made))
    res["isolation"] = f"verified: Cubase added exactly one track ('{new[0]}'), the render of '{src.strip()}'"
    dest = unique_path(_export_dir(), f"render_{safe_part(src, 'track')}_{start:g}-{end:g}"
                                      f"{'s' if unit == 'seconds' else 'bars'}", f.suffix)
    shutil.copyfile(f, dest)
    res["file"] = str(dest)
    cleanup.report(res)
    res["note"] = RENDER_NOTE.format(made=res.get("render_track") or f"{src.strip()} (R)")
    if analyze:
        from .. import audio as A
        res["analysis"] = A.analyze_file(res["file"], ["loudness", "dynamics", "spectrum"], -16.0)
        # the whole file's sample peak (the shared meter reads every sample; dynamics covers an excerpt only)
        peak = (res["analysis"].get("loudness") or {}).get("sample_peak_dbfs")
        if peak is None or peak < -80:
            res["warning"] = ("the render is silent: the source events in this range are probably muted. With "
                              "Render Settings > Source Events = 'Mute Source Events' every render mutes them; "
                              "use 'Keep Source Events Unchanged' and unmute the source")
    return res
