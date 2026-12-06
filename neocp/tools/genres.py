"""Drum patterns and genre references."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

from ..app import TrackRef, current_bridge, tool
from .compose import export_midi_file
from .listening import _last_listen, listen_to_cubase
from .mixing import _source_audio
from .notes import record_notes_to_track


@tool
def transcribe_drums(path: Optional[str] = None, start_bar: float = 1.0, bars: Optional[float] = None,
                     bpm: Optional[float] = None, grid: Optional[float] = 0.25, sensitivity: float = 1.0,
                     record_to_track: Optional[TrackRef] = None, record_start_bar: Optional[float] = None,
                     export_midi: bool = True, include_notes: bool = True) -> Dict[str, Any]:
    """Drum audio -> MIDI (GM map: kick 36, snare 38, closed hat 42, open hat 46). Source: an audio file,
    LISTEN to `bars` bars of the project, or the last capture. Returns a step grid per instrument, swing
    estimate, a MIDI file, and can record the pattern into a drum track (Groove Agent, a GM kit...).
    sensitivity > 1 detects quieter hits. Best on drum loops / drum stems (use Cubase stem separation first)."""
    from .. import drums as DR
    if path:
        from .. import audio as A
        data, sr = A.load_file(os.path.expanduser(path), 600)
        src, offset_bar = path, 1.0
    else:
        if bars:
            listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness"])
        data, sr, bpm_l, offset_bar, src = _source_audio(None)
        bpm = bpm or bpm_l
    if bpm is None and current_bridge() and current_bridge().connected:
        bpm = current_bridge().transport.get("tempo")
    if bpm is None:
        from .. import audio as A
        bpm = A.detect_tempo(A.to_float(data).mean(axis=1), sr).get("bpm") or 120.0
    res = DR.transcribe_drums(data, sr, float(bpm), grid, sensitivity)
    res["source"] = src
    if export_midi and res["notes"]:
        exp = export_midi_file.__wrapped__({"Drums": res["notes"]}, "drums_transcription.mid", float(bpm))
        res["midi_file"] = exp.get("path") if isinstance(exp, dict) else exp
    if record_to_track is not None and res["notes"]:
        r = record_notes_to_track.__wrapped__(record_to_track, res["notes"], record_start_bar or offset_bar)
        res["recorded"] = r if isinstance(r, dict) else json.loads(r)
    if not include_notes:
        res.pop("notes", None)
    return res


@tool
def check_mix_against_genre(genre: str, path: Optional[str] = None, start_bar: float = 1.0,
                            bars: Optional[float] = None) -> Dict[str, Any]:
    """Compare the mix with typical ranges of a genre (loudness, true peak, crest factor, spectral tilt,
    sub and air share) and get concrete suggestions. genre: edm, house, techno, trap, hiphop, pop, rock,
    metal, reggaeton, lofi, jazz, acoustic, classical, podcast, streaming. Source: file, LISTEN to `bars`
    bars, or the last capture."""
    from .. import audio as A
    from .. import genres as G
    if path:
        d, sr = A.load_file(os.path.expanduser(path), 600)
        rep = A.analyze(d, sr, ["loudness", "dynamics", "spectrum"])
    else:
        if bars:
            listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness", "dynamics", "spectrum"])
        if not _last_listen.get("report"):
            raise ValueError("give path or bars (listen first)")
        rep = _last_listen["report"]
        if "spectrum" not in rep or "dynamics" not in rep:
            rep = A.analyze(_last_listen["audio"], _last_listen["sr"], ["loudness", "dynamics", "spectrum"])
    out = G.check(rep, genre)
    out["genre_loudness_target"] = G.PROFILES[out["genre"]]["lufs"]
    return out


@tool
def list_genre_profiles() -> Dict[str, Any]:
    """Approximate mix/master reference ranges per genre used by check_mix_against_genre."""
    from .. import genres as G
    return G.PROFILES
