"""End-to-end song production."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .. import music as M
from ..app import TrackRef, bridge, tool
from .compose import export_midi_file
from .listening import listen_to_cubase
from .notes import _record_part
from .plugins import create_instrument_track
from .transport import set_loop_range, set_tempo


GENRE_PRESETS: Dict[str, Dict[str, Any]] = {
    "pop":       {"tempo": 112, "drums": "pop", "bass": "root_fifth", "chords": "pop", "prog_major": ["I", "V", "vi", "IV"], "prog_minor": ["i", "VI", "III", "VII"]},
    "house":     {"tempo": 124, "drums": "house", "bass": "octave", "chords": "offbeat", "prog_major": ["vi", "IV", "I", "V"], "prog_minor": ["i", "VII", "VI", "VII"]},
    "techno":    {"tempo": 130, "drums": "techno", "bass": "eighths", "chords": "offbeat", "prog_major": ["I", "bVII", "I", "bVII"], "prog_minor": ["i", "i", "VI", "VII"]},
    "trap":      {"tempo": 140, "drums": "trap", "bass": "root", "chords": "sustain", "prog_major": ["vi", "IV", "I", "V"], "prog_minor": ["i", "VI", "VII", "v"]},
    "hiphop":    {"tempo": 90, "drums": "boom_bap", "bass": "syncopated", "chords": "sustain", "prog_major": ["ii7", "V7", "Imaj7", "vi7"], "prog_minor": ["i7", "iv7", "VI", "v7"]},
    "lofi":      {"tempo": 82, "drums": "boom_bap", "bass": "walking", "chords": "charleston", "prog_major": ["ii7", "V7", "Imaj7", "vi7"], "prog_minor": ["i7", "iv7", "VII", "III"]},
    "rock":      {"tempo": 120, "drums": "rock", "bass": "eighths", "chords": "eighths", "prog_major": ["I", "IV", "V", "IV"], "prog_minor": ["i", "VII", "VI", "VII"]},
    "reggaeton": {"tempo": 95, "drums": "reggaeton", "bass": "syncopated", "chords": "offbeat", "prog_major": ["vi", "IV", "I", "V"], "prog_minor": ["i", "VI", "III", "VII"]},
    "funk":      {"tempo": 105, "drums": "funk", "bass": "syncopated", "chords": "offbeat", "prog_major": ["I7", "IV7", "I7", "V7"], "prog_minor": ["i7", "iv7", "i7", "v7"]},
    "dnb":       {"tempo": 174, "drums": "dnb", "bass": "root", "chords": "sustain", "prog_major": ["vi", "IV", "I", "V"], "prog_minor": ["i", "VI", "III", "VII"]},
    "disco":     {"tempo": 118, "drums": "disco", "bass": "octave", "chords": "offbeat", "prog_major": ["ii7", "V7", "Imaj7", "vi7"], "prog_minor": ["i7", "iv7", "VII", "III"]},
    "afrobeat":  {"tempo": 108, "drums": "afrobeat", "bass": "syncopated", "chords": "offbeat", "prog_major": ["I", "IV", "vi", "V"], "prog_minor": ["i", "iv", "VII", "III"]},
}


DEFAULT_INSTRUMENTS = {"drums": "Groove Agent", "bass": "Retrologue", "chords": "HALion Sonic", "melody": "Retrologue"}


def produce_song(genre: str = "pop", key: str = "A minor", bars: int = 8, tempo: Optional[float] = None,
                 progression: Optional[List[str]] = None, parts: Optional[List[str]] = None,
                 tracks: Optional[Dict[str, TrackRef]] = None, instruments: Optional[Dict[str, str]] = None,
                 create_tracks: bool = True, start_bar: float = 1.0, speed: float = 2.0, seed: Optional[int] = None,
                 listen_after: bool = True) -> Dict[str, Any]:
    g = genre.lower()
    if g not in GENRE_PRESETS:
        raise ValueError(f"genre must be one of {', '.join(GENRE_PRESETS)}")
    P = GENRE_PRESETS[g]
    b = bridge()
    parts = parts or ["drums", "bass", "chords", "melody"]
    minor = "min" in key.lower() or key.strip().endswith("m")
    prog = progression or (P["prog_minor"] if minor else P["prog_major"])
    bpm = float(tempo or P["tempo"])
    log: Dict[str, Any] = {"genre": g, "key": key, "tempo": bpm, "progression": prog, "steps": []}
    set_tempo.__wrapped__(bpm)
    reps = max(1, int(bars * 4 / (4 * len(prog))))
    full = list(prog) * reps
    notes = {
        "drums": M.drum_pattern(P["drums"], bars, fill=True, seed=seed),
        "bass": M.bassline(full, key, 4.0, P["bass"], 2, 100, seed),
        "chords": M.chord_progression(full, key, 4.0, 4, 85, "voice_lead", P["chords"]),
        "melody": M.melody(key, bars, 5, 0.6, full, 4.0, "arch", 95, seed),
    }
    if g in ("lofi", "hiphop"):
        notes["drums"] = M.drum_pattern(P["drums"], bars, swing=0.25, humanize=0.3, fill=True, seed=seed)
        notes["chords"] = M.strum(notes["chords"], 0.03, "down")
    target_tracks: Dict[str, Any] = dict(tracks or {})
    inst = {**DEFAULT_INSTRUMENTS, **(instruments or {})}
    for part in parts:
        if part in target_tracks:
            continue
        if not create_tracks:
            raise ValueError(f"no track given for part '{part}' (set tracks or create_tracks=True)")
        try:
            r = create_instrument_track.__wrapped__(inst.get(part, "HALion Sonic"))
            target_tracks[part] = r.get("new_track")
            log["steps"].append({"created": part, "track": r.get("new_track"), "instrument": r.get("loaded")})
        except Exception as e:  # pre-Cubase-15 or dialog cancelled
            log["steps"].append({"created": part, "error": str(e)})
    exp = export_midi_file.__wrapped__({k.capitalize(): v for k, v in notes.items() if k in parts},
                                       f"{g}_{key.replace(' ', '_')}.mid", bpm)
    log["midi_file"] = exp.get("path") if isinstance(exp, dict) else exp
    for part in parts:
        trk = target_tracks.get(part)
        if not trk:
            continue
        r = _record_part(trk, notes[part], start_bar, speed)
        log["steps"].append({"recorded": part, "track": trk, "result": r})
        if r.get("outcome") != "completed":
            # the project may not be as expected (tempo, arm, cycle or transport): no further changes at all
            log["stopped"] = (f"recording '{part}' was {r.get('outcome')}: no further parts were recorded and the "
                              "loop range and listening were skipped")
            return log
    set_loop_range.__wrapped__(start_bar, start_bar + bars)
    if listen_after:
        try:
            rep = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=min(bars, 8))
            from .. import genres as G
            gp = g if g in G.PROFILES else "streaming"
            log["listen"] = {k: rep.get(k) for k in ("loudness", "key", "suggestions")}
            if "loudness" in rep:
                full_rep = rep if "spectrum" in rep else {**rep}
                log["genre_check"] = G.check(full_rep, gp)
        except Exception as e:
            log["listen"] = {"skipped": str(e)}
    log["next"] = ("Balance with set_track_volume / auto_mix_pass, add FX with load_effect, automation with "
                   "write_automation, then project_action('save').")
    return log


produce_song.__doc__ = (
    "Produce a song idea end-to-end in Cubase: set tempo for the genre, (optionally) create instrument tracks and "
    "load instruments by name (Cubase 15+), generate drums / bass / chords / melody for the key, record each part "
    "into its track (faster than real time), set the loop and finally LISTEN and check the mix against the genre "
    "profile. genre: " + ", ".join(GENRE_PRESETS) + ". Use `tracks` to record into existing tracks instead, e.g. "
    '{"drums": "Drums", "bass": "Bass"}. `instruments` overrides plug-ins per part '
    "(default Groove Agent / Retrologue / HALion Sonic).")


produce_song = tool(produce_song)
