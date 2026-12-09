"""Audio, polyphonic and drum transcription."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

from ..app import TrackRef, current_bridge, tool
from .compose import export_midi_file
from .listening import listen_to_cubase
from .mixing import _source_audio
from .notes import _record_part


@tool
def transcribe_audio(path: Optional[str] = None, seconds: float = 8.0, device: Optional[str] = None,
                     bpm: Optional[float] = None, quantize: float = 0.25,
                     record_to_track: Optional[TrackRef] = None, start_bar: float = 1.0) -> Dict[str, Any]:
    """Turn a monophonic melody into notes: from an audio file, or by LISTENING to a microphone/input for
    `seconds` (hum, sing, whistle or play). Notes are in beats at the project tempo; optionally record them
    straight into a MIDI/instrument track (record_to_track)."""
    from .. import audio as A
    if bpm is None and current_bridge() and current_bridge().connected:
        bpm = current_bridge().transport.get("tempo")
    bpm = float(bpm or 120.0)
    if path:
        data, sr = A.load_file(os.path.expanduser(path), 300)
        src = path
    else:
        from .. import capture
        data, sr, cap = capture.record(min(seconds, 60.0), device, purpose="input")
        src = f"input '{cap['name']}'"
        if not cap["reliable"]:
            src += f" (dropped samples in {cap['overflows']} blocks: timing may be off)"
    mono = A.to_float(data).mean(axis=1)
    notes = A.transcribe_melody(mono, sr, bpm, quantize=quantize or None)
    if notes:
        first = notes[0]["start"]
        for n in notes:
            n["start"] = round(n["start"] - first, 4)
    res: Dict[str, Any] = {"source": src, "bpm": bpm, "count": len(notes), "notes": notes}
    if notes:
        res["key_guess"] = A.detect_key(A.chromagram(mono, sr))["key"]
    if record_to_track is not None and notes:
        res["recorded"] = _record_part(record_to_track, notes, start_bar, 1.0)
    return res


@tool
def transcribe_polyphonic(path: Optional[str] = None, start_bar: float = 1.0, bars: Optional[float] = None,
                          bpm: Optional[float] = None, quantize: Optional[float] = 0.25, threshold: float = 0.12,
                          max_polyphony: int = 6, bass_max_note: str = "E3",
                          record_to_tracks: Optional[Dict[str, TrackRef]] = None, record_start_bar: Optional[float] = None,
                          export_midi: bool = True, include_notes: bool = True) -> Dict[str, Any]:
    """Transcribe POLYPHONIC audio (chords, bass, melody together) into MIDI notes, split into parts
    bass / chords / melody, with chord names per half bar.
    Source: an audio file (path), or LISTEN to `bars` bars of the Cubase project from start_bar, or the last
    capture. Then optionally export a MIDI file (one track per part) and/or record parts straight into
    Cubase tracks: record_to_tracks={"bass": "Bass", "chords": "Keys", "melody": "Lead"} (or "all": track).
    threshold: lower = more notes (0.06-0.25). Works best on clean material (piano, guitar, pads, synths);
    loud drums reduce accuracy. Notes are in beats at bpm (project tempo by default)."""
    from .. import music as Mu
    from .. import transcribe as T
    offset_bar = start_bar
    if path:
        from .. import audio as A
        data, sr = A.load_file(os.path.expanduser(path), 600)
        src = path
        offset_bar = 1.0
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
    res = T.transcribe(data, sr, float(bpm), quantize, threshold, max_polyphony,
                       bass_max=Mu.note_to_midi(bass_max_note))
    res["source"] = src
    res["source_start_bar"] = offset_bar
    for c in res["chords"]:
        c["bar"] = round(offset_bar + c["beat"] / 4.0, 2)
    parts = res.get("parts", {})
    if export_midi and res["notes"]:
        tracks = {k.capitalize(): v for k, v in parts.items() if v} or {"Transcription": res["notes"]}
        exp = export_midi_file.__wrapped__(tracks, "transcription.mid", float(bpm))
        res["midi_file"] = exp.get("path") if isinstance(exp, dict) else exp
    if record_to_tracks:
        rec = {}
        at = record_start_bar or offset_bar
        for part, trk in record_to_tracks.items():
            notes = res["notes"] if part == "all" else parts.get(part, [])
            if notes:
                rec[part] = _record_part(trk, notes, at, 1.0)
                if rec[part].get("outcome") != "completed":
                    break
        res["recorded"] = rec
    if not include_notes:
        res.pop("notes", None)
        res.pop("parts", None)
    return res
