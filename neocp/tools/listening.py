"""Listening to Cubase output and analysing audio files."""
from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .. import validate as V
from ..app import TrackRef, bridge, current_bridge, tool
from ..bridge import CubaseBridge, CubaseError
from ..clients.mixer import _flag
from ..clients.directaccess import da
from ..clients.transport import _bar_of, _locate, _locate_verified
from ..outcome import Cleanup, OperationError
from .common import _checked_prefix, _export_dir, _resolve_track
from .transport import transport


# The last capture (listen / listen_to_cubase), for the tools that analyse "what was heard last". It is
# cleared when a new capture starts, so a failed or silent capture never leaves an older one in its place;
# each capture has an id (capture_id) that the tools using it report.
_last_listen: Dict[str, Any] = {}
_capture_seq = [0]


def _new_capture() -> str:
    _last_listen.clear()
    _capture_seq[0] += 1
    return f"cap{_capture_seq[0]}-{time.strftime('%H%M%S')}"


DEFAULT_ANALYSES = ["loudness", "dynamics", "stereo", "spectrum", "tempo", "key", "chords"]


def _bars_from_seconds(sec: float, bpm: float, start_bar: float = 1.0, beats_per_bar: int = 4) -> float:
    return round(start_bar + sec / (60.0 / bpm * beats_per_bar), 2)


def _check_span(start_bar: Any, bars: Any, start_s: Any, seconds: Any, beats_per_bar: Any) -> None:
    """The section arguments of the listening tools, checked without Cubase."""
    V.finite("start_bar", start_bar, 1.0)
    V.positive("bars", bars, 1000.0)
    V.optional_finite("start_s", start_s, 0.0)
    if seconds is not None:
        V.positive("seconds", seconds, 3600.0)
    V.beats_per_bar(beats_per_bar)


MAX_LISTEN_S = 300.0


def _check_listen_length(bars: float, seconds: Optional[float], beats_per_bar: int) -> None:
    """The 300 s limit of one capture, checked without Cubase where the arguments decide it: seconds directly,
    bars at the fastest tempo Cubase allows (if even that is too long, every tempo is)."""
    if seconds is not None:
        if seconds > MAX_LISTEN_S:
            raise ValueError(f"section too long ({seconds:g} s; max {MAX_LISTEN_S:g} s)")
        return
    shortest = float(bars) * beats_per_bar * 60.0 / V.MAX_BPM
    if shortest > MAX_LISTEN_S:
        raise ValueError(f"section too long: {bars:g} bars last more than {MAX_LISTEN_S:g} s at any tempo")


def _span_in_bars(b: CubaseBridge, start_bar: float, bars: float, start_s: Optional[float],
                  seconds: Optional[float], beats_per_bar: int = 4) -> Tuple[float, float]:
    """start_s (project seconds) and seconds (length) override start_bar and bars, through the project tempo."""
    _check_span(start_bar, bars, start_s, seconds, beats_per_bar)
    k = float(b.transport.get("tempo") or 120.0) / 60.0 / beats_per_bar
    if start_s is not None:
        start_bar = 1.0 + float(start_s) * k
    if seconds is not None:
        bars = float(seconds) * k
    return start_bar, bars


def _finish_analysis(audio, sr, source: str, analyses: Optional[List[str]], target_lufs: float,
                     bpm: Optional[float] = None, start_bar: Optional[float] = None, save_as: Optional[str] = None,
                     capture: Optional[Dict[str, Any]] = None, capture_id: Optional[str] = None) -> Dict[str, Any]:
    from .. import audio as A
    cap = {"capture_id": capture_id, "capture": capture} if capture is not None else {}
    if audio.shape[0] < sr * 0.2 or float(abs(audio).max(initial=0)) < 1e-5:
        return {"source": source, **cap, "silence": True,
                "error": "silence captured: check that Cubase plays and that its output is routed "
                         "to the listening device (see list_audio_inputs / README)."}
    rep = A.analyze(audio, sr, analyses or DEFAULT_ANALYSES, bpm_hint=bpm, target_lufs=target_lufs)
    rep["source"] = source
    rep.update(cap)
    if capture is not None and not capture.get("reliable", True):
        rep["warning"] = (f"the audio device dropped samples during the capture ({capture.get('overflows')} "
                          f"blocks: {', '.join(capture.get('status_flags') or [])}): levels and timing are not "
                          "reliable; mix tools refuse to act on it")
    if bpm and start_bar is not None:
        for c in rep.get("chords", []):
            c["bar"] = _bars_from_seconds(c["start_s"], bpm, start_bar)
    path = _export_dir() / (save_as or f"listen_{time.strftime('%Y%m%d_%H%M%S')}.wav")
    try:
        A.save_wav(str(path), audio, sr)
        rep["saved_wav"] = str(path)
    except Exception as e:  # soundfile missing
        rep["saved_wav"] = f"not saved: {e}"
    _last_listen.clear()
    _last_listen.update({"report": rep, "path": rep.get("saved_wav"), "audio": audio, "sr": sr, "bpm": bpm,
                         "start_bar": start_bar if start_bar is not None else 1.0, "id": capture_id})
    return rep


@tool
def list_audio_inputs() -> Dict[str, Any]:
    """Audio input devices the server can listen to. Devices flagged looks_like_loopback (BlackHole, VB-Cable,
    Stereo Mix...) can carry Cubase's output; microphones are used for transcribe_audio."""
    from .. import capture
    devs = capture.list_input_devices()
    try:
        default: Any = dict(capture.resolve_device(purpose="cubase"))
    except Exception as e:
        default = str(e)
    return {"inputs": devs, "cubase_listen_device": default,
            "hint": "Route a Cubase output bus to a loopback device (macOS: BlackHole; Windows: VB-Cable) "
                    "and set NEOCP_LISTEN_DEVICE to its name."}


@tool
def listen(seconds: float = 8.0, device: Optional[str] = None, analyses: Optional[List[str]] = None,
           target_lufs: float = -14.0) -> Dict[str, Any]:
    """Listen to whatever is coming in right now (does not touch the transport) and analyse it.
    analyses ⊆ loudness, dynamics, stereo, spectrum, tempo, key, chords, melody."""
    from .. import capture
    V.positive("seconds", seconds, 120.0)
    cid = _new_capture()
    audio, sr, cap = capture.record(seconds, device, purpose="input")
    bpm = None
    if current_bridge() and current_bridge().connected:
        bpm = current_bridge().transport.get("tempo")
    return _finish_analysis(audio, sr, f"input '{cap['name']}'", analyses, target_lufs, bpm,
                            capture=cap, capture_id=cid)


@tool
def listen_to_cubase(start_bar: float = 1.0, bars: float = 8.0, device: Optional[str] = None,
                     analyses: Optional[List[str]] = None, target_lufs: float = -14.0,
                     solo_track: Optional[TrackRef] = None, beats_per_bar: int = 4,
                     start_s: Optional[float] = None, seconds: Optional[float] = None) -> Dict[str, Any]:
    """Play a section of the project and LISTEN to it: moves the cursor to start_bar, plays `bars` bars (or
    start_s / seconds: project time in seconds, converted with the tempo; they win over the bars) while
    recording Cubase's output from the loopback device, stops and returns an objective report: LUFS / true
    peak / LRA, dynamics, stereo image, spectral balance and resonances, tempo, key, chords (with bar numbers)
    and mixing suggestions. solo_track listens to a single track (solo is restored afterwards)."""
    from .. import capture
    _check_span(start_bar, bars, start_s, seconds, beats_per_bar)
    V.finite("target_lufs", target_lufs, -70.0, 0.0)
    _check_listen_length(bars, seconds, beats_per_bar)
    cid = _new_capture()
    # the capture device is resolved and its stream opened before Cubase is touched: an unplugged or
    # ambiguous device changes nothing in the project
    rec = capture.Recorder(device, purpose="cubase")
    try:
        return _listen(rec, cid, start_bar, bars, analyses, target_lufs, solo_track, beats_per_bar, start_s, seconds)
    finally:
        rec.close()


def _solo_states(b: CubaseBridge, idx: Optional[int]) -> Tuple[Optional[List[str]], Optional[bool]]:
    """Solo state of the project by channel identity: (other soloed channels, solo of channel ``idx``).
    Channels are taken from DirectAccess in Project order, so a channel is its position there (the same
    absolute index NeoCP's track references resolve to), never its title: two tracks named alike stay two
    channels. The MIDI Remote bank must match that list slot by slot. Others = soloed channels at any other
    position (busses skipped); None when this cannot be established for every channel (no DirectAccess, an
    incomplete or mismatching list, an unreadable Solo)."""
    from .common import _bank_matches, _live_tracks
    try:
        live = _live_tracks(b)
    except CubaseError:
        return None, None
    if live is None or not _bank_matches(b, [c.get("title") or "" for c in live]):
        return None, None
    others: List[str] = []
    mine: Optional[bool] = None
    for i, c in enumerate(live):
        solo = c.get("solo")
        if solo is None:  # an older script without the flag: read the parameter of that channel
            try:
                prm = da(b).params(root="mixconsole", object_id=c["id"], filter="solo", limit=8)["params"]
            except CubaseError:
                prm = []
            vals = [x.get("value") for x in prm if str(x.get("title") or "").strip().lower() == "solo"]
            if len(vals) != 1 or not isinstance(vals[0], (int, float)):
                return None, None
            solo = vals[0] > 0.5
        if i == idx:
            mine = bool(solo)
        elif solo:
            others.append(f"{c.get('title')} (#{i})")
    return others, mine


def _play_through(b: CubaseBridge, start_bar: float, end_bar: float, seconds: float, bpm: float,
                  beats_per_bar: int, checks: Dict[str, Any],
                  samples: Optional[List[Tuple[float, float]]] = None) -> None:
    """Wait while the section plays and watch it every 50 ms: playback must stay on and the cursor must follow
    the elapsed time (constant tempo, as the bars-to-seconds conversion of the section assumes) from where it
    was when playback was confirmed. A stop, a jump back or a jump forward raises (the capture would not be
    the section). A cursor that cannot be read, or that falls behind the clock without jumping (a display that
    stopped updating), leaves played_through None: continuity is not established and mix tools refuse.
    samples (if given) receives every (monotonic time, cursor bar) read, for _section_bounds."""
    samples = samples if samples is not None else []
    bar_s = beats_per_bar * 60.0 / bpm
    rate = 1.0 / bar_s                 # bars per second
    ahead_tol = 0.35 * rate            # display jitter plus one idle cycle
    behind_tol = 0.6 * rate            # a display that lags more than this is not following playback
    back_tol = 0.1 * rate
    deadline = time.monotonic() + seconds + 0.25
    t0 = time.monotonic()
    anchor = _bar_of(b.transport.get("cursor"), beats_per_bar)
    if anchor is not None:
        samples.append((t0, anchor))
    uncertain: Optional[str] = None if anchor is not None else "the cursor position could not be read"
    # playback was confirmed within 1.5 s of the start: the cursor cannot be further than that past start_bar
    if anchor is not None and not (start_bar - back_tol <= anchor <= start_bar + 1.8 * rate):
        checks["played_through"] = False
        checks["playback_problem"] = f"playback started at bar {anchor:.2f}, not at {start_bar:g}"
        raise CubaseError(f"playback started at bar {anchor:.2f} instead of {start_bar:g}: the capture is not the "
                          "requested section")
    last = anchor
    while True:
        now = time.monotonic()
        if now >= deadline:
            break
        time.sleep(min(0.05, deadline - now))
        if not _flag(b, "transport.play"):
            checks["played_through"] = False
            checks["playback_problem"] = f"playback stopped at {b.transport.get('cursor')}"
            raise CubaseError("playback stopped before the end of the section: the capture is incomplete")
        cur = _bar_of(b.transport.get("cursor"), beats_per_bar)
        if cur is None:
            uncertain = "the cursor position could not be read during playback (Bars+Beats display)"
            continue
        if last is not None and cur < last - back_tol:
            checks["played_through"] = False
            checks["playback_problem"] = f"the cursor jumped back from bar {last:.2f} to {cur:.2f}"
            raise CubaseError(f"the cursor jumped back from bar {last:.2f} to {cur:.2f} during the capture (cycle "
                              "or a locate): the capture is not the requested section")
        last = cur
        samples.append((time.monotonic(), cur))
        if anchor is None:
            continue
        expected = anchor + (time.monotonic() - t0) * rate
        if cur > expected + ahead_tol:
            checks["played_through"] = False
            checks["playback_problem"] = (f"the cursor jumped forward to bar {cur:.2f} (playback time puts it at "
                                          f"{expected:.2f})")
            raise CubaseError(f"the cursor jumped forward to bar {cur:.2f} while playback time puts it at "
                              f"{expected:.2f} (a locate during the capture): part of the section was skipped")
        if cur < expected - behind_tol:
            uncertain = (f"the cursor fell behind playback time (bar {cur:.2f}, expected {expected:.2f}): "
                         "continuity could not be confirmed")
    checks["cursor_end_bar"] = None if last is None else round(last, 3)
    if uncertain is None and last is not None and last < end_bar - ahead_tol:
        uncertain = f"the cursor ended at bar {last:.2f}, before the end of the section ({end_bar:g})"
    checks["played_through"] = None if uncertain else True
    if uncertain:
        checks["playback_problem"] = uncertain


MIN_WINDOW_S = 0.5        # a measurement window shorter than this (or than half the section) is refused
MIN_WINDOW_FRACTION = 0.5


def _section_bounds(samples: List[Tuple[float, float]], start_bar: float, seconds: float, rate: float,
                    t_cmd: float, t_conf: float, first: Optional[Tuple[float, float]], latency_max: float,
                    sr: int, n: int) -> Dict[str, Any]:
    """The part of the recording that is certainly inside the requested section, with every timing
    uncertainty taken against it (all times on the time.monotonic() clock):

    * playback start s: not before the Play command was sent (t_cmd), not after Cubase reported playing
      (t_conf), and not after the earliest start the cursor implies (read time minus the bars played: a
      display can only lag, never lead). A late report or a lagging display only widens [s_lo, s_hi].
    * sound: reaches the capture device 0..latency_max after the transport plays it (NEOCP_LISTEN_LATENCY_MS).
    * the recording's first sample: taken at a time within ``first`` (PortAudio's ADC timestamp, or bounds).

    The section's sound lies in [s + A, s + A + seconds] for every such s and delay A, so the window that is
    certain is [s_hi + latency_max, s_lo + seconds], converted to sample indexes with the first-sample bound
    that is least favourable at each end. placed=False (and a reason) when that window is shorter than
    MIN_WINDOW_S or half the section, or does not fit in the recording: mix tools then refuse."""
    out: Dict[str, Any] = {"placed": False}
    if first is None:
        out["reason"] = "the recorder did not report when its first sample was taken"
        return out
    starts = [t - (bar - start_bar) / rate for t, bar in samples if bar > start_bar + 0.02 * rate]
    s_lo = t_cmd
    s_hi = min([t_conf] + starts)
    if s_hi < s_lo:  # the cursor implies a start before Play was sent: the cursor is not this playback
        out["reason"] = "the cursor implies playback began before Play was sent"
        return out
    w0, w1 = s_hi + latency_max, s_lo + seconds
    k0 = int(np.ceil((w0 - first[0]) * sr))
    k1 = int(np.floor((w1 - first[1]) * sr))
    out.update({"start_uncertainty_s": round(s_hi - s_lo, 3), "latency_allowance_s": round(latency_max, 3),
                "first_sample_uncertainty_s": round(first[1] - first[0], 4)})
    width = (k1 - k0) / sr
    if k0 < 0 or k1 > n:
        out["reason"] = "the recording does not hold the whole measurement window"
        return out
    if width < max(MIN_WINDOW_S, MIN_WINDOW_FRACTION * seconds):
        out["reason"] = (f"timing uncertainty leaves only {max(0.0, width):.2f} s of the {seconds:.2f} s section "
                         "certainly inside it")
        return out
    out.update({"placed": True, "from_s": round(k0 / sr, 3), "to_s": round(k1 / sr, 3),
                "measured_s": round(width, 3), "section_s": round(seconds, 3), "k": (k0, k1)})
    return out


def _listen(rec: Any, cid: str, start_bar: float, bars: float, analyses: Optional[List[str]], target_lufs: float,
            solo_track: Optional[TrackRef], beats_per_bar: int, start_s: Optional[float],
            seconds: Optional[float]) -> Dict[str, Any]:
    b = bridge()
    bpm = float(b.transport.get("tempo") or 120.0)
    start_bar, bars = _span_in_bars(b, start_bar, bars, start_s, seconds, beats_per_bar)
    seconds = bars * beats_per_bar * 60.0 / bpm
    if seconds > MAX_LISTEN_S:  # bars at the project tempo; the arguments alone were checked before
        raise ValueError(f"section too long ({seconds:.1f} s at {bpm:g} BPM; max {MAX_LISTEN_S:g} s)")
    solo_pre = None
    solo_idx: Optional[int] = None
    was_solo = None
    if solo_track is not None:
        solo_idx = _resolve_track(b, solo_track)
        solo_pre = _checked_prefix(b, solo_idx)
        was_solo = _flag(b, f"{solo_pre}.solo")
        if was_solo is None:
            raise CubaseError("the solo state of that track is unknown (Cubase has not reported it); nothing was changed")
    # what the capture can be trusted for: every step below must be confirmed by Cubase
    checks: Dict[str, Any] = {"positioned": False, "playing": False, "played_through": None,
                              "solo_confirmed": None if solo_pre is None else False, "cycle_off": None}
    cycle_was = _flag(b, "transport.cycle")
    audio = sr = None
    started = False
    t_rec = t_cmd = t_conf = time.monotonic()
    samples: List[Tuple[float, float]] = []
    from .. import config
    latency_max = config.listen_latency_s()
    failure: Optional[BaseException] = None
    try:  # solo is the first change: everything after it runs inside the restore scope
        if solo_pre is not None:
            b.set_flag(f"{solo_pre}.solo", True)  # raises unless Cubase reports it
            checks["solo_confirmed"] = True
        # by channel identity: the channel at solo_idx must be the one Cubase reports soloed, and no other
        others, mine = _solo_states(b, solo_idx)
        checks["other_solos"] = others
        if solo_idx is not None:
            checks["solo_identity"] = mine  # True: Cubase reports exactly this channel soloed
        if _flag(b, "transport.play"):
            transport.__wrapped__("stop")
        if cycle_was:  # an active cycle would loop back inside or before the section
            b.set_flag("transport.cycle", False)
        checks["cycle_off"] = None if cycle_was is None else True
        _locate_verified(b, "cursor", start_bar, beats_per_bar=beats_per_bar)
        checks["positioned"] = True
        time.sleep(0.15)
        rec.start()
        started = True
        t_rec = time.monotonic()
        t_cmd = time.monotonic()  # playback cannot start before this
        b.set("transport.play", 1.0)
        if not b.wait_for(lambda: bool(_flag(b, "transport.play")), 1.5):
            raise CubaseError("Cubase did not report playback within 1.5 s: nothing usable was captured")
        t_conf = time.monotonic()  # nor after this
        checks["playing"] = True
        _play_through(b, start_bar, start_bar + bars, seconds, bpm, beats_per_bar, checks, samples)
    except BaseException as e:  # noqa: BLE001 - reported after every cleanup step ran
        failure = e
    finally:
        cleanup = Cleanup()

        def stop() -> None:
            b.press("transport.stop")
            if not b.wait_for(lambda: _flag(b, "transport.play") is False, 2.0):
                raise CubaseError("Cubase still reports playback after stop")
        cleanup.run("stop", stop)

        def close() -> None:
            nonlocal audio, sr
            audio, sr = rec.stop()
        if started:
            cleanup.run("recorder", close)
        if solo_pre is not None and not was_solo:
            cleanup.run("solo", lambda: b.set_flag(f"{solo_pre}.solo", False))
        if cycle_was:
            # Cubase reports cycle on again later than 1 s (seen live), hence the longer wait
            cleanup.run("cycle", lambda: b.set_flag("transport.cycle", True, timeout=3.0))
    if failure is not None or audio is None:
        if failure is not None and not isinstance(failure, Exception):
            raise failure
        msg = str(failure) if failure is not None else "the recording could not be read"
        raise OperationError(f"listen_to_cubase failed: {msg}",
                             {"capture_checks": checks, **({"cleanup_problems": cleanup.problems}
                                                            if cleanup.problems else {})})
    # cut out the part of the recording that is certainly inside the requested section (every timing
    # uncertainty counted against it); without one the whole recording is analysed and mix tools refuse
    fsb = getattr(rec, "first_sample_bounds", None)
    first = fsb() if fsb else (t_rec, t_rec)  # test doubles without the method start exactly at start()
    sb = _section_bounds(samples, start_bar, seconds, bpm / 60.0 / beats_per_bar, t_cmd, t_conf, first,
                         latency_max, sr, audio.shape[0])
    k = sb.pop("k", None)
    if k is not None:
        audio = audio[k[0]:k[1]]
    checks["section_bounds"] = sb if sb.get("placed") else None
    if not sb.get("placed"):
        checks["section_problem"] = sb.get("reason")
    checks["cleanup_problems"] = cleanup.problems
    rep = _finish_analysis(audio, sr, f"Cubase bars {start_bar}-{start_bar + bars} via '{rec.device_name}'",
                           analyses, target_lufs, bpm, start_bar, capture=rec.describe(), capture_id=cid)
    rep["capture_checks"] = checks
    rep["project_tempo"] = bpm
    if solo_track is not None:
        rep["soloed_track"] = (b.objects.get(solo_pre) or {}).get("title")
    if cleanup.problems:
        rep["problems"] = cleanup.problems
    return rep


@tool
def listen_to_meters(seconds: float = 8.0, start_bar: Optional[float] = None, interval: float = 0.05) -> Dict[str, Any]:
    """Zero-setup listening: plays (from start_bar if given) and samples every track's VU meter, reporting per
    track average/peak level (Cubase normalized meter scale 0..1), clip flags and which tracks dominate the mix.
    Needs no audio routing."""
    V.positive("seconds", seconds, 120.0)
    V.finite("interval", interval, 0.01, 5.0)
    V.optional_finite("start_bar", start_bar, 1.0)
    b = bridge()
    started = False
    if start_bar is not None:
        _locate(b, "cursor", start_bar)
    if not _flag(b, "transport.play"):
        b.set("transport.play", 1.0)
        started = True
    samples: Dict[str, List[float]] = {}
    clips: Dict[str, bool] = {}
    end = time.monotonic() + min(seconds, 120.0)
    try:
        time.sleep(0.2)
        while time.monotonic() < end:
            for sid, v in b.request("meters")["slots"]:
                key = b.key_of(sid)
                if not key:
                    continue
                pre, _, kind = key.partition(".")
                name = (b.objects.get(pre) or {}).get("title")
                if not name or v is None:
                    continue
                if kind == "meter":
                    samples.setdefault(f"{pre}|{name}", []).append(float(v))
                elif kind == "meterclip" and v > 0.5:
                    clips[name] = True
            time.sleep(interval)
    finally:
        if started:
            b.set("transport.stop", 1.0)
            time.sleep(0.05)
            b.set("transport.stop", 0.0)
    rows = []
    for k, vals in samples.items():
        pre, name = k.split("|", 1)
        arr = sorted(vals)
        rows.append({"track": name, "bus": pre.startswith("io"), "avg": round(sum(arr) / len(arr), 3),
                     "p95": round(arr[int(len(arr) * 0.95) - 1 if len(arr) > 1 else 0], 3), "max": round(arr[-1], 3),
                     "silent": arr[-1] < 0.01, "clipped": clips.get(name, False)})
    rows.sort(key=lambda r: -r["avg"])
    tracks = [r for r in rows if not r["bus"]]
    notes = []
    if tracks:
        top = tracks[0]
        if len(tracks) > 1 and top["avg"] > 1.5 * max(tracks[1]["avg"], 1e-6):
            notes.append(f"'{top['track']}' dominates the mix (avg {top['avg']} vs next {tracks[1]['avg']}).")
        notes += [f"'{r['track']}' clipped." for r in rows if r["clipped"]]
        notes += [f"'{r['track']}' was silent." for r in tracks if r["silent"]]
    return {"samples_per_track": len(next(iter(samples.values()), [])), "levels": rows, "notes": notes}


@tool
def analyze_audio_file(path: str, analyses: Optional[List[str]] = None, target_lufs: float = -14.0,
                       max_seconds: float = 600.0) -> Dict[str, Any]:
    """Analyse an audio file (exported mixdown, stem, reference track, bounce): loudness, true peak, dynamics,
    stereo, spectrum, tempo, key, chords, optional melody transcription and suggestions. Loudness and peaks
    always cover the whole file; the other analyses the first max_seconds (see coverage)."""
    from .. import audio as A
    V.positive("max_seconds", max_seconds)
    V.finite("target_lufs", target_lufs, -70.0, 0.0)
    p = os.path.expanduser(path)
    rep = A.analyze_file(p, analyses or DEFAULT_ANALYSES, target_lufs, max_seconds)
    rep["source"] = p
    return rep


@tool
def compare_to_reference(reference_path: str, mix_path: Optional[str] = None) -> Dict[str, Any]:
    """Compare your mix with a reference track (loudness, dynamics, width, band balance) and get EQ/level
    suggestions. mix_path defaults to the last thing heard with listen / listen_to_cubase."""
    from .. import audio as A
    mix_src: Any = mix_path
    what = ["loudness", "dynamics", "stereo", "spectrum"]
    if mix_path:
        mine = A.analyze_file(os.path.expanduser(mix_path), what)
    elif _last_listen.get("report"):
        mine = _last_listen["report"]
        mix_src = _last_listen.get("id")
    else:
        raise ValueError("give mix_path or listen to Cubase first")
    ref = A.analyze_file(os.path.expanduser(reference_path), what)
    return {"mix_source": mix_src, "mix_minus_reference": A.compare(mine, ref),
            "coverage": {"mix": mine.get("coverage"), "reference": ref.get("coverage")},
            "mix": {k: mine.get(k) for k in ("loudness", "stereo")},
            "reference": {k: ref.get(k) for k in ("loudness", "stereo")}}
