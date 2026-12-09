"""Music generation tools (chords, melodies, drums...)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import music as M
from .. import validate as V
from ..bridge import CubaseError
from ..app import bridge, tool
from .common import _export_dir


def _notes_result(notes: List[Dict], **meta) -> Dict[str, Any]:
    end = max((n["start"] + n["duration"] for n in notes), default=0)
    return {**meta, "length_beats": round(end, 3), "count": len(notes), "notes": notes}


@tool
def music_theory(key: str = "C major", chord: Optional[str] = None, octave: int = 4) -> Dict[str, Any]:
    """Scale notes of a key (e.g. 'A minor', 'D dorian', 'F# harmonic_minor') and diatonic triads/7ths;
    optionally decode a chord symbol."""
    root, scale = M.parse_key(key)
    notes = M.scale_notes(key, octave)
    out: Dict[str, Any] = {"key": key, "scale": scale, "notes": [M.midi_to_note(n) for n in notes], "midi": notes,
                           "available_scales": sorted(M.SCALES)}
    if len(M.SCALES[scale]) == 7:
        nums = ["I", "II", "III", "IV", "V", "VI", "VII"]
        triads = []
        for i in range(7):
            sc = M.SCALES[scale]
            t = [sc[i], sc[(i + 2) % 7] + (12 if (i + 2) >= 7 else 0), sc[(i + 4) % 7] + (12 if (i + 4) >= 7 else 0)]
            third, fifth = t[1] - t[0], t[2] - t[0]
            q = "" if (third, fifth) == (4, 7) else "m" if (third, fifth) == (3, 7) else "dim" if (third, fifth) == (3, 6) else "aug"
            name = M.NOTE_NAMES[(root + sc[i]) % 12] + q
            rn = nums[i] if q in ("", "aug") else nums[i].lower()
            triads.append({"degree": rn + ("o" if q == "dim" else "+" if q == "aug" else ""), "chord": name})
        out["diatonic_chords"] = triads
    if chord:
        ch = M.parse_chord(chord, octave)
        out["chord"] = {"symbol": chord, "notes": [M.midi_to_note(n) for n in ch], "midi": ch}
    return out


@tool
def generate_chord_progression(chords: List[str], key: Optional[str] = None, beats_per_chord: float = 4.0,
                               octave: int = 4, rhythm: str = "sustain", velocity: int = 90,
                               add_bass: bool = False, voice_leading: bool = True) -> Dict[str, Any]:
    """Notes for a chord progression. chords: symbols ['Am','F','C','G'] or roman numerals ['vi','IV','I','V']
    with key. rhythm: sustain | quarters | eighths | offbeat | charleston | pop."""
    notes = M.chord_progression(chords, key, beats_per_chord, octave, velocity,
                                "voice_lead" if voice_leading else "root", rhythm, add_bass)
    return _notes_result(notes, chords=chords)


def generate_drum_pattern(style: str = "rock", bars: int = 2, swing: float = 0.0, humanize: float = 0.0,
                          fill: bool = False, velocity: int = 100, custom_grid: Optional[Dict[str, str]] = None,
                          seed: Optional[int] = None) -> Dict[str, Any]:
    notes = M.drum_pattern(style, bars, swing, velocity, humanize, fill, custom_grid, seed)
    return _notes_result(notes, style=style, drum_map={k: v for k, v in M.DRUMS.items()})


generate_drum_pattern.__doc__ = (
    "GM drum pattern (16 steps/bar). style: " + ", ".join(sorted(M.DRUM_STYLES)) +
    '. custom_grid example: {"kick":"X...X...X...X...","snare":"....X.......X...","closed_hat":"x.x.x.x.x.x.x.x."}'
    " (X accent, x hit, o ghost). Instruments: " + ", ".join(M.DRUMS))


generate_drum_pattern = tool(generate_drum_pattern)


@tool
def generate_bassline(chords: List[str], key: Optional[str] = None, style: str = "root_fifth",
                      beats_per_chord: float = 4.0, octave: int = 2, velocity: int = 100,
                      seed: Optional[int] = None) -> Dict[str, Any]:
    """Bass line following chords. style: root | root_fifth | octave | eighths | syncopated | walking | arp."""
    return _notes_result(M.bassline(chords, key, beats_per_chord, style, octave, velocity, seed), style=style)


@tool
def generate_arpeggio(chords: List[str], key: Optional[str] = None, pattern: str = "up", rate: float = 0.25,
                      beats_per_chord: float = 4.0, octave: int = 4, octaves: int = 2, gate: float = 0.8,
                      velocity: int = 90, seed: Optional[int] = None) -> Dict[str, Any]:
    """Arpeggiate chords. pattern: up | down | updown | random | converge. rate in beats (0.25 = 1/16)."""
    return _notes_result(M.arpeggio(chords, key, beats_per_chord, pattern, rate, octave, octaves, gate, velocity, seed))


@tool
def generate_melody(key: str = "C major", bars: int = 4, chords: Optional[List[str]] = None,
                    beats_per_chord: float = 4.0, octave: int = 5, density: float = 0.65,
                    contour: str = "arch", velocity: int = 95, seed: Optional[int] = None) -> Dict[str, Any]:
    """Scale-aware melody; strong beats land on chord tones when chords are given. contour: arch | rising |
    falling | wave | random. Change seed for variations."""
    return _notes_result(M.melody(key, bars, octave, density, chords, beats_per_chord, contour, velocity, seed))


@tool
def transform_notes(notes: List[Dict[str, Any]], transpose: int = 0, shift_beats: float = 0.0,
                    quantize_grid: Optional[float] = None, quantize_strength: float = 1.0,
                    humanize_timing: float = 0.0, humanize_velocity: int = 0,
                    velocity_scale: float = 1.0, seed: Optional[int] = None, strum_beats: float = 0.0,
                    strum_direction: str = "down", stretch_factor: float = 1.0) -> Dict[str, Any]:
    """Transform a note list: transpose, shift, quantize (grid in beats), humanize, scale velocities,
    strum chords (strum_beats per note, direction down|up|alternate – like Cubase 16 Strum) and stretch
    timing (stretch_factor 2 = half time, 0.5 = double time – like Cubase 16 Stretch Selection)."""
    V.finite("velocity_scale", velocity_scale, 0.01, 8.0)
    n = M.normalize_notes(notes)
    if stretch_factor != 1.0:  # 0 or a negative factor is an error, never "no stretch"
        n = M.stretch(n, stretch_factor)
    if strum_beats:
        n = M.strum(n, strum_beats, strum_direction)
    if transpose:
        n = M.transpose(n, transpose)
    if shift_beats:
        n = M.shift(n, shift_beats)
    if quantize_grid is not None:
        n = M.quantize(n, quantize_grid, quantize_strength)
    if humanize_timing or humanize_velocity:
        n = M.humanize(n, humanize_timing, humanize_velocity, seed)
    if velocity_scale != 1.0:
        n = [{**x, "velocity": int(max(1, min(127, x["velocity"] * velocity_scale)))} for x in n]
    return _notes_result(n)


@tool
def export_midi_file(tracks: Dict[str, List[Dict[str, Any]]], filename: str = "neocp.mid",
                     tempo: Optional[float] = None, time_signature: str = "4/4") -> Dict[str, Any]:
    """Write a multi-track MIDI file, e.g. {"Drums": [...], "Bass": [...]} (tracks starting with 'drum' use
    channel 10). Saved to ~/Documents/NeoCP (or NEOCP_EXPORT_DIR). Drag it into Cubase or use
    project_action('import_midi')."""
    if tempo is None:
        try:
            tempo = float(bridge().transport.get("tempo") or 120)
        except CubaseError:
            tempo = 120.0
    num, den = (int(x) for x in time_signature.split("/"))
    path = _export_dir() / Path(filename).name
    if path.suffix.lower() not in (".mid", ".midi"):
        path = path.with_suffix(".mid")
    M.write_midi_file(str(path), tracks, tempo, (num, den))
    return {"path": str(path), "tracks": {k: len(v) for k, v in tracks.items()}, "tempo": tempo}
