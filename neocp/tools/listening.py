"""Listening to Cubase output and analysing audio files."""
from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional, Tuple

from .. import validate as V
from ..app import TrackRef, bridge, current_bridge, tool
from ..bridge import CubaseBridge, CubaseError
from ..clients.mixer import _flag
from ..clients.transport import _locate, _locate_verified
from ..outcome import Cleanup, OperationError
from .common import _export_dir, _resolve_track, _track_control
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
        return {"source": source, **cap,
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
    cid = _new_capture()
    # the capture device is resolved and its stream opened before Cubase is touched: an unplugged or
    # ambiguous device changes nothing in the project
    rec = capture.Recorder(device, purpose="cubase")
    try:
        return _listen(rec, cid, start_bar, bars, analyses, target_lufs, solo_track, beats_per_bar, start_s, seconds)
    finally:
        rec.close()


def _other_solos(b: CubaseBridge, solo_pre: Optional[str]) -> Optional[List[str]]:
    """Tracks of the visible bank, other than solo_pre, that Cubase reports soloed (None: a state is unknown)."""
    out = []
    for c in b.bank_channels():
        pre = f"ch{c['bank_slot']}"
        if pre == solo_pre:
            continue
        v = _flag(b, f"{pre}.solo")
        if v is None:
            return None
        if v:
            out.append(c["name"])
    return out


def _listen(rec: Any, cid: str, start_bar: float, bars: float, analyses: Optional[List[str]], target_lufs: float,
            solo_track: Optional[TrackRef], beats_per_bar: int, start_s: Optional[float],
            seconds: Optional[float]) -> Dict[str, Any]:
    b = bridge()
    bpm = float(b.transport.get("tempo") or 120.0)
    start_bar, bars = _span_in_bars(b, start_bar, bars, start_s, seconds, beats_per_bar)
    seconds = bars * beats_per_bar * 60.0 / bpm
    if seconds > 300:
        raise ValueError("section too long (max 300 s)")
    solo_pre = None
    was_solo = None
    if solo_track is not None:
        solo_pre = _track_control(b, solo_track)
        was_solo = _flag(b, f"{solo_pre}.solo")
        if was_solo is None:
            raise CubaseError("the solo state of that track is unknown (Cubase has not reported it); nothing was changed")
    # what the capture can be trusted for: every step below must be confirmed by Cubase
    checks: Dict[str, Any] = {"positioned": False, "playing": False, "solo_confirmed": None if solo_pre is None else False}
    audio = sr = None
    started = False
    t_rec = t_play = time.monotonic()
    failure: Optional[BaseException] = None
    try:  # solo is the first change: everything after it runs inside the restore scope
        if solo_pre is not None:
            b.set_flag(f"{solo_pre}.solo", True)  # raises unless Cubase reports it
            checks["solo_confirmed"] = True
        checks["other_solos"] = _other_solos(b, solo_pre)
        if _flag(b, "transport.play"):
            transport.__wrapped__("stop")
        _locate_verified(b, "cursor", start_bar, beats_per_bar=beats_per_bar)
        checks["positioned"] = True
        time.sleep(0.15)
        rec.start()
        started = True
        t_rec = time.monotonic()
        t_play = t_rec
        b.set("transport.play", 1.0)
        if not b.wait_for(lambda: bool(_flag(b, "transport.play")), 1.5):
            raise CubaseError("Cubase did not report playback within 1.5 s: nothing usable was captured")
        checks["playing"] = True
        t_play = time.monotonic()
        time.sleep(seconds + 0.25)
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
    if failure is not None or audio is None:
        if failure is not None and not isinstance(failure, Exception):
            raise failure
        msg = str(failure) if failure is not None else "the recording could not be read"
        raise OperationError(f"listen_to_cubase failed: {msg}",
                             {"capture_checks": checks, **({"cleanup_problems": cleanup.problems}
                                                            if cleanup.problems else {})})
    # trim the part captured before playback started (keep 50 ms of margin)
    lead = max(0.0, t_play - t_rec - 0.05)
    audio = audio[int(lead * sr):]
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
