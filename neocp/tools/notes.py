"""Playing and recording MIDI notes into Cubase."""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .. import music as M
from ..app import TrackRef, bridge, current_bridge, tool
from ..clients.mixer import _flag
from ..clients.transport import _locate_verified
from ..outcome import Cleanup, OperationError
from ..bridge import CubaseError
from .common import _resolve_track, _select, _select_index
from .compose import export_midi_file
from .transport import set_tempo, transport


_play_stop = threading.Event()
_active_stops: set = set()  # stop events of running recordings: stop_notes stops them too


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
    for ev in list(_active_stops):
        ev.set()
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
    Quantize on the new part, only after a completed take whose recording stopped cleanly. Requirements:
    precount off, track input = 'All MIDI Inputs' or 'NeoCP Notes'. Refuses while Cubase records, when its
    transport state is unknown, or when other tracks are (or may be) record-armed; when the take crosses the
    cycle range, cycle is switched off for the take and back on afterwards. outcome is completed, cancelled
    (stop_notes) or partial (the take finished but restoring the project reported problems); a failed take is
    returned as an error with the same fields. The result counts notes sent: NeoCP cannot read the recorded
    part back.
    notes: [{"pitch": 60 | "C4", "start": beats from start_bar, "duration": beats, "velocity": 1-127}]."""
    from ..performer import play_notes as _play
    b = bridge()
    canon = M.normalize_notes(notes)
    if not canon:
        raise ValueError("no notes")
    # 1. transport first, before anything is changed
    state = {k: _flag(b, f"transport.{k}") for k in ("record", "play", "cycle")}
    if state["record"] is None or state["record"]:
        raise CubaseError("Cubase is recording (or its record state is unknown): stop it first; nothing was changed")
    unknown = [k for k, v in state.items() if v is None]
    tempo_now = b.transport.get("tempo")
    if unknown or not tempo_now:
        raise CubaseError("Cubase has not reported its " + ", ".join(unknown + ([] if tempo_now else ["tempo"]))
                          + " state yet; nothing was changed")
    original_tempo = float(tempo_now)
    # 2. target and project-wide arm check (read only)
    idx = _resolve_track(b, track)
    armed, unknown_arm = _armed_tracks(b, idx)
    if armed or unknown_arm:
        raise CubaseError("other tracks could record too: "
                          + (f"armed: {', '.join(armed)}. " if armed else "")
                          + (f"record state unknown: {', '.join(unknown_arm)}. " if unknown_arm else "")
                          + "Disarm them (set_track_state record_arm=false) and call again; nothing was changed")
    # 3. changes start here
    if state["play"]:
        transport.__wrapped__("stop")
        if not b.wait_for(lambda: _flag(b, "transport.play") is False, 2.0):
            raise CubaseError("Cubase did not report the transport stopped; nothing was recorded")
    name = _select_index(b, idx)
    pre = b.track_prefix(idx)
    was_armed = _flag(b, f"{pre}.rec")
    if was_armed is None:
        raise CubaseError(f"the record state of '{name}' is unknown; nothing was recorded")
    rec_tempo = min(300.0, original_tempo * max(0.25, float(speed)))
    pre_beats = preroll_beats if start_bar > 1 or preroll_beats == 0 else 0.0
    start_pos = start_bar - pre_beats / beats_per_bar
    if start_pos < 1:
        pre_beats = (start_bar - 1) * beats_per_bar
        start_pos = 1
    # cycle matters only when the take crosses the cycle range (Cubase would loop and stack takes); pausing it
    # otherwise costs a later record start
    cycle_was_on = bool(state["cycle"]) and _take_in_cycle(b, start_pos, start_bar, canon, beats_per_bar)
    problems: List[str] = []
    stats: Dict[str, Any] = {"notes": len(canon), "notes_sent": 0}
    stop = threading.Event()
    worker: Optional[threading.Thread] = None
    tempo_changed = False
    failure: Optional[BaseException] = None
    record_sent = False
    try:
        if cycle_was_on:
            b.set_flag("transport.cycle", False)
        b.set_flag(f"{pre}.rec", True)
        if rec_tempo != original_tempo:
            tempo_changed = True
            b.request("tempo", bpm=rec_tempo)
            if not b.wait_for(lambda: abs(float(b.transport.get("tempo") or 0) - rec_tempo) < 0.01, 2.0):
                raise CubaseError(f"Cubase did not take the recording tempo {rec_tempo:g} BPM; nothing was recorded")
        _locate_verified(b, "cursor", start_pos, beats_per_bar=beats_per_bar)
        time.sleep(0.2)
        latency = float(os.environ.get("NEOCP_RECORD_LATENCY_MS", "0")) / 1000.0
        t_start = time.perf_counter() + latency  # timeline beat 0 = when record is sent (+ latency, may be < 0)
        b.set("transport.record", 1.0)
        record_sent = True
        # Play on schedule while waiting for Cubase to confirm the record start: seen live, the confirmation can
        # arrive ~2 s late while Cubase records on time, and holding the notes back until then squashed them
        # into very short notes at the wrong place. Without a confirmation the playback is stopped.
        _active_stops.add(stop)

        def run() -> None:
            try:
                stats.update(_play(b.link, M.shift(canon, pre_beats), rec_tempo, channel, stop=stop, t0=t_start,
                                   progress=stats))
            except Exception as e:  # noqa: BLE001 - reported by the tool below
                stats["error"] = f"{type(e).__name__}: {e}"
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        if not b.wait_for(lambda: bool(_flag(b, "transport.record")), 4.0):
            stop.set()
            worker.join()
            raise CubaseError("Cubase did not confirm the record start; playback stopped")
        worker.join()
        if stats.get("error"):
            raise CubaseError(f"sending the notes failed: {stats['error']}")
        if float(stats.get("max_late_ms") or 0) > 50:
            problems.append(f"notes were sent up to {stats['max_late_ms']:.0f} ms late: check their positions")
        time.sleep(60.0 / rec_tempo * 0.5)
    except BaseException as e:  # noqa: BLE001 - reported with what was done, after the restore
        failure = e
    finally:
        if worker is not None and worker.is_alive():  # never leave a worker that could still send notes
            stop.set()
            worker.join()
        _active_stops.discard(stop)
        restore = _restore_after_recording(b, pre, tempo_changed, original_tempo, was_armed, cycle_was_on,
                                           record_sent)
    problems += restore.pop("problems")
    sent = int(stats.get("notes_sent", 0))
    out: Dict[str, Any] = {"track": name, "notes_sent": sent, "start_bar": start_bar, "record_tempo": rec_tempo,
                           "timing": stats, **restore}
    if failure is not None:
        out["outcome"] = "failed"
        if problems:
            out["problems"] = problems
        if not isinstance(failure, Exception):
            raise failure
        raise OperationError(f"{failure} (after {sent} of {len(canon)} note(s) were sent)", out) from failure
    if stats.get("stopped"):
        out["outcome"] = "cancelled"
        problems.insert(0, f"stopped by stop_notes after {sent} of {len(canon)} note(s)")
    else:
        out["outcome"] = "partial" if problems else "completed"
    # Quantize acts on the part Cubase just recorded: only after a complete take that stopped cleanly
    out["quantized"] = False
    if quantize_after:
        if out["outcome"] == "completed" or (out["outcome"] == "partial" and restore.get("recording_stopped")):
            time.sleep(0.2)
            b.command("Quantize Category", "Quantize")
            out["quantized"] = True
        else:
            problems.append(f"Quantize was skipped: the take is {out['outcome']}")
    out["note"] = ("notes_sent counts notes played into the armed track while Cubase recorded; NeoCP cannot read "
                   "the recorded part back, so check it in the Project window")
    if problems:
        out["problems"] = problems
    return out


def _record_part(track: Any, notes: List[Dict[str, Any]], start_bar: float, speed: float) -> Dict[str, Any]:
    """record_notes_to_track for composite tools: the full result (outcome, notes_sent, timing, problems,
    restore state), or on failure the error with the same fields."""
    try:
        return record_notes_to_track.__wrapped__(track, notes, start_bar, speed)
    except OperationError as e:
        return {"error": str(e), **e.details}
    except CubaseError as e:
        return {"error": str(e), "outcome": "failed", "notes_sent": 0}


def _armed_tracks(b: Any, idx: int) -> Tuple[List[str], List[str]]:
    """Names of record-armed tracks other than ``idx`` and of tracks whose arm state is unknown, over the whole
    project. With DirectAccess every bank page is visited; each move must land on the expected page, the page
    must match Cubase's channel order (validated by move_bank) and the arm values are read fresh from the
    script after the move. Without DirectAccess the check is complete only when the whole project fits on the
    first bank page; otherwise it refuses. The original bank page is put back even when the check fails."""
    from .common import _live_titles
    live = _live_titles(b)  # raises when Cubase lists the channels only partly
    start_offset = int(b.bank_offset or 0)
    if live is None:
        if start_offset != 0 or len(b.bank_channels()) >= b.bank_size:
            raise CubaseError("Cubase does not list its tracks (DirectAccess) and the project may have more tracks "
                              "than one bank page shows, so NeoCP cannot check that no other track is record-armed; "
                              "nothing was changed")
        pages = 1
    else:
        pages = max(1, -(-len(live) // b.bank_size))
    armed: List[str] = []
    unknown: List[str] = []
    seen = 0
    try:
        for page in range(pages):
            if pages > 1 or start_offset != 0:
                if b.move_bank(page) != page:
                    raise CubaseError(f"the MIDI Remote bank did not move to page {page + 1}; NeoCP cannot check "
                                      "every track's record state; nothing was changed")
            chans = b.bank_channels()
            seen += len(chans)
            keys = [f"ch{c['bank_slot']}.rec" for c in chans]
            fresh = b.read_values(keys) if keys else {}
            for c, k in zip(chans, keys):
                if c["index"] == idx:
                    continue
                v = fresh.get(k)
                (unknown if v is None else armed if v > 0.5 else []).append(c["name"])
        if live is not None and seen != len(live):
            raise CubaseError(f"NeoCP read {seen} tracks from the MIDI Remote bank but Cubase reports {len(live)}; "
                              "it cannot check every track's record state; nothing was changed")
    finally:
        if int(b.bank_offset or 0) != start_offset:
            b.move_bank(start_offset // b.bank_size)
    return armed, unknown


def _restore_after_recording(b: Any, pre: str, tempo_changed: bool, original_tempo: float, was_armed: bool,
                             cycle_was_on: bool, record_sent: bool = True) -> Dict[str, Any]:
    """Stop and put back what recording changed. Every step runs even when another fails, and the result
    reports what Cubase actually shows afterwards (recording_stopped tells dependent steps such as Quantize
    whether the take really ended)."""
    from ..performer import all_notes_off
    cleanup = Cleanup()
    cleanup.run("notes off", lambda: all_notes_off(b.link))

    def stop() -> None:
        b.set("transport.stop", 1.0)
        b.set("transport.record", 0.0)
        if not b.wait_for(lambda: _flag(b, "transport.record") is False, 2.0):
            raise CubaseError("Cubase still reports recording after stop")
    stopped = cleanup.run("stop", stop) if record_sent else True
    if tempo_changed:
        def tempo() -> None:
            b.request("tempo", bpm=original_tempo)
            if not b.wait_for(lambda: abs(float(b.transport.get("tempo") or 0) - original_tempo) < 0.01, 2.0):
                raise CubaseError(f"tempo is {b.transport.get('tempo')}, not {original_tempo:g} BPM")
        cleanup.run("tempo", tempo)
    if not was_armed:
        cleanup.run("record arm", lambda: b.set_flag(f"{pre}.rec", False, timeout=3.0))
    if cycle_was_on:
        cleanup.run("cycle", lambda: b.set_flag("transport.cycle", True, timeout=3.0))
    return {"problems": cleanup.problems, "recording_stopped": stopped, "tempo_now": b.transport.get("tempo"),
            "record_arm_now": _flag(b, f"{pre}.rec"), "cycle_now": _flag(b, "transport.cycle")}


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
                rec[part] = _record_part(trk, parts[part], start_bar, speed)
                if rec[part].get("outcome") in ("failed", "cancelled"):
                    break  # the project may not be in the expected state: no further takes
        result["recorded"] = rec
    return result
