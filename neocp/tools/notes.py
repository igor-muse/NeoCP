"""Playing and recording MIDI notes into Cubase."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .. import music as M
from .. import validate as V
from ..app import TrackRef, bridge, current_bridge, tool
from ..clients.mixer import _flag
from ..clients.transport import _locate_verified
from ..outcome import Cleanup, OperationError
from ..bridge import CubaseError
from .common import _checked_prefix, _resolve_track, _select, _select_index
from .compose import export_midi_file
from .transport import set_tempo, transport


# cancellation tokens of the running playbacks and recordings (one per operation): stop_notes sets them all.
# Registration and cancellation share a lock, so a token is either registered before stop_notes runs (and is
# set by it) or registered after stop_notes returned.
_active_stops: set = set()
_STOPS_LOCK = threading.Lock()


class StopRequested(CubaseError):
    """stop_notes cancelled the operation before its playback or recording started."""


def _register_stop() -> threading.Event:
    ev = threading.Event()
    with _STOPS_LOCK:
        _active_stops.add(ev)
    return ev


def _unregister_stop(ev: threading.Event) -> None:
    with _STOPS_LOCK:
        _active_stops.discard(ev)


def _check_stop(ev: threading.Event, phase: str) -> None:
    if ev.is_set():
        raise StopRequested(f"stopped by stop_notes before {phase}")


@tool
def play_notes(notes: List[Dict[str, Any]], track: Optional[TrackRef] = None, bpm: Optional[float] = None,
               channel: int = 0) -> Dict[str, Any]:
    """Audition notes live through the 'NeoCP Notes' port into the selected (monitored/armed) track
    without recording. notes: [{"pitch": 60 | "C4", "start": beats, "duration": beats, "velocity": 1-127}].
    Refused while an earlier batch of edits has an unknown outcome (the notes would reach the project)."""
    from ..performer import play_notes as _play
    stop = _register_stop()  # before anything else: a stop_notes during the selection is not lost
    try:
        canon = M.normalize_notes(notes)
        V.integer("channel", channel, 0, 15)
        if bpm is not None:
            V.bpm("bpm", bpm)
        b = bridge()
        if track is not None:
            _select(b, track)  # guarded write
        else:
            b._guard_write("play_notes")  # the notes port is not a bridge write: apply the same fence here
        tempo = float(bpm or b.transport.get("tempo") or 120)
        if stop.is_set():
            return {"notes": len(canon), "notes_sent": 0, "stopped": True,
                    "note": "stopped by stop_notes before the playback started"}
        return _play(b.link, canon, tempo, channel, stop=stop)
    finally:
        _unregister_stop(stop)


@tool
def stop_notes() -> Dict[str, Any]:
    """Stop a running play_notes / record_notes_to_track playback and send all-notes-off. A recording that
    is still being prepared is abandoned before Cubase is told to record (its preparation is undone)."""
    from ..performer import all_notes_off
    with _STOPS_LOCK:
        for ev in _active_stops:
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
    stop = _register_stop()  # before anything else: from here on stop_notes cancels this take
    try:
        return _record(track, notes, start_bar, speed, quantize_after, preroll_beats, channel, beats_per_bar,
                       stop, _play)
    finally:
        _unregister_stop(stop)


def _record(track: TrackRef, notes: List[Dict[str, Any]], start_bar: float, speed: float, quantize_after: bool,
            preroll_beats: float, channel: int, beats_per_bar: int, stop: threading.Event,
            _play: Any) -> Dict[str, Any]:
    canon = M.normalize_notes(notes)
    if not canon:
        raise ValueError("no notes")
    # every argument is checked before Cubase is contacted
    V.finite("start_bar", start_bar, 1.0, 100000.0)
    V.finite("speed", speed, 0.25, 8.0)
    V.non_negative("preroll_beats", preroll_beats, 64.0)
    V.integer("channel", channel, 0, 15)
    V.beats_per_bar(beats_per_bar)
    from .. import config
    latency = config.record_latency_s()  # an invalid setting stops here, before anything is changed
    b = bridge()
    _check_stop(stop, "anything was changed")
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
    # 2. target, its original arm state and the project-wide arm check (read only, before the selection:
    # with "record enable follows selection" Cubase arms a track as soon as it is selected)
    idx = _resolve_track(b, track)
    pre = _checked_prefix(b, idx)
    name = b.channel_title(pre)
    was_armed = _target_armed(b, idx, pre)
    if was_armed is None:
        raise CubaseError(f"the record state of '{name}' is unknown; nothing was changed")
    _refuse_other_armed(b, idx, "nothing was changed")
    # 3. changes start here
    _check_stop(stop, "anything was changed")
    if state["play"]:
        transport.__wrapped__("stop")
        if not b.wait_for(lambda: _flag(b, "transport.play") is False, 2.0):
            raise CubaseError("Cubase did not report the transport stopped; nothing was recorded")
    rec_tempo = min(300.0, original_tempo * max(0.25, float(speed)))
    pre_beats = preroll_beats if start_bar > 1 or preroll_beats == 0 else 0.0
    start_pos = start_bar - pre_beats / beats_per_bar
    if start_pos < 1:
        pre_beats = (start_bar - 1) * beats_per_bar
        start_pos = 1
    # cycle matters only when the take crosses the cycle range (Cubase would loop and stack takes); pausing it
    # otherwise costs a later record start
    cycle_was_on = bool(state["cycle"]) and _take_in_cycle(b, start_pos, start_bar, canon, beats_per_bar)
    problems: List[str] = []  # project state that could not be put back (makes the take "partial")
    warnings: List[str] = []  # take completed and restored, but worth checking (timing)
    stats: Dict[str, Any] = {"notes": len(canon), "notes_sent": 0}
    worker: Optional[threading.Thread] = None
    tempo_changed = False
    failure: Optional[BaseException] = None
    record_sent = False
    try:
        _check_stop(stop, "the track was selected")
        _select_index(b, idx)  # inside the restore scope: the selection may already have armed the target
        _refuse_other_armed(b, idx, "nothing was recorded")  # the selection may have changed other tracks too
        _check_stop(stop, "cycle was switched off")
        if cycle_was_on:
            b.set_flag("transport.cycle", False)
        _check_stop(stop, "the track was record-armed")
        if _target_armed(b, idx, pre) is not True:
            b.set_flag(f"{pre}.rec", True)
        if _wait_target_arm(b, idx, pre, True) is not True:
            raise CubaseError(f"Cubase does not report '{name}' record-armed; nothing was recorded")
        _check_stop(stop, "the recording tempo was set")
        if rec_tempo != original_tempo:
            tempo_changed = True
            b.request("tempo", bpm=rec_tempo)
            if not b.wait_for(lambda: abs(float(b.transport.get("tempo") or 0) - rec_tempo) < 0.01, 2.0):
                raise CubaseError(f"Cubase did not take the recording tempo {rec_tempo:g} BPM; nothing was recorded")
        _check_stop(stop, "the cursor was positioned")
        _locate_verified(b, "cursor", start_pos, beats_per_bar=beats_per_bar)
        time.sleep(0.2)
        _refuse_other_armed(b, idx, "nothing was recorded")  # last check right before Record
        if _target_armed(b, idx, pre) is not True:
            raise CubaseError(f"Cubase no longer reports '{name}' record-armed; nothing was recorded")
        t_start = time.perf_counter() + latency  # timeline beat 0 = when record is sent (+ latency, may be < 0)
        # Cancellation boundary: the last check and the Record write happen under the lock stop_notes takes,
        # so a stop_notes either came first (Record is never sent) or returns only after Record went out (the
        # take then stops at once and is restored: outcome cancelled).
        with _STOPS_LOCK:
            _check_stop(stop, "Record was pressed")  # the last point where nothing has been recorded
            record_sent = True  # set before the write: a write that raised may still have reached Cubase
            b.set("transport.record", 1.0)
        # Play on schedule while waiting for Cubase to confirm the record start: seen live, the confirmation can
        # arrive ~2 s late while Cubase records on time, and holding the notes back until then squashed them
        # into very short notes at the wrong place. Without a confirmation the playback is stopped.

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
            warnings.append(f"notes were sent up to {stats['max_late_ms']:.0f} ms late: check their positions")
        time.sleep(60.0 / rec_tempo * 0.5)
    except BaseException as e:  # noqa: BLE001 - reported with what was done, after the restore
        failure = e
    finally:
        if worker is not None and worker.is_alive():  # never leave a worker that could still send notes
            stop.set()
            worker.join()
        restore = _restore_after_recording(b, pre, tempo_changed, original_tempo, was_armed, cycle_was_on,
                                           record_sent, idx=idx)
    problems += restore.pop("problems")
    sent = int(stats.get("notes_sent", 0))
    out: Dict[str, Any] = {"track": name, "notes_sent": sent, "start_bar": start_bar, "record_tempo": rec_tempo,
                           "timing": stats, **restore}
    if isinstance(failure, StopRequested):
        out["outcome"] = "cancelled"
        out["problems"] = [str(failure) + "; nothing was recorded"] + problems
        out["quantized"] = False
        return out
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
    # Quantize acts on the part Cubase just recorded: only after a completed take with the project restored
    out["quantized"] = False
    if quantize_after:
        if out["outcome"] == "completed":
            time.sleep(0.2)
            b.command("Quantize Category", "Quantize")
            out["quantized"] = True
        else:
            problems.append(f"Quantize was skipped: the take is {out['outcome']}")
    out["note"] = ("notes_sent counts notes played into the armed track while Cubase recorded; NeoCP cannot read "
                   "the recorded part back, so check it in the Project window")
    if problems:
        out["problems"] = problems
    if warnings:
        out["warnings"] = warnings
    return out


def _target_armed(b: Any, idx: int, pre: str) -> Optional[bool]:
    """The target's arm state as Cubase reports it: DirectAccess Record Enable when Cubase lists its channels,
    else the bank mirror."""
    from .common import _live_tracks
    live = _live_tracks(b)
    if live is not None:
        return live[idx].get("armed") if idx < len(live) else None
    return _flag(b, f"{pre}.rec")


def _read_target_arm(b: Any, idx: int, pre: str) -> Optional[bool]:
    """_target_armed, with a failed read (e.g. a DirectAccess timeout) as unknown."""
    try:
        return _target_armed(b, idx, pre)
    except CubaseError:
        return None


def _wait_target_arm(b: Any, idx: int, pre: str, want: bool, timeout: float = 3.0) -> Optional[bool]:
    """Poll until Cubase reports the target's arm state as ``want`` (DirectAccess when offered, never the bank
    mirror alone then). Returns the last state read (None = unknown): the caller judges that one value, so no
    later read can contradict it. A failed read counts as unknown and is retried until the timeout."""
    end = time.monotonic() + timeout
    while True:
        got = _read_target_arm(b, idx, pre)
        if got is want or time.monotonic() >= end:
            return got
        time.sleep(0.2)


def _refuse_other_armed(b: Any, idx: int, what: str) -> None:
    armed, unknown_arm = _armed_tracks(b, idx)
    if armed or unknown_arm:
        raise CubaseError("other tracks could record too: "
                          + (f"armed: {', '.join(armed)}. " if armed else "")
                          + (f"record state unknown: {', '.join(unknown_arm)}. " if unknown_arm else "")
                          + f"Disarm them (set_track_state record_arm=false) and call again; {what}")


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
    project. With DirectAccess the Record Enable parameter of every mixer channel is read in one request: an
    authoritative value per channel, independent of the MIDI Remote bank and its cached values. Without
    DirectAccess the bank mirror decides only when it can be complete and current: the whole project fits on
    the first page and the bank was never moved (values of a moved bank may still belong to other channels).
    Anything else refuses."""
    from .common import _live_tracks
    live = _live_tracks(b)  # raises on a failed or incomplete list
    armed: List[str] = []
    unknown: List[str] = []
    if live is not None:
        for i, c in enumerate(live):
            if i == idx:
                continue
            v = c.get("armed")
            (unknown if v is None else armed if v else []).append(c.get("title") or f"#{i}")
        return armed, unknown
    if int(b.bank_offset or 0) != 0 or getattr(b, "bank_generation", 0) or len(b.bank_channels()) >= b.bank_size:
        raise CubaseError("Cubase does not list its tracks (DirectAccess), and the MIDI Remote bank cannot show that "
                          "it holds every track with current values, so NeoCP cannot check that no other track is "
                          "record-armed; nothing was changed")
    for c in b.bank_channels():
        if c["index"] == idx:
            continue
        v = b.value(f"ch{c['bank_slot']}.rec")
        (unknown if v is None else armed if v > 0.5 else []).append(c["name"])
    return armed, unknown


def _restore_after_recording(b: Any, pre: str, tempo_changed: bool, original_tempo: float, was_armed: bool,
                             cycle_was_on: bool, record_sent: bool, idx: int) -> Dict[str, Any]:
    """Stop and put back what recording changed. Every step runs even when another fails, and the result
    reports what Cubase actually shows afterwards (recording_stopped tells dependent steps such as Quantize
    whether the take really ended)."""
    from ..performer import all_notes_off
    cleanup = Cleanup()
    cleanup.run("notes off", lambda: all_notes_off(b.link))

    def stop() -> None:
        try:
            b.press("transport.stop")  # press and release, as the transport tool does
        finally:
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
    final: Dict[str, Optional[bool]] = {"arm": None}

    def arm() -> None:
        # the original state either way, judged by what Cubase reports (DirectAccess), not the mirror. The write
        # is skipped only when Cubase positively reports the original state; an unknown read (a failed request
        # included) still writes, because the target was resolved and checked before the take. The value read
        # at the end of the wait is the final state: the outcome and record_arm_now both come from it.
        if _read_target_arm(b, idx, pre) is not was_armed:
            try:
                b.set_flag(f"{pre}.rec", was_armed, timeout=3.0)
            except CubaseError:
                pass  # the authoritative read below decides
        final["arm"] = _wait_target_arm(b, idx, pre, was_armed)
        if final["arm"] is not was_armed:
            state = "unknown" if final["arm"] is None else ("on" if final["arm"] else "off")
            raise CubaseError(f"Cubase reports record arm {state}, not {'on' if was_armed else 'off'}")
    cleanup.run("record arm", arm)
    if cycle_was_on:
        cleanup.run("cycle", lambda: b.set_flag("transport.cycle", True, timeout=3.0))
    return {"problems": cleanup.problems, "recording_stopped": stopped, "tempo_now": b.transport.get("tempo"),
            "record_arm_now": final["arm"], "cycle_now": _flag(b, "transport.cycle")}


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
                if rec[part].get("outcome") != "completed":
                    break  # the project may not be in the expected state: no further takes
        result["recorded"] = rec
    return result
