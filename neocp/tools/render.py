"""Render in Place of fragments and speech segment search."""
from __future__ import annotations

import os
import re
import time
from typing import Any, Dict, Optional

from ..bridge import CubaseError
from ..app import TrackRef, bridge, tool
from ..clients.directaccess import _mixer_tracks, _norm_title, _selected_channels
from ..clients.transport import _set_locators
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


@tool
def render_range(start: float, end: float, unit: str = "seconds", track: Optional[TrackRef] = None,
                 file_offset_s: float = 0.0, project_dir: Optional[str] = None, analyze: bool = True,
                 timeout: float = 120.0, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Offline-render a fragment of a track through its whole channel (inserts, strip, EQ) with Cubase's
    Render in Place (current Render Settings), copy the result to the NeoCP export folder and analyse it.
    start/end are seconds (unit='seconds', converted with the project tempo and beats_per_bar) or bars
    (unit='bars'). file_offset_s: project time at which the recording starts, to use times from
    find_speech_segments. Recommended Render Settings: Processing = Channel Settings, Source Events = Keep
    Source Events Unchanged (Mute Source Events mutes the source on every render). Only this track is rendered:
    'Select in Loop' covers every visible track, so the track is selected exclusively and shown alone
    (Show Only Selected Tracks) while the range is made and rendered; the previous track visibility is then
    restored (Undo Visibility Change). The render is checked by its file length; the Project window must have
    focus. Locators, cursor, track visibility and the edit tool are restored. The rendered "<track> (R)" track is left
    in the project on purpose (deleting tracks automatically is too risky); delete it when done. Keep it short (tens of seconds): rendering is faster than real time but not instant."""
    from .. import render as R
    b = bridge()
    if end <= start:
        raise ValueError("end must be after start")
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
    # Render in Place renders every track inside the range and the range commands ignore the track selection
    # ('Select in Loop' covers every visible track), so the source is selected exclusively and shown alone.
    sel = _select_exclusive(b, src, idx)
    if [_norm_title(x) for x in sel] != [_norm_title(src)]:
        raise CubaseError(f"could not select only '{src}' (Cubase reports {sel} selected); nothing was rendered")
    folder = R.project_dir(project_dir) / "Audio"
    if unit == "seconds":
        bpm = float(b.transport.get("tempo") or 120.0)
        to_bar = lambda sec: 1 + (sec + file_offset_s) * bpm / 60.0 / beats_per_bar  # noqa: E731
        bar0, bar1 = to_bar(start), to_bar(end)
    elif unit == "bars":
        bar0, bar1 = float(start), float(end)
    else:
        raise ValueError("unit must be seconds or bars")
    bpm = float(b.transport.get("tempo") or 120.0)
    expected_s = (bar1 - bar0) * beats_per_bar * 60.0 / bpm
    saved = {k: b.transport.get(k) for k in ("left", "right", "cursor")}
    try:
        tracks_before = [c["title"] for c in _mixer_tracks(b)]
    except CubaseError:
        tracks_before = None
    before_files = R.audio_files(folder)
    t0 = time.time()
    res: Dict[str, Any] = {"track": src, "bars": [round(bar0, 3), round(bar1, 3)]}
    hidden = False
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
        got_s = R.duration_s(f)
        # Cubase writes the samples first and the WAV header's length when it closes the file: a finished-looking
        # file can still read as 0 s for a moment. Wait for the header before judging the length.
        deadline = time.monotonic() + 15.0
        while (got_s is None or got_s < 0.05) and time.monotonic() < deadline:
            time.sleep(0.5)
            got_s = R.duration_s(f)
        if got_s is not None and abs(got_s - expected_s) > max(0.5, 0.05 * expected_s):
            raise CubaseError(f"the render is {got_s:.1f} s long, expected {expected_s:.1f} s: the range selection "
                              "did not follow the requested times (usually the Project window had no focus, or the "
                              "track has no audio there). Click the track list once and retry. A '(R)' track with "
                              f"the wrong render was added to the project ({f.name}).")
        dest = _export_dir() / f"render_{re.sub(r'[^A-Za-z0-9_-]+', '_', src.strip()) or 'track'}_" \
                               f"{start:g}-{end:g}{'s' if unit == 'seconds' else 'bars'}{f.suffix}"
        import shutil
        shutil.copyfile(f, dest)
        res["file"] = str(dest)
    finally:
        # Cubase is busy while it renders and does not answer the script; wait until the new track shows up
        # (or a few seconds) before sending more commands, and never let the clean-up hide the result.
        if tracks_before is not None:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    if len(_mixer_tracks(b)) > len(tracks_before):
                        break
                except CubaseError:
                    pass
                time.sleep(0.5)
        if hidden:
            try:
                b.command("Channel & Track Visibility", "channelOrganizerUndo")
            except CubaseError:
                res["warning_visibility"] = ("only the source track may still be shown: use Visibility > Undo "
                                             "(or Show All Channels/Tracks) in Cubase")
        try:
            b.command("Tool", "Select Tool")
        except CubaseError:
            pass
        for k, loc in (("left", "left"), ("right", "right"), ("cursor", "cursor")):
            if saved.get(k):
                try:
                    b.request("time", locator=loc, value=saved[k])
                except Exception:  # noqa: BLE001
                    pass
    if tracks_before is not None:
        try:
            rest = list(tracks_before)
            new = [t for t in (c["title"] for c in _mixer_tracks(b)) if not (t in rest and not rest.remove(t))]
            if new:
                res["render_track"] = new[0] if len(new) == 1 else new
            if len(new) > 1:
                res["warning_tracks"] = (f"Cubase added {len(new)} tracks ({new}) instead of one: more than one "
                                         "track was inside the range. Nothing was deleted")
        except CubaseError:
            pass
        _sync_tracks(b)
    if res.get("file"):
        made = res.get("render_track") or f"{src.strip()} (R)"
        res["note"] = (f"Render in Place added the track '{made}' to the project; the file was copied, so it can "
                       "be removed with remove_tracks after the user agrees (it is not removed automatically)")
    if analyze and res.get("file"):
        from .. import audio as A
        data, sr = A.load_file(res["file"], 600)
        res["analysis"] = A.analyze(data, sr, ["loudness", "dynamics", "spectrum"], target_lufs=-16.0)
        peak = (res["analysis"].get("dynamics") or {}).get("peak_dbfs")
        if peak is not None and peak < -80:
            res["warning"] = ("the render is silent: the source events in this range are probably muted. With "
                              "Render Settings > Source Events = 'Mute Source Events' every render mutes them; "
                              "use 'Keep Source Events Unchanged' and unmute the source")
    return res
