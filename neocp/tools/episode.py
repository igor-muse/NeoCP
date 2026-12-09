"""Episode export: a render of the voice track (or a file) written as WAV/FLAC/MP3 with tags and chapters."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..app import TrackRef, tool
from .common import _export_dir
from .voice import _remove_render, _render_for_analysis


@tool
def export_episode(output: str, path: Optional[str] = None, track: Optional[TrackRef] = None,
                   start: Optional[float] = None, end: Optional[float] = None, file_offset_s: float = 0.0,
                   channels: Optional[int] = None, target_lufs: Optional[float] = None, gain_db: float = 0.0,
                   bit_depth: int = 24, mp3_kbps: int = 128, title: Optional[str] = None,
                   artist: Optional[str] = None, album: Optional[str] = None, date: Optional[str] = None,
                   comment: Optional[str] = None, genre: Optional[str] = None,
                   chapters: Optional[List[Dict[str, Any]]] = None, true_peak_max: float = -1.0,
                   timeout: Optional[float] = None, remove_render: bool = False, overwrite: bool = False,
                   clip: str = "refuse") -> Dict[str, Any]:
    """Export an episode file. output: file name or path ending in .wav, .flac or .mp3 (a bare name goes to the
    NeoCP export folder, NEOCP_EXPORT_DIR, default Documents/NeoCP).
    Source: an audio file (path; start/end in its seconds, whole file if omitted) or a Render in Place of
    `track` between start and end (project seconds; file_offset_s as in render_range). The render is the track
    with its inserts and fader (Render Settings: Channel Settings), not the master bus; it adds a '(R)' track
    that is not deleted automatically unless remove_render=True (then it is deleted once the file is written).
    channels: 1 (mono, average of both sides), 2 (stereo) or None (as the source).
    Level: target_lufs brings the measured integrated loudness to that value, or gain_db adds a fixed gain;
    nothing else is processed (no limiter, no resampling: the project sample rate is kept). The resulting true
    peak is reported, with a warning above true_peak_max. bit_depth 16/24 (WAV/FLAC; 32 = float WAV),
    mp3_kbps for MP3 (constant bitrate, nearest the encoder offers).
    Tags: title, artist, album, date, comment, genre. chapters: [{"start_s": seconds from the start of the
    episode, "title": "..."}]; written as ID3 chapters into an MP3 and always as a '<name>.chapters.txt'
    (HH:MM:SS title, the format podcast hosts take).
    An existing output (or its chapters file) is refused unless overwrite=True; the source is never overwritten.
    The file is written under a temporary name and moved into place complete. clip='refuse' (default) refuses a
    gain that would clip a 16/24-bit or MP3 file; clip='clip' clips on purpose (clipped_frames reported).
    result holds the loudness and peaks measured in the written file (result_estimate: source plus gain)."""
    from .. import export as E
    out = Path(os.path.expanduser(output))
    if not out.is_absolute() and out.parent == Path("."):
        out = _export_dir() / out
    if out.suffix.lower() not in E.FORMATS:
        raise ValueError(f"output must end with one of {sorted(E.FORMATS)}")
    if clip not in E.CLIP_POLICIES:
        raise ValueError(f"clip must be one of {E.CLIP_POLICIES}")
    if not overwrite and out.exists():  # checked before a render is made for nothing
        raise ValueError(f"{out} exists already: choose another name or pass overwrite=True")
    if path:
        src = os.path.expanduser(path)
        s0, e0 = float(start or 0.0), end
        rendered = None
    else:
        if start is None or end is None:
            raise ValueError("give path, or track with start and end")
        r = _render_for_analysis(track, start, end, "seconds", file_offset_s,
                                 timeout=timeout or max(180.0, (end - start) / 3))
        src, s0, e0 = r["file"], 0.0, None
        rendered = {k: r.get(k) for k in ("track", "render_track", "file", "note")}
    tags = {"title": title, "artist": artist, "album": album, "date": date, "comment": comment, "genre": genre}
    res = E.export(src, str(out), start_s=s0, end_s=e0, channels=channels, target_lufs=target_lufs,
                   gain_db=gain_db, bit_depth=bit_depth, mp3_kbps=mp3_kbps, tags=tags, chapters=chapters,
                   true_peak_max=true_peak_max, overwrite=overwrite, clip=clip)
    res["source_file"] = src
    if rendered:
        res["rendered"] = rendered
        if remove_render:
            _remove_render(r, rendered)
    return res
