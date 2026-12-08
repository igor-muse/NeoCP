"""Playing and recording MIDI notes into Cubase."""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from .. import music as M
from ..app import TrackRef, bridge, current_bridge, tool
from ..clients.mixer import _flag
from ..clients.transport import _locate
from ..bridge import CubaseError
from .common import _resolve_track, _select, _select_index
from .compose import export_midi_file
from .transport import set_tempo, transport


_play_stop = threading.Event()


@tool
def play_notes(notes: List[Dict[str, Any]], track: Optional[TrackRef] = None, bpm: Optional[float] = None,
               channel: int = 0) -> Dict[str, Any]:
    """Audition notes live through the 'NeoCP Notes' port into the selected (monitored/armed) track
    without recording. notes: [{"pitch": 60 | "C4", "start": beats, "duration": beats, "velocity": 1-127}]."""
    from ..performer import play_notes as _play
    b = bridge()
    if track is not None:
        _select(b, track)
    tempo = float(bpm or b.transport.get("tempo") or 120)
    _play_stop.clear()
    return _play(b.link, M.normalize_notes(notes), tempo, channel, stop=_play_stop)


@tool
def stop_notes() -> Dict[str, Any]:
    """Stop a running play_notes / record_notes_to_track playback and send all-notes-off."""
    from ..performer import all_notes_off
    _play_stop.set()
    if current_bridge():
        all_notes_off(current_bridge().link)
    return {"stopped": True}


def _take_in_cycle(b: Any, start_pos: float, start_bar: float, notes: List[Dict[str, Any]], beats_per_bar: int) -> bool:
    """Whether the recorded span (pre-roll start to the last note end) overlaps the cycle range. True when the
    locators cannot be read (pause cycle to be safe)."""
    from ..clients.transport import _pos_value
    lo, hi = (_pos_value(b.transport.get(k), beats_per_bar) for k in ("left", "right"))
    if lo is None or hi is None or lo[0] != "ticks" or hi[0] != "ticks":
        return True
    end_beats = max(n["start"] + n["duration"] for n in notes)
    t0 = (start_pos - 1) * beats_per_bar * 480
    t1 = ((start_bar - 1) * beats_per_bar + end_beats) * 480
    return t0 < hi[1] and t1 > lo[1]


@tool
def record_notes_to_track(track: TrackRef, notes: List[Dict[str, Any]], start_bar: float = 1.0,
                          speed: float = 1.0, quantize_after: bool = False, preroll_beats: float = 4.0,
                          channel: int = 0, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Write notes into a MIDI/instrument track by recording them (the API cannot insert notes directly).
    Steps: select + record-arm the track, put the cursor before start_bar, start recording, play the notes on
    the 'NeoCP Notes' port in sync, stop, restore tempo/arm. speed > 1 temporarily raises the tempo
    (max 300 BPM) to record faster — note positions stay musically identical. quantize_after runs Cubase's
    Quantize on the new part. Requirements: precount off, track input = 'All MIDI Inputs' or 'NeoCP Notes'.
    Refuses while Cubase records or when other tracks are record-armed; when the take crosses the cycle range,
    cycle is switched off for the take and back on afterwards. The result counts notes sent: NeoCP cannot read the recorded part back.
    notes: [{"pitch": 60 | "C4", "start": beats from start_bar, "duration": beats, "velocity": 1-127}]."""
    from ..performer import play_notes as _play, all_notes_off
    b = bridge()
    canon = M.normalize_notes(notes)
    if not canon:
        raise ValueError("no notes")
    idx = _resolve_track(b, track)
    pre = b.track_prefix(idx)
    name = _select_index(b, idx)
    if _flag(b, "transport.record"):
        raise CubaseError("Cubase is already recording: stop it first; nothing was changed")
    others = [c["name"] for c in b.bank_channels()
              if c["index"] != idx and _flag(b, f"ch{c['bank_slot']}.rec")]
    if others:
        raise CubaseError(f"other tracks are record-armed ({', '.join(others)}): they would record too. "
                          "Disarm them (set_track_state record_arm=false) and call again; nothing was changed")
    was_armed = _flag(b, f"{pre}.rec")
    if _flag(b, "transport.play"):
        transport.__wrapped__("stop")
    original_tempo = float(b.transport.get("tempo") or 120)
    rec_tempo = min(300.0, original_tempo * max(0.25, float(speed)))
    pre_beats = preroll_beats if start_bar > 1 or preroll_beats == 0 else 0.0
    start_pos = start_bar - pre_beats / beats_per_bar
    if start_pos < 1:
        pre_beats = (start_bar - 1) * beats_per_bar
        start_pos = 1
    problems: List[str] = []
    stats: Dict[str, Any] = {}
    sent = 0
    # cycle matters only when the take crosses the cycle range (Cubase would loop and stack takes); pausing it
    # otherwise costs a later record start (seen live: notes ~0.1 s early after a cycle change)
    cycle_was_on = bool(_flag(b, "transport.cycle")) and _take_in_cycle(b, start_pos, start_bar, canon, beats_per_bar)
    try:
        if cycle_was_on:  # cycle recording would loop and stack takes: off for the take, back on afterwards
            b.set_flag("transport.cycle", False)
        b.set_flag(f"{pre}.rec", True)
        if rec_tempo != original_tempo:
            b.request("tempo", bpm=rec_tempo)
        _locate(b, "cursor", start_pos, beats_per_bar=beats_per_bar)
        time.sleep(0.2)
        latency = float(os.environ.get("NEOCP_RECORD_LATENCY_MS", "0")) / 1000.0
        t_start = time.perf_counter() + latency  # timeline beat 0 = when record is sent (+ latency, may be < 0)
        b.set("transport.record", 1.0)
        # Play on schedule while waiting for Cubase to confirm the record start: seen live, the confirmation can
        # arrive ~2 s late while Cubase records on time, and holding the notes back until then squashed them
        # into very short notes at the wrong place. Without a confirmation the playback is stopped.
        _play_stop.clear()
        res: Dict[str, Any] = {}
        th = threading.Thread(target=lambda: res.update(
            _play(b.link, M.shift(canon, pre_beats), rec_tempo, channel, stop=_play_stop, t0=t_start)), daemon=True)
        th.start()
        if not b.wait_for(lambda: bool(_flag(b, "transport.record")), 4.0):
            _play_stop.set()
            th.join(5.0)
            raise CubaseError(f"Cubase did not confirm the record start; playback stopped after "
                              f"{res.get('notes_sent', 0)} note(s), check the track")
        th.join()
        stats = res
        sent = int(stats.get("notes_sent", 0))
        if float(stats.get("max_late_ms") or 0) > 50:
            problems.append(f"notes were sent up to {stats['max_late_ms']:.0f} ms late (Cubase confirmed the "
                            "record start late): check their positions")
        time.sleep(60.0 / rec_tempo * 0.5)
    finally:
        all_notes_off(b.link)
        b.set("transport.stop", 1.0)
        time.sleep(0.1)
        b.set("transport.stop", 0.0)
        b.set("transport.record", 0.0)
        time.sleep(0.2)
        if not b.wait_for(lambda: not _flag(b, "transport.record"), 2.0):
            problems.append("Cubase still reports recording after stop")
        if rec_tempo != original_tempo:
            b.request("tempo", bpm=original_tempo)
            if not b.wait_for(lambda: abs(float(b.transport.get("tempo") or 0) - original_tempo) < 0.01, 1.5):
                problems.append(f"tempo was not restored to {original_tempo:g} BPM (now {b.transport.get('tempo')})")
        if not was_armed:
            try:
                b.set_flag(f"{pre}.rec", False)
            except CubaseError as e:
                problems.append(str(e))
        if cycle_was_on:
            try:
                b.set_flag("transport.cycle", True)
            except CubaseError as e:
                problems.append(str(e))
    if quantize_after:
        time.sleep(0.2)
        b.command("Quantize Category", "Quantize")
    out = {"track": name, "notes_sent": sent, "start_bar": start_bar, "record_tempo": rec_tempo,
           "restored_tempo": original_tempo, "timing": stats, "quantized": quantize_after,
           "note": "notes were played into the armed track while Cubase recorded; NeoCP cannot read the new part "
                   "back, so check it in the Project window"}
    if problems:
        out["problems"] = problems
    return out


@tool
def create_song_sketch(key: str = "A minor", progression: Optional[List[str]] = None, bars: int = 8,
                       drum_style: str = "pop", bass_style: str = "root_fifth", chord_rhythm: str = "pop",
                       include_melody: bool = True, tempo: Optional[float] = None, seed: Optional[int] = None,
                       record_to_tracks: Optional[Dict[str, TrackRef]] = None, start_bar: float = 1.0,
                       speed: float = 1.0) -> Dict[str, Any]:
    """One-shot arrangement: drums, bass, chords (and melody) in a key, exported as a multi-track MIDI file.
    record_to_tracks optionally maps parts to existing Cubase tracks to record them directly, e.g.
    {"drums": "Drums", "bass": "Bass", "chords": "Keys", "melody": "Lead"}."""
    prog = progression or (["i", "VI", "III", "VII"] if "min" in key.lower() or key.strip().endswith("m") else ["I", "V", "vi", "IV"])
    per = 4.0
    reps = max(1, int(bars * 4 / (per * len(prog))))
    full = list(prog) * reps
    parts = {
        "drums": M.drum_pattern(drum_style, bars, fill=True, seed=seed),
        "bass": M.bassline(full, key, per, bass_style, 2, 100, seed),
        "chords": M.chord_progression(full, key, per, 4, 85, "voice_lead", chord_rhythm),
    }
    if include_melody:
        parts["melody"] = M.melody(key, bars, 5, 0.6, full, per, "arch", 95, seed)
    if tempo:
        try:
            set_tempo.__wrapped__(tempo)
        except Exception:
            pass
    exp = export_midi_file.__wrapped__({k.capitalize(): v for k, v in parts.items()}, "song_sketch.mid", tempo)
    if isinstance(exp, str):
        exp = json.loads(exp)
    result: Dict[str, Any] = {"key": key, "progression": full, "midi_file": exp,
                              "parts": {k: len(v) for k, v in parts.items()}}
    if record_to_tracks:
        rec = {}
        for part, trk in record_to_tracks.items():
            if part in parts:
                r = record_notes_to_track.__wrapped__(trk, parts[part], start_bar, speed)
                rec[part] = json.loads(r) if isinstance(r, str) else r
        result["recorded"] = rec
    return result
