"""The one loudness and true-peak meter of NeoCP (ITU-R BS.1770-4 / EBU R 128, EBU Tech 3341/3342).

Every tool that reports LUFS, LRA or dBTP uses LoudnessMeter: whole arrays (audio.loudness) and files read
block by block (export, voice) give the same numbers, because the filters keep their state across blocks.

* K-weighting: the two BS.1770 biquads (pre-filter shelf and RLB high-pass), derived for any sample rate
  from their analog prototypes. They are applied as their impulse response (computed once per rate by the
  exact recursion, cut where the remaining tail energy is below 1e-12 of the total, i.e. far below the
  0.1 LU tolerance) with an FFT convolution that carries the previous input samples over to the next
  block: a causal, stateful filter, identical whatever the block size.
* Gating: 400 ms blocks every 100 ms, absolute gate -70 LUFS, relative gate -10 LU (integrated);
  3 s blocks every 100 ms, -70 LUFS and -20 LU, 10th to 95th percentile (loudness range, EBU Tech 3342).
* True peak: 4x oversampling with a windowed-sinc polyphase interpolator (48 taps per phase, Kaiser beta 8),
  history kept across blocks, the end padded with silence, every requested sample scanned. A block is
  skipped only when its sample peak times the interpolator's largest gain (sum of |taps|) cannot exceed the
  peak already found, which is a proof, not an estimate.
* Silence and short input: integrated loudness is None when no 400 ms block is above the absolute gate or
  the input is shorter than one block (reason in "note"); LRA is None with fewer than two gated 3 s blocks.
* Channel layouts: mono, stereo, 5.0 (L R C Ls Rs) and 5.1 (L R C LFE Ls Rs, LFE not counted). Other channel
  counts are refused (UnsupportedLayout) instead of guessing the weights.
"""
from __future__ import annotations

import math
from functools import lru_cache
from typing import Any, Dict, List, Optional

import numpy as np

ABS_GATE = -70.0
TP_FACTOR = 4
TP_TAPS = 48          # taps per phase
TP_BETA = 8.0


class UnsupportedLayout(ValueError):
    pass


def channel_weights(channels: int) -> np.ndarray:
    if channels == 1:
        return np.array([1.0])
    if channels == 2:
        return np.array([1.0, 1.0])
    if channels == 5:
        return np.array([1.0, 1.0, 1.0, 1.41, 1.41])
    if channels == 6:
        return np.array([1.0, 1.0, 1.0, 0.0, 1.41, 1.41])
    raise UnsupportedLayout(f"{channels} channels: loudness is measured for mono, stereo, 5.0 and 5.1 only")


def _biquads(sr: int):
    """BS.1770 pre-filter (high shelf) and RLB high-pass for sample rate sr: [(b, a), (b, a)]."""
    G, Q, fc = 3.99984385397, 0.7071752369554193, 1681.9744509555319
    K = math.tan(math.pi * fc / sr)
    Vh = 10 ** (G / 20)
    Vb = Vh ** 0.4996667741545416
    a0 = 1 + K / Q + K * K
    b1 = [(Vh + Vb * K / Q + K * K) / a0, 2 * (K * K - Vh) / a0, (Vh - Vb * K / Q + K * K) / a0]
    a1 = [1.0, 2 * (K * K - 1) / a0, (1 - K / Q + K * K) / a0]
    Q2, fc2 = 0.5003270373238773, 38.13547087602444
    K = math.tan(math.pi * fc2 / sr)
    a0 = 1 + K / Q2 + K * K
    a2 = [1.0, 2 * (K * K - 1) / a0, (1 - K / Q2 + K * K) / a0]
    b2 = [1.0, -2.0, 1.0]
    return [(b1, a1), (b2, a2)]


def _iir(b, a, x: List[float]) -> List[float]:
    y: List[float] = []
    x1 = x2 = y1 = y2 = 0.0
    for v in x:
        o = b[0] * v + b[1] * x1 + b[2] * x2 - a[1] * y1 - a[2] * y2
        x2, x1, y2, y1 = x1, v, y1, o
        y.append(o)
    return y


@lru_cache(maxsize=8)
def k_filter_ir(sr: int) -> np.ndarray:
    """Impulse response of the K-weighting filter at sr, long enough that the cut tail is < 1e-12 of its energy."""
    n = int(sr * 0.5)
    h = [1.0] + [0.0] * (n - 1)
    for b, a in _biquads(sr):
        h = _iir(b, a, h)
    ir = np.array(h)
    e = np.cumsum((ir ** 2)[::-1])[::-1]          # energy from each sample to the end
    keep = int(np.argmax(e < e[0] * 1e-12)) or n
    return ir[:max(keep, 64)]


def k_filter_response(freqs: np.ndarray, sr: int) -> np.ndarray:
    """|H(f)| of the K-weighting filter (for spectral weighting, e.g. per-frame levels in voice analysis)."""
    z = np.exp(-1j * 2 * np.pi * np.asarray(freqs) / sr)
    h = np.ones_like(z)
    for b, a in _biquads(sr):
        h = h * (b[0] + b[1] * z + b[2] * z ** 2) / (a[0] + a[1] * z + a[2] * z ** 2)
    return np.abs(h)


def _conv_valid(x: np.ndarray, h: np.ndarray, seg: int = 1 << 15) -> np.ndarray:
    """'valid' linear convolution of x (n, ch) with h, per channel: n - len(h) + 1 outputs. Long inputs use
    overlap-save in FFT segments of `seg` samples (exact up to float rounding)."""
    n, m = x.shape[0], len(h)
    N = n - m + 1
    if N <= 0:
        return np.zeros((0, x.shape[1]))
    if n * m < 500_000:
        return np.stack([np.convolve(x[:, c], h, mode="valid") for c in range(x.shape[1])], axis=1)
    while seg < 4 * m:
        seg *= 2
    step = seg - m + 1
    S = -(-N // step)
    pad = np.zeros(((S - 1) * step + seg - n, x.shape[1])) if (S - 1) * step + seg > n else None
    xp = x if pad is None else np.concatenate([x, pad])
    idx = (np.arange(S) * step)[:, None] + np.arange(seg)[None, :]
    H = np.fft.rfft(h, seg)
    out = np.empty((N, x.shape[1]))
    for c in range(x.shape[1]):
        y = np.fft.irfft(np.fft.rfft(xp[idx, c], axis=1) * H, seg, axis=1)[:, m - 1:]
        out[:, c] = y.reshape(-1)[:N]
    return out


@lru_cache(maxsize=4)
def _tp_phases() -> np.ndarray:
    """Interpolators for the 3 positions between samples, as convolution kernels (reversed taps), DC gain 1."""
    out = []
    half = TP_TAPS // 2
    k = np.arange(-half + 1, half + 1)
    win = np.kaiser(TP_TAPS, TP_BETA)
    for ph in range(1, TP_FACTOR):
        h = np.sinc(k - ph / TP_FACTOR) * win
        out.append(h / h.sum())
    return np.array(out)


class TruePeak:
    """Streaming true peak: y(n + p/4) = sum_k x(n + k) h_p(k), k = -23..24; history and look-ahead are kept."""

    def __init__(self, channels: int) -> None:
        self.ph = _tp_phases()
        self.gain = float(np.max(np.abs(self.ph).sum(axis=1)))   # largest output for a peak-1 input
        self.half = TP_TAPS // 2
        self.hist = np.zeros((TP_TAPS - 1, channels))
        self.peak = 0.0
        self.skipped = 0                     # chunks proven unable to hold a higher peak

    CHUNK = 2048

    def feed(self, x: np.ndarray) -> None:
        if x.shape[0] == 0:
            return
        x = np.asarray(x, dtype=np.float64)
        self.peak = max(self.peak, float(np.max(np.abs(x))))
        buf = np.concatenate([self.hist, x])
        self.hist = buf[-(TP_TAPS - 1):]
        n_out = buf.shape[0] - (TP_TAPS - 1)
        # output j (between buf[j+23] and buf[j+24]) depends on buf[j : j+48]; per chunk of outputs the largest
        # possible value is max|inputs| * gain: chunks that cannot beat the peak found so far are not computed
        C = self.CHUNK
        nch = -(-n_out // C)
        a = np.abs(buf).max(axis=1)
        a = np.concatenate([a, np.zeros(nch * C + TP_TAPS - len(a))])
        cmax = a[:nch * C].reshape(nch, C).max(axis=1)
        tail = a[C:C * nch + TP_TAPS - 1]
        nxt = np.concatenate([tail, np.zeros(nch * C - len(tail))]).reshape(nch, C)[:, :TP_TAPS - 1].max(axis=1)
        bound = np.maximum(cmax, nxt) * self.gain
        order = np.argsort(-bound)
        for k, c in enumerate(order):
            if bound[c] <= self.peak:
                self.skipped += nch - k
                break
            lo, hi = c * C, min(n_out, (c + 1) * C)
            seg = buf[lo:hi + TP_TAPS - 1]
            for h in self.ph:
                for ch in range(seg.shape[1]):
                    y = np.convolve(seg[:, ch], h[::-1], mode="valid")
                    if y.size:
                        self.peak = max(self.peak, float(np.max(np.abs(y))))

    def finish(self) -> float:
        self.feed(np.zeros((self.half, self.hist.shape[1])))  # the signal ends in silence
        return self.peak


class LoudnessMeter:
    """feed() blocks of (frames, channels) float audio in order, then result()."""

    def __init__(self, sr: int, channels: int) -> None:
        if sr <= 0:
            raise ValueError("sample rate must be positive")
        self.sr = int(sr)
        self.w = channel_weights(channels)
        self.ir = k_filter_ir(self.sr)
        self.hist = np.zeros((len(self.ir) - 1, channels))
        self.step = self.sr / 10.0                      # 100 ms in samples (may be fractional, e.g. 44.1k)
        self.sub: List[float] = []                      # mean weighted square per 100 ms
        self._acc = 0.0
        self._acc_n = 0
        self._next_edge = self.step
        self.frames = 0
        self.sample_peak = 0.0
        self.tp = TruePeak(channels)
        self._result: Optional[Dict[str, Any]] = None

    def feed(self, x: np.ndarray) -> None:
        x = np.asarray(x, dtype=np.float64)
        if x.ndim == 1:
            x = x[:, None]
        if x.shape[1] != len(self.w):
            raise ValueError("channel count changed between blocks")
        if x.shape[0] == 0:
            return
        buf = np.concatenate([self.hist, x])
        kw = _conv_valid(buf, self.ir)                  # causal K-weighting (convolution with the IR), state in hist
        self.hist = buf[-(len(self.ir) - 1):]
        sq = (kw ** 2) @ self.w
        cs = np.concatenate([[0.0], np.cumsum(sq)])
        start = self.frames
        end = start + len(sq)
        pos = start
        while self._next_edge <= end:
            edge = int(round(self._next_edge))
            self._acc += cs[edge - start] - cs[pos - start]
            self._acc_n += edge - pos
            self.sub.append(self._acc / max(self._acc_n, 1))
            self._acc, self._acc_n = 0.0, 0
            pos = edge
            self._next_edge += self.step
        self._acc += cs[end - start] - cs[pos - start]
        self._acc_n += end - pos
        self.frames = end
        self.sample_peak = max(self.sample_peak, float(np.max(np.abs(x))))
        self.tp.feed(x)

    @staticmethod
    def _lufs(ms: np.ndarray) -> np.ndarray:
        return -0.691 + 10 * np.log10(np.maximum(ms, 1e-30))

    def result(self) -> Dict[str, Any]:
        if self._result is not None:
            return self._result
        sub = np.array(self.sub)
        cs = np.concatenate([[0.0], np.cumsum(sub)])
        out: Dict[str, Any] = {"integrated_lufs": None, "momentary_max_lufs": None, "short_term_max_lufs": None,
                               "loudness_range_lu": None}
        notes = []
        if len(sub) >= 4:
            mom = (cs[4:] - cs[:-4]) / 4
            ml = self._lufs(mom)
            out["momentary_max_lufs"] = round(float(ml.max()), 2)
            g = mom[ml > ABS_GATE]
            if g.size:
                rel = float(self._lufs(np.array([g.mean()]))[0]) - 10
                g2 = g[self._lufs(g) > rel]
                out["integrated_lufs"] = round(float(self._lufs(np.array([g2.mean()]))[0]), 2)
            else:
                notes.append("silence: no 400 ms block above -70 LUFS")
        else:
            notes.append("shorter than one 400 ms gating block: no integrated loudness")
        if len(sub) >= 30:
            st = (cs[30:] - cs[:-30]) / 30
            sl = self._lufs(st)
            out["short_term_max_lufs"] = round(float(sl.max()), 2)
            sg = st[sl > ABS_GATE]
            if sg.size >= 2:
                rel = float(self._lufs(np.array([sg.mean()]))[0]) - 20
                s2 = np.sort(self._lufs(sg)[self._lufs(sg) > rel])
                if s2.size >= 2:
                    out["loudness_range_lu"] = round(float(np.percentile(s2, 95) - np.percentile(s2, 10)), 2)
        tp = self.tp.finish()
        out["sample_peak_dbfs"] = _db(self.sample_peak)
        out["true_peak_dbtp"] = _db(tp)
        if notes:
            out["note"] = "; ".join(notes)
        self._result = out
        return out


def _db(x: float) -> Optional[float]:
    return round(20 * math.log10(x), 2) if x > 0 else None


def measure_array(audio: np.ndarray, sr: int) -> Dict[str, Any]:
    a = np.asarray(audio)
    if a.ndim == 1:
        a = a[:, None]
    m = LoudnessMeter(sr, a.shape[1])
    m.feed(a)
    return m.result()


def measure_file(path: str, block_s: float = 30.0) -> Dict[str, Any]:
    """The meter over a whole audio file, read in blocks (hours-long files need little memory)."""
    import soundfile as sf
    with sf.SoundFile(path) as f:
        m = LoudnessMeter(f.samplerate, f.channels)
        n = max(1, int(block_s * f.samplerate))
        while True:
            data = f.read(n, dtype="float32", always_2d=True)
            if data.shape[0] == 0:
                break
            m.feed(data)
        out = dict(m.result())
        out["measured_s"] = round(m.frames / f.samplerate, 3)
    return out
