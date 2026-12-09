"""Audio capture ("listening") through any input device, using sounddevice (PortAudio).

To hear Cubase, route its output into a loopback device:
* macOS: BlackHole 2ch (free). In Cubase Studio > Audio Connections > Outputs add a bus on
  BlackHole, or make a Multi-Output Device (speakers + BlackHole) in Audio MIDI Setup.
* Windows: VB-Audio Virtual Cable, or "Stereo Mix" if your card has it; Cubase's ASIO driver
  usually owns the hardware, so a virtual cable bus in Cubase is the reliable route.
* Any OS: a microphone input works too (humming / playing an instrument).
Set NEOCP_LISTEN_DEVICE to a device name (or id) to choose the input that carries Cubase; without it the only
input whose name marks a loopback is used, and the system default input never is (it is usually a microphone).
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

DEFAULT_HINTS = ("blackhole", "loopback", "cable output", "vb-audio", "stereo mix", "soundflower", "monitor of")


def _sd():
    try:
        import sounddevice as sd
    except Exception as e:  # pragma: no cover - depends on system PortAudio
        raise RuntimeError(f"audio capture needs 'sounddevice' + PortAudio ({e}). pip install 'neocp'") from e
    return sd


def list_input_devices() -> List[Dict[str, Any]]:
    sd = _sd()
    out = []
    for i, d in enumerate(sd.query_devices()):
        if d.get("max_input_channels", 0) > 0:
            api = sd.query_hostapis(d["hostapi"])["name"]
            out.append({"id": i, "name": d["name"], "channels": d["max_input_channels"], "api": api,
                        "default_samplerate": d["default_samplerate"],
                        "looks_like_loopback": any(h in d["name"].lower() for h in DEFAULT_HINTS)})
    return out


class CaptureDevice(dict):
    """The device a capture uses: id, name, api, source (argument | NEOCP_LISTEN_DEVICE | loopback_name |
    system_default) and verified (chosen on purpose or recognised as a loopback, never a silent fallback)."""


def _names(devs: List[Dict[str, Any]]) -> List[str]:
    return [f"{d['id']}: {d['name']} ({d['api']})" for d in devs]


# one physical input shows up once per Windows host API (MME truncates names to 31 characters); the same sound
# reaches all of them, so such a group is one device, opened through the API with the best capture timestamps
API_PREFERENCE = ("Windows WASAPI", "MME", "Windows DirectSound", "Core Audio", "ALSA", "JACK Audio Connection Kit")


def _one_device(devs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The entry to open when ``devs`` are one input seen through different host APIs (every name a prefix of
    the longest one, each API once), else None."""
    if not devs:
        return None
    longest = max((d["name"].strip().lower() for d in devs), key=len)
    apis = [d.get("api") for d in devs]
    if len(set(apis)) != len(apis) or not all(longest.startswith(d["name"].strip().lower()) for d in devs):
        return None

    def rank(d: Dict[str, Any]) -> int:
        return API_PREFERENCE.index(d.get("api")) if d.get("api") in API_PREFERENCE else len(API_PREFERENCE)
    return min(devs, key=lambda d: (rank(d), d["id"]))


def _match(devs: List[Dict[str, Any]], want: str, source: str) -> CaptureDevice:
    w = str(want).strip()
    if w.isdigit():
        d = next((x for x in devs if x["id"] == int(w)), None)
        if d is None:
            raise RuntimeError(f"no input device with id {w}. Inputs: {_names(devs)}")
        return CaptureDevice(id=d["id"], name=d["name"], api=d["api"], source=source, verified=True)
    exact = [d for d in devs if d["name"].lower() == w.lower()]
    hits = exact or [d for d in devs if w.lower() in d["name"].lower()]
    if not hits:
        raise RuntimeError(f"no input device matching '{w}'. Inputs: {[d['name'] for d in devs]}")
    d = hits[0] if len(hits) == 1 else _one_device(hits)
    if d is None:
        raise RuntimeError(f"'{w}' matches {len(hits)} input devices ({_names(hits)}): "
                           "give the exact name or the id")
    return CaptureDevice(id=d["id"], name=d["name"], api=d["api"], source=source, verified=True)


def resolve_device(device: Optional[str] = None, purpose: str = "cubase") -> CaptureDevice:
    """The input to capture from. An explicit device (argument, else NEOCP_LISTEN_DEVICE) must match exactly
    one input (one physical input listed under several host APIs counts once: see API_PREFERENCE). Without one: purpose='cubase' (listening to Cubase's output) takes the only input whose name
    marks a loopback and refuses when there is none or more than one: the system default input is usually a
    microphone, and analysing it as Cubase's output would steer mix changes by unrelated sound.
    purpose='input' (humming, an instrument, the room) may use the system default input."""
    if purpose not in ("cubase", "input"):
        raise ValueError("purpose must be cubase or input")
    devs = list_input_devices()
    if device is not None and str(device).strip():
        return _match(devs, device, "argument")
    env = os.environ.get("NEOCP_LISTEN_DEVICE")
    if env and env.strip():
        return _match(devs, env, "NEOCP_LISTEN_DEVICE")
    if purpose == "cubase":
        loops = [d for d in devs if d["looks_like_loopback"]]
        d = loops[0] if len(loops) == 1 else _one_device(loops)
        if d is not None:
            return CaptureDevice(id=d["id"], name=d["name"], api=d["api"], source="loopback_name", verified=True)
        if loops:
            raise RuntimeError(f"several loopback inputs ({[d['name'] for d in loops]}): set NEOCP_LISTEN_DEVICE "
                               "or pass device= to choose the one Cubase plays into")
        raise RuntimeError("no loopback input found to hear Cubase (BlackHole, VB-Cable, Stereo Mix...): route a "
                           "Cubase output to one and set NEOCP_LISTEN_DEVICE, or pass device= explicitly. The "
                           "system default input (usually a microphone) is not used for this.")
    return CaptureDevice(id=None, name="system default input", api=None, source="system_default", verified=False)


class Recorder:
    """Non-blocking recorder: start(), then stop() returns (audio, samplerate). After stop(), overflows counts
    the blocks PortAudio flagged (input overflow / dropped samples) and status_flags names the flags seen:
    such a capture has gaps and must not be trusted for levels or timing."""

    def __init__(self, device: Optional[str] = None, samplerate: Optional[int] = None, channels: int = 2,
                 purpose: str = "cubase"):
        sd = _sd()
        self.device = resolve_device(device, purpose)
        self.device_id, self.device_name = self.device["id"], self.device["name"]
        info = sd.query_devices(self.device_id, "input")
        self.sr = int(samplerate or info["default_samplerate"])
        self.channels = max(1, min(channels, int(info["max_input_channels"])))
        self._chunks: List[np.ndarray] = []
        self._lock = threading.Lock()
        self.overflows = 0
        self.status_flags: List[str] = []
        self._started_at: Optional[float] = None    # time.monotonic() when start() was called
        # first callback: (stream-clock age of its first sample, or None; time.monotonic() in the callback; frames)
        self._first: Optional[Tuple[Optional[float], float, int]] = None
        self._stream = sd.InputStream(device=self.device_id, samplerate=self.sr, channels=self.channels,
                                      dtype="float32", callback=self._cb)

    def _cb(self, indata, frames, time_info, status):
        now = time.monotonic()
        with self._lock:
            if self._first is None:
                # PortAudio's stream clock: the first sample was taken (cur - adc) before the callback's
                # currentTime, and that moment came no later than this Python timestamp (the callback may run
                # late, by an unknown amount). So it only gives a latest time for the first sample, never an
                # exact one; 0 or missing means the host API does not report it
                adc = getattr(time_info, "inputBufferAdcTime", 0.0) or 0.0
                cur = getattr(time_info, "currentTime", 0.0) or 0.0
                ago = (cur - adc) if adc and cur and cur >= adc else None
                self._first = (ago, now, int(frames))
            if status:
                self.overflows += 1
                for flag in ("input_overflow", "input_underflow", "output_overflow", "output_underflow",
                             "priming_output"):
                    if getattr(status, flag, False) and flag not in self.status_flags:
                        self.status_flags.append(flag)
                if not self.status_flags:
                    self.status_flags.append(str(status))
            self._chunks.append(indata.copy())

    def start(self) -> "Recorder":
        self._started_at = time.monotonic()
        try:
            self._stream.start()
        except BaseException:
            self.close()
            raise
        return self

    def close(self) -> None:
        """Stop and close the stream; safe to call more than once, started or not."""
        st, self._stream = self._stream, None
        if st is None:
            return
        try:
            st.stop()
        finally:
            st.close()

    def stop(self) -> Tuple[np.ndarray, int]:
        self.close()
        with self._lock:
            audio = np.concatenate(self._chunks) if self._chunks else np.zeros((0, self.channels), np.float32)
        return audio, self.sr

    def first_sample_bounds(self) -> Optional[Tuple[float, float]]:
        """When the first captured sample was taken, as (earliest, latest) on the time.monotonic() clock, never
        a single point: the two clocks are not read at the same instant. Earliest: the moment the stream was
        started (nothing is captured before). Latest: the first callback's own time minus the audio it
        delivered, tightened by PortAudio's ADC timestamp (the sample is at least currentTime - adc old at the
        callback). A late callback only moves the latest bound later, i.e. widens the interval, so it can
        never place the samples later than they were. None before any audio."""
        with self._lock:
            first = self._first
        if first is None or self._started_at is None:
            return None
        ago, cb, frames = first
        hi = cb - frames / float(self.sr)
        if ago is not None:
            hi = min(hi, cb - ago)
        return self._started_at, max(self._started_at, hi)

    def describe(self) -> Dict[str, Any]:
        """What was captured from, and whether the capture is complete."""
        return {**self.device, "overflows": self.overflows, "status_flags": list(self.status_flags),
                "reliable": self.overflows == 0}


def record(seconds: float, device: Optional[str] = None, samplerate: Optional[int] = None,
           purpose: str = "input") -> Tuple[np.ndarray, int, Dict[str, Any]]:
    """Record `seconds` (0 < seconds <= 600) and return (audio, samplerate, capture description)."""
    import time
    from . import validate as V
    seconds = V.positive("seconds", seconds, 600.0)
    r = Recorder(device, samplerate, purpose=purpose)
    try:
        r.start()
        time.sleep(seconds)
        audio, sr = r.stop()
    finally:
        r.close()
    return audio, sr, r.describe()
