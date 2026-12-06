"""Spoken-voice analysis for podcast / voice-over work (pure numpy, streams hours-long files).

One pass over the file computes, every 10 ms, a 1/3-octave spectrum, a K-weighted energy (for LUFS) and
spectral flatness; clicks and clipping are found at sample level in the same pass. From that the report
derives speech phrases, pauses, breaths, sibilance, plosives, clicks, sudden level changes, timbre changes,
the noise floor (with hum / rumble / hiss), loudness and podcast-delivery checks. Every finding carries
time codes (file time, and project time / bar when an offset or tempo is given).
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .audio import _k_weighting, true_peak

HOP_S = 0.01
N_FFT = 2048
BLOCK_S = 30.0
SPIKE_DB = 15.0  # a level spike: 50 ms K-weighted level this far above the phrase median
THIRD_OCT = [25, 31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800, 1000, 1250, 1600,
             2000, 2500, 3150, 4000, 5000, 6300, 8000, 10000, 12500, 16000, 20000]
BROAD = [("sub", 20, 80), ("low", 80, 250), ("mid", 250, 2000), ("presence", 2000, 5000),
         ("sibilance", 5000, 10000), ("air", 10000, 22000)]

# podcast delivery targets (AES TD1004 / Apple Podcasts): -16 LUFS stereo, -19 LUFS mono, true peak <= -1 dBTP
PODCAST_TARGETS = {"stereo_lufs": -16.0, "mono_lufs": -19.0, "lufs_tolerance": 1.0, "true_peak_max": -1.0,
                   "lra_max": 10.0, "noise_floor_max_dbfs": -60.0, "snr_min_db": 40.0}


# ----------------------------------------------------------------------------- helpers

def timecode(s: float) -> str:
    s = max(0.0, float(s))
    h = int(s // 3600)
    m = int((s % 3600) // 60)
    return f"{h:02d}:{m:02d}:{s % 60:06.3f}"


def _db(p: Any) -> Any:
    return 10 * np.log10(np.maximum(p, 1e-20))


def _runs(mask: np.ndarray) -> List[Tuple[int, int]]:
    """[start, end) index pairs of True runs."""
    if mask.size == 0:
        return []
    m = np.concatenate([[False], mask.astype(bool), [False]])
    d = np.diff(m.astype(np.int8))
    starts = np.where(d == 1)[0]
    ends = np.where(d == -1)[0]
    return list(zip(starts.tolist(), ends.tolist()))


def _bridge(mask: np.ndarray, max_gap: int) -> np.ndarray:
    """Fill False gaps shorter than max_gap frames that sit between True runs."""
    out = mask.copy()
    runs = _runs(mask)
    for (s0, e0), (s1, _e1) in zip(runs, runs[1:]):
        if s1 - e0 < max_gap:
            out[e0:s1] = True
    return out


class _Timeline:
    """Converts file seconds into the time codes shown in reports."""

    def __init__(self, range_start_s: float = 0.0, file_offset_s: float = 0.0, bpm: Optional[float] = None,
                 beats_per_bar: int = 4):
        self.start = float(range_start_s or 0.0)
        self.off = float(file_offset_s or 0.0)
        self.bpm = float(bpm) if bpm else None
        self.bpb = int(beats_per_bar or 4)

    def mark(self, t: float) -> Dict[str, Any]:
        """t = seconds from the start of the analysed range."""
        t = self.start + t
        d: Dict[str, Any] = {"t_s": round(t, 3), "tc": timecode(t)}
        if self.off:
            d["project_tc"] = timecode(t + self.off)
        if self.bpm:
            d["bar"] = round(1 + (t + self.off) * self.bpm / 60.0 / self.bpb, 3)
        return d


# ----------------------------------------------------------------------------- pass 1: streaming features

class _Features:
    def __init__(self) -> None:
        self.bands: List[np.ndarray] = []   # (frames, 30) power per 1/3 octave
        self.total: List[np.ndarray] = []   # (frames,) power 20 Hz..Nyquist
        self.kms: List[np.ndarray] = []     # (frames,) K-weighted mean square, summed over channels
        self.flat: List[np.ndarray] = []    # (frames,) spectral flatness 300 Hz..8 kHz
        self.peak: List[np.ndarray] = []    # (frames,) sample peak in the hop
        self.clicks: List[Tuple[float, float, float]] = []  # (time s, excess dB, level dBFS)
        self.clips: List[Tuple[float, int, int]] = []       # (time s, clipped samples, span samples)
        self.block_tp: float = 0.0
        self.sample_peak: float = 0.0
        self.dc_sum: Optional[np.ndarray] = None
        self.n_samples = 0
        self.dual_mono = True


def _band_matrix(freqs: np.ndarray) -> np.ndarray:
    M = np.zeros((len(freqs), len(THIRD_OCT)), dtype=np.float32)
    for j, fc in enumerate(THIRD_OCT):
        lo, hi = fc / 2 ** (1 / 6), fc * 2 ** (1 / 6)
        M[(freqs >= lo) & (freqs < hi), j] = 1.0
    return M


def _detect_clicks(x: np.ndarray, sr: int, t0: float, out: List[Tuple[float, float, float]]) -> None:
    """Impulsive clicks: 1 ms energy of the 2nd difference far above its local (50 ms) median."""
    if len(x) < 8:
        return
    d2 = x[2:] - 2 * x[1:-1] + x[:-2]
    w = max(4, int(sr * 0.001))
    n = len(d2) // w
    if n < 60:
        return
    e = (d2[: n * w].reshape(n, w).astype(np.float64) ** 2).mean(axis=1) + 1e-14
    blk = 25  # 25 ms reference blocks
    nb = n // blk
    if nb < 3:
        return
    med = np.median(e[: nb * blk].reshape(nb, blk), axis=1)
    ref = np.repeat(np.maximum(med, np.convolve(med, np.ones(3) / 3, mode="same")), blk)
    ref = np.concatenate([ref, np.full(n - len(ref), ref[-1])])
    ratio = 10 * np.log10(e / (ref + 1e-14))
    lvl = 10 * np.log10(e)
    cand = (ratio > 15.0) & (lvl > -75.0)
    for s, eidx in _runs(cand):
        if eidx - s > 4:  # longer than ~4 ms: not an impulse (consonant, knock)
            continue
        k = s + int(np.argmax(ratio[s:eidx]))
        seg = x[k * w: (k + 1) * w + 2]
        lev = 20 * math.log10(max(float(np.max(np.abs(seg))) if seg.size else 0.0, 1e-9))
        out.append((t0 + (k * w + 1) / sr, float(ratio[k]), lev))


def _detect_clips(a: np.ndarray, sr: int, t0: float, out: List[Tuple[float, int, int]], limit: float = 0.999) -> None:
    """Clipped regions: runs of 3+ samples at full scale; runs closer than 50 ms are one region
    (reported as start time and number of clipped samples)."""
    hot = (np.abs(a) >= limit).any(axis=1)
    if not hot.any():
        return
    gap = int(0.05 * sr)
    for s, e in _runs(hot):
        if e - s < 3:
            continue
        if out and s + t0 * sr - (out[-1][0] * sr + out[-1][2]) < gap:
            ts, n, span = out[-1]
            out[-1] = (ts, n + (e - s), int(round(t0 * sr + e - ts * sr)))
        else:
            out.append((t0 + s / sr, e - s, e - s))


def _stream(path: str, start_s: float, end_s: Optional[float]) -> Tuple[_Features, int, float, Dict[str, Any]]:
    import soundfile as sf
    F = _Features()
    with sf.SoundFile(path) as f:
        sr = f.samplerate
        info = {"sample_rate": sr, "channels": f.channels, "subtype": f.subtype,
                "file_duration_s": round(f.frames / sr, 3)}
        first = int(max(0.0, start_s) * sr)
        last = f.frames if end_s is None else min(f.frames, int(end_s * sr))
        if last <= first:
            raise ValueError("empty range")
        f.seek(first)
        hop = int(round(sr * HOP_S))
        win = np.hanning(N_FFT).astype(np.float32)
        wnorm = float(N_FFT * np.sum(win.astype(np.float64) ** 2))
        freqs = np.fft.rfftfreq(N_FFT, 1 / sr)
        onesided = np.full(len(freqs), 2.0, dtype=np.float32)
        onesided[0] = 1.0
        if N_FFT % 2 == 0:
            onesided[-1] = 1.0
        bandM = _band_matrix(freqs)
        kw = (_k_weighting(freqs, sr) ** 2).astype(np.float32) * onesided
        audible = ((freqs >= 20) & (freqs <= 20000)).astype(np.float32) * onesided
        fsel = (freqs >= 300) & (freqs <= 8000)
        tail: Optional[np.ndarray] = None
        pos = first
        block = hop * int(BLOCK_S / HOP_S)
        while pos < last:
            n = min(block, last - pos)
            data = f.read(n, dtype="float32", always_2d=True)
            if data.shape[0] == 0:
                break
            t_block = (pos - first) / sr
            pos += data.shape[0]
            F.n_samples += data.shape[0]
            F.dc_sum = data.sum(axis=0).astype(np.float64) + (F.dc_sum if F.dc_sum is not None else 0.0)
            pk = float(np.max(np.abs(data)))
            F.sample_peak = max(F.sample_peak, pk)
            # true peak only where it can matter (it is at most ~3 dB above the sample peak)
            if pk > 10 ** (-12 / 20) and 20 * math.log10(pk) > 20 * math.log10(max(F.block_tp, 1e-9)) - 3:
                F.block_tp = max(F.block_tp, true_peak(data, max_samples=data.shape[0]))
            else:
                F.block_tp = max(F.block_tp, pk)
            if data.shape[1] > 1 and F.dual_mono and float(np.max(np.abs(data[:, 0] - data[:, 1]))) > 1e-4:
                F.dual_mono = False
            _detect_clips(data, sr, t_block, F.clips)
            mono = data.mean(axis=1)
            _detect_clicks(mono, sr, t_block, F.clicks)
            buf = data if tail is None else np.concatenate([tail, data])
            nfr = 1 + (buf.shape[0] - N_FFT) // hop if buf.shape[0] >= N_FFT else 0
            if nfr <= 0:
                tail = buf
                continue
            idx = np.arange(N_FFT)[None, :] + hop * np.arange(nfr)[:, None]
            m = buf.mean(axis=1)
            for c0 in range(0, nfr, 4000):
                ii = idx[c0:c0 + 4000]
                X = np.fft.rfft(m[ii] * win, axis=1)
                P = (X.real ** 2 + X.imag ** 2).astype(np.float32) / wnorm
                Pw = P * onesided
                F.bands.append(Pw @ bandM)
                F.total.append(P @ audible)
                if buf.shape[1] == 1 or F.dual_mono:
                    F.kms.append((P @ kw) * buf.shape[1])
                else:
                    ks = np.zeros(len(ii), dtype=np.float32)
                    for ch in range(buf.shape[1]):
                        Xc = np.fft.rfft(buf[:, ch][ii] * win, axis=1)
                        ks += ((Xc.real ** 2 + Xc.imag ** 2).astype(np.float32) / wnorm) @ kw
                    F.kms.append(ks)
                Ps = P[:, fsel] + 1e-20
                F.flat.append((np.exp(np.mean(np.log(Ps), axis=1)) / np.mean(Ps, axis=1)).astype(np.float32))
                F.peak.append(np.max(np.abs(m[ii[:, N_FFT // 2 - hop // 2: N_FFT // 2 + hop // 2]]), axis=1))
            tail = buf[nfr * hop:]
    return F, sr, (last - first) / sr, info


# ----------------------------------------------------------------------------- report

def _band_db(bands: np.ndarray, lo: float, hi: float) -> np.ndarray:
    sel = [j for j, fc in enumerate(THIRD_OCT) if lo <= fc < hi]
    return _db(bands[:, sel].sum(axis=1))


def _loudness_from_kms(kms: np.ndarray) -> Dict[str, Any]:
    per = int(round(0.1 / HOP_S))
    nb = len(kms) // per
    if nb < 4:
        ms = float(np.mean(kms)) if kms.size else 0.0
        v = -0.691 + 10 * math.log10(max(ms, 1e-20))
        return {"integrated_lufs": round(v, 2), "momentary_max_lufs": round(v, 2), "short_term_max_lufs": round(v, 2),
                "loudness_range_lu": None}
    sub = kms[: nb * per].reshape(nb, per).mean(axis=1).astype(np.float64)
    cs = np.concatenate([[0.0], np.cumsum(sub)])
    mom = (cs[4:] - cs[:-4]) / 4
    m_l = -0.691 + 10 * np.log10(np.maximum(mom, 1e-20))
    g = m_l > -70
    integ = -70.0
    if g.any():
        rel = -0.691 + 10 * math.log10(float(np.mean(mom[g]))) - 10
        g2 = g & (m_l > rel)
        if g2.any():
            integ = -0.691 + 10 * math.log10(float(np.mean(mom[g2])))
    st_l = None
    lra = None
    if nb >= 30:
        st = (cs[30:] - cs[:-30]) / 30
        st_l = -0.691 + 10 * np.log10(np.maximum(st, 1e-20))
        sg = st_l[st_l > -70]
        if sg.size > 2:
            rel = -0.691 + 10 * math.log10(float(np.mean(10 ** ((sg + 0.691) / 10)))) - 20
            s2 = sg[sg > rel]
            if s2.size > 2:
                lra = float(np.percentile(s2, 95) - np.percentile(s2, 10))
    return {"integrated_lufs": round(float(integ), 2), "momentary_max_lufs": round(float(m_l.max()), 2),
            "short_term_max_lufs": round(float(st_l.max()), 2) if st_l is not None else round(float(m_l.max()), 2),
            "loudness_range_lu": None if lra is None else round(lra, 2)}


def _hum_and_noise(path: str, sr: int, start_s: float, pauses: List[Tuple[float, float]],
                   max_total_s: float = 60.0) -> Dict[str, Any]:
    """Long-FFT spectrum of the pauses: mains hum (50/60 Hz + harmonics), rumble and hiss shares."""
    import soundfile as sf
    if not pauses:
        return {}
    nfft = 1 << int(math.ceil(math.log2(sr)))  # ~1 Hz resolution
    acc = None
    count = 0
    used = 0.0
    with sf.SoundFile(path) as f:
        for s, e in sorted(pauses, key=lambda p: p[0] - p[1])[:200]:
            if used >= max_total_s:
                break
            ln = e - s
            if ln < 0.3:
                continue
            f.seek(int((start_s + s) * sr))
            x = f.read(int(ln * sr), dtype="float32", always_2d=True).mean(axis=1)
            if len(x) < sr // 4:
                continue
            used += ln
            seg = np.zeros(nfft, dtype=np.float32)
            take = min(len(x), nfft)
            seg[:take] = x[:take] * np.hanning(take)
            P = np.abs(np.fft.rfft(seg)) ** 2
            acc = P if acc is None else acc + P
            count += 1
    if acc is None:
        return {}
    acc /= count
    freqs = np.fft.rfftfreq(nfft, 1 / sr)
    pdb = _db(acc)
    hum = None
    for mains in (50.0, 60.0):
        hits = []
        for h in range(1, 8):
            f0 = mains * h
            i = int(round(f0 * nfft / sr))
            if i + 12 >= len(pdb):
                break
            peak = float(pdb[i - 2:i + 3].max())
            around = float(np.median(np.concatenate([pdb[i - 12:i - 4], pdb[i + 5:i + 13]])))
            hits.append(peak - around)
        strong = [x for x in hits if x > 10]
        if len(strong) >= 2 or (hits and hits[0] > 15):
            cand = {"mains_hz": mains, "harmonics_db_over_floor": [round(x, 1) for x in hits]}
            if hum is None or max(hits) > max(hum["harmonics_db_over_floor"]):
                hum = cand
    tot = float(acc[(freqs >= 20) & (freqs <= 20000)].sum()) + 1e-20
    return {"hum": hum,
            "rumble_share_db": round(10 * math.log10(float(acc[(freqs >= 20) & (freqs < 80)].sum()) / tot + 1e-12), 1),
            "hiss_share_db": round(10 * math.log10(float(acc[(freqs >= 4000) & (freqs <= 20000)].sum()) / tot + 1e-12), 1),
            "pause_seconds_used": round(used, 1)}


def room_decay(L: np.ndarray, phrases: List[Tuple[int, int]], floor_db: float, hop_s: float = HOP_S,
               min_pause_s: float = 0.5, top_db: float = 5.0, span_db: float = 20.0) -> Dict[str, Any]:
    """Reverberation estimate from phrase ends followed by a pause: the voice-band level (dB per hop) is
    smoothed, and its fall from top_db to top_db + span_db below the last loud frame of the phrase (median - 6 dB) is fitted with a
    line (only where the level stays 5 dB above the noise floor; a shorter span of 10 dB is used when the
    floor is too close). RT60 = 60 dB / fall rate. Single endings vary (the voice's own fade, the direct
    sound); the median over many endings is the useful figure. Reported as a measurement only."""
    Ls = np.convolve(L, np.ones(3) / 3, mode="same")
    n = len(Ls)
    vals: List[float] = []
    spans: List[float] = []
    starts = [s for s, _e in phrases[1:]] + [n]
    fast = 0
    for (s, e), nxt in zip(phrases, starts):
        if e - s < 10:
            continue
        # the last loud moment of the phrase: reverberation can keep the phrase "active" well past it
        med = float(np.median(Ls[s:e]))
        loud = np.nonzero(Ls[s:nxt] >= med - 6.0)[0]
        if not loud.size:
            continue
        k0 = s + int(loud[-1])
        if (nxt - k0) * hop_s < min_pause_s:
            continue
        L0 = float(Ls[k0])
        span = span_db if L0 - top_db - span_db >= floor_db + 5 else 10.0
        if L0 - top_db - span < floor_db + 5:
            continue
        stop = min(nxt, k0 + int(1.5 / hop_s))
        seg = Ls[k0:stop]
        below = np.nonzero(seg <= L0 - top_db - span)[0]
        if not below.size:
            continue
        seg = seg[:below[0] + 1]
        sel = np.nonzero((seg <= L0 - top_db) & (seg >= L0 - top_db - span))[0]
        if sel.size < 4:
            fast += 1
            continue
        t = sel * hop_s
        y = seg[sel]
        slope, icpt = np.polyfit(t, y, 1)
        if slope >= -1.0:
            continue
        r = y - (slope * t + icpt)
        r2 = 1 - float(np.sum(r ** 2)) / max(float(np.sum((y - y.mean()) ** 2)), 1e-9)
        if r2 < 0.8:
            continue
        vals.append(min(5.0, -60.0 / slope))
        spans.append(span)
    out: Dict[str, Any] = {"endings_used": len(vals), "endings_too_fast": fast,
                           "note": "RT60-style estimate from how fast the voice falls after phrase ends "
                                   "(fit from -5 dB to -25 dB, or -15 dB near the noise floor), median over the "
                                   "endings; approximate (on synthetic rooms within ~25 %). "
                                   "endings_too_fast: endings that fell faster than can be measured (about "
                                   "RT60 < 0.1 s: a dry room or a gate/noise reducer)"}
    if vals:
        v = np.array(vals)
        out.update(rt60_estimate_s=round(float(np.median(v)), 2), rt60_p25_s=round(float(np.percentile(v, 25)), 2),
                   rt60_p75_s=round(float(np.percentile(v, 75)), 2),
                   fit_range_db=int(max(set(spans), key=spans.count)))
    else:
        out["rt60_estimate_s"] = None
    return out


def _top(events: List[Dict[str, Any]], key: str, n: int) -> List[Dict[str, Any]]:
    return sorted(events, key=lambda e: -float(e.get(key, 0.0)))[:n]


def voice_report(path: str, start_s: float = 0.0, end_s: Optional[float] = None, file_offset_s: float = 0.0,
                 bpm: Optional[float] = None, beats_per_bar: int = 4, max_events: int = 12,
                 target_lufs: Optional[float] = None, hum_check: bool = True) -> Dict[str, Any]:
    """Full spoken-voice report of an audio file (or a part of it). See module docstring.
    Returns a compact report (top events per category) plus all events under 'all_events'."""
    F, sr, dur, info = _stream(path, start_s, end_s)
    if not F.total:
        raise ValueError("the range is too short to analyse (needs ~50 ms)")
    bands = np.concatenate(F.bands)
    total = np.concatenate(F.total)
    kms = np.concatenate(F.kms)
    flat = np.concatenate(F.flat)
    fpeak = np.concatenate(F.peak)
    nfr = len(total)
    t_of = lambda i: (i * HOP_S) + N_FFT / 2 / sr  # noqa: E731  frame centre (s from range start)
    tl = _Timeline(start_s, file_offset_s, bpm, beats_per_bar)
    tlm = lambda t, **kw: {**tl.mark(t), **kw}  # noqa: E731

    L_full = _db(total)
    # detection runs on the voice band (>= 100 Hz): room rumble and stand thumps must not open "speech" islands
    L = _db(bands[:, [j for j, fc in enumerate(THIRD_OCT) if fc >= 100]].sum(axis=1))
    valid = L_full > -110  # digital silence (gated by a noise reducer) is not "noise floor"
    floor = float(np.percentile(L[valid], 10)) if valid.sum() > 20 else -100.0
    loud_ref = float(np.percentile(L[valid], 95)) if valid.sum() > 20 else -20.0
    thr = max(floor + 12.0, min(loud_ref - 30.0, floor + 25.0), -70.0)
    low_share = _db(bands[:, [j for j, fc in enumerate(THIRD_OCT) if fc < 250]].sum(axis=1)) - L_full
    voiced = (flat < 0.2) & (L > thr) & (_band_db(bands, 80, 1250) - L > -10)

    # islands of activity (above floor + 6 dB), short gaps bridged
    active = _bridge(valid & (L > floor + 6.0), int(0.12 / HOP_S))
    islands = []
    for s, e in _runs(active):
        seg_v = voiced[s:e]
        isl = {"s": s, "e": e, "dur": (e - s) * HOP_S, "lvl": float(L[s:e].max()),
               "flat": float(np.mean(flat[s:e])), "low": float(np.median(low_share[s:e])),
               "voiced": int(seg_v.sum())}
        if isl["voiced"] >= 5:
            isl["kind"] = "speech"
        elif 0.15 <= isl["dur"] <= 1.2 and isl["flat"] >= 0.12 and isl["low"] < -6:
            isl["kind"] = "breath"
        elif isl["dur"] < 0.35 and isl["low"] >= -3:
            isl["kind"] = "bump"
        else:
            isl["kind"] = "noise"
        islands.append(isl)

    # phrases: speech islands closer than 0.4 s are one phrase
    phrases: List[List[int]] = []
    for isl in islands:
        if isl["kind"] != "speech":
            continue
        if phrases and (isl["s"] - phrases[-1][1]) * HOP_S < 0.4:
            phrases[-1][1] = isl["e"]
        else:
            phrases.append([isl["s"], isl["e"]])
    speech_mask = np.zeros(nfr, dtype=bool)
    for s, e in phrases:
        speech_mask[s:e] = True
    speech_frames = speech_mask & (L > thr)
    speech_level = float(np.median(L[speech_frames])) if speech_frames.any() else float(loud_ref)

    def lufs_of(s: int, e: int) -> float:
        sel = L[s:e] > thr
        k = kms[s:e][sel] if sel.any() else kms[s:e]
        return -0.691 + 10 * math.log10(max(float(np.mean(k)), 1e-20))

    ph = [{"s": s, "e": e, "lufs": lufs_of(s, e)} for s, e in phrases]
    ph_l = np.array([p["lufs"] for p in ph]) if ph else np.zeros(0)
    med_ph = float(np.median(ph_l)) if ph_l.size else -70.0

    # ---------------- sibilance
    sib_db = _band_db(bands, 4500, 11000)
    body_db = _band_db(bands, 250, 4000)
    sib_frames = speech_mask & (sib_db - body_db > 0.0) & (sib_db > thr - 6)
    sib_events = []
    for s, e in _runs(sib_frames):
        if e - s < 2:
            continue
        k = s + int(np.argmax(sib_db[s:e]))
        sib_events.append(tlm(t_of(k), dur_ms=int((e - s) * HOP_S * 1000),
                              excess_db=round(float(sib_db[k] - speech_level), 1),
                              over_voice_body_db=round(float(sib_db[k] - body_db[k]), 1)))
    sib_mask_all = np.zeros(nfr, dtype=bool)
    for s, e in _runs(sib_frames):
        sib_mask_all[s:e] = True
    sib_freq = None
    if sib_mask_all.any():
        prof = bands[sib_mask_all].mean(axis=0)
        cand = [j for j, fc in enumerate(THIRD_OCT) if 3150 <= fc <= 12500]
        sib_freq = THIRD_OCT[cand[int(np.argmax(prof[cand]))]]
    ex = np.array([e_["excess_db"] for e_ in sib_events]) if sib_events else np.zeros(0)
    harsh = [e_ for e_ in sib_events if e_["excess_db"] > -3.0]
    speech_min = max(1e-6, float(speech_mask.sum()) * HOP_S / 60.0)
    sibilance = {"count": len(sib_events), "per_speech_minute": round(len(sib_events) / speech_min, 1),
                 "harsh_count": len(harsh), "median_excess_db": round(float(np.median(ex)), 1) if ex.size else None,
                 "p90_excess_db": round(float(np.percentile(ex, 90)), 1) if ex.size else None,
                 "dominant_hz": sib_freq,
                 "note": "excess_db = sibilant peak level minus the median speech level; > -3 dB is harsh, "
                         "> +3 dB is very harsh", "worst": _top(sib_events, "excess_db", max_events)}

    # ---------------- plosives (low-frequency pops inside speech)
    # below 80 Hz: under the fundamental of the voice, so stressed syllables do not count as pops
    lo_db = _band_db(bands, 20, 80)
    # a pop carries as much energy below 80 Hz as the voice itself has on average
    plo_mask = speech_mask & (lo_db > speech_level - 6.0) & (lo_db > body_db - 3.0)
    plosives = []
    for s, e in _runs(plo_mask):
        if e - s > 20:
            continue
        k = s + int(np.argmax(lo_db[s:e]))
        plosives.append(tlm(t_of(k), dur_ms=int((e - s) * HOP_S * 1000), excess_db=round(float(lo_db[k] - speech_level), 1),
                            low_band_dbfs=round(float(lo_db[k]), 1)))

    # ---------------- breaths / bumps / other noises between phrases
    def island_events(kind: str) -> List[Dict[str, Any]]:
        out = []
        for isl in islands:
            if isl["kind"] != kind:
                continue
            out.append(tlm(t_of(isl["s"]), dur_ms=int(isl["dur"] * 1000), level_dbfs=round(isl["lvl"], 1),
                           below_speech_db=round(speech_level - isl["lvl"], 1)))
        return out
    br = island_events("breath")
    br_rel = np.array([b["below_speech_db"] for b in br]) if br else np.zeros(0)
    breaths = {"count": len(br), "per_speech_minute": round(len(br) / speech_min, 1),
               "median_below_speech_db": round(float(np.median(br_rel)), 1) if br_rel.size else None,
               "loud_count": int((br_rel < 15).sum()) if br_rel.size else 0,
               "note": "breaths separated from speech by a short pause; below_speech_db < 15 is loud "
                       "(typical reduction target: 15-25 dB below the voice)",
               "loudest": sorted(br, key=lambda b: b["below_speech_db"])[:max_events]}
    bumps = island_events("bump")
    quiet = valid & ~active
    if quiet.sum() > 50:
        lo_q = float(np.median(lo_db[quiet]))
        for s, e in _runs(quiet & (lo_db - lo_q > 15.0)):
            k = s + int(np.argmax(lo_db[s:e]))
            if 3 <= e - s <= int(0.35 / HOP_S) and lo_db[k] > speech_level - 12.0:
                bumps.append(tlm(t_of(k), dur_ms=int((e - s) * HOP_S * 1000), level_dbfs=round(float(lo_db[k]), 1),
                                 below_speech_db=round(speech_level - float(lo_db[k]), 1)))
        bumps.sort(key=lambda b: b["t_s"])
    click_times = np.array([t for t, _e, _l in F.clicks]) if F.clicks else np.zeros(0)
    noises = [x for x in island_events("noise")
              if not (x["dur_ms"] <= 60 and click_times.size and np.min(np.abs(click_times + start_s - x["t_s"])) < 0.08)]

    # ---------------- clicks (impulses), classified by where they are
    clicks = []
    for t, exdb, lev in F.clicks:
        if any(ct - 0.01 <= t <= ct + sp / sr + 0.01 for ct, _n, sp in F.clips):
            continue  # the edge of a clipped run, reported as clipping
        i = min(nfr - 1, max(0, int((t - N_FFT / 2 / sr) / HOP_S)))
        where = "speech" if speech_mask[i] else "pause"
        # voiced speech has sharp glottal pulses: inside speech only very strong impulses count
        if where == "speech" and exdb < 24.0:
            continue
        clicks.append(tlm(t, excess_db=round(exdb, 1), level_dbfs=round(lev, 1), where=where))
    cl_p = [c for c in clicks if c["where"] == "pause"]
    cl_s = [c for c in clicks if c["where"] == "speech"]

    # ---------------- dynamics: phrase spread, jumps, spikes, drift
    jumps = []
    for a, b2 in zip(ph, ph[1:]):
        d = b2["lufs"] - a["lufs"]
        if abs(d) >= 6.0:
            jumps.append(tlm(t_of(b2["s"]), change_db=round(d, 1), from_lufs=round(a["lufs"], 1),
                             to_lufs=round(b2["lufs"], 1)))
    off_phr = [tlm(t_of(p["s"]), end=timecode(start_s + t_of(p["e"])), lufs=round(p["lufs"], 1),
                   vs_median_db=round(p["lufs"] - med_ph, 1)) for p in ph if abs(p["lufs"] - med_ph) >= 5.0]
    spikes = []
    Lk = _db(kms)  # K-weighted: low-frequency pops are reported as plosives, not as level spikes
    st50 = np.convolve(Lk, np.ones(5) / 5, mode="same")
    for p in ph:
        s, e = p["s"], p["e"]
        sel = L[s:e] > thr
        ref = float(np.median(Lk[s:e][sel])) if sel.any() else float(np.median(Lk[s:e]))
        for rs, re_ in _runs(st50[s:e] > ref + SPIKE_DB):
            k = s + rs + int(np.argmax(st50[s + rs:s + re_]))
            spikes.append(tlm(t_of(k), over_phrase_db=round(float(st50[k] - ref), 1),
                              peak_dbfs=round(20 * math.log10(max(float(fpeak[k]), 1e-9)), 1)))
    drift = []
    per_min = int(60 / HOP_S)
    for m0 in range(0, nfr, per_min):
        sel = speech_frames[m0:m0 + per_min]
        if sel.sum() < 300:
            continue
        lv = -0.691 + 10 * math.log10(max(float(np.mean(kms[m0:m0 + per_min][sel])), 1e-20))
        drift.append({"minute": m0 // per_min, **tl.mark(t_of(m0)), "speech_lufs": round(lv, 1)})
    dyn = {"phrases": len(ph), "phrase_lufs_median": round(med_ph, 1) if ph else None,
           "phrase_spread_db_p10_p90": round(float(np.percentile(ph_l, 90) - np.percentile(ph_l, 10)), 1) if ph_l.size > 3 else None,
           "phrase_std_db": round(float(np.std(ph_l)), 1) if ph_l.size > 3 else None,
           "jumps_between_phrases": jumps[:max_events], "jump_count": len(jumps),
           "phrases_off_median": sorted(off_phr, key=lambda x: -abs(x["vs_median_db"]))[:max_events],
           "phrases_off_median_count": len(off_phr),
           "spikes": _top(spikes, "over_phrase_db", max_events), "spike_count": len(spikes),
           "speech_lufs_per_minute": drift if len(drift) <= 120 else drift[:: max(1, len(drift) // 120)]}
    if len(drift) >= 3:
        lv = np.array([d["speech_lufs"] for d in drift])
        dyn["minute_level_range_db"] = round(float(lv.max() - lv.min()), 1)

    # ---------------- timbre changes (mic distance / angle / EQ changes)
    timbre: Dict[str, Any] = {"segments": []}
    win_n = int(5.0 / HOP_S)
    profiles, starts_ = [], []
    vmask = voiced & speech_mask
    for w0 in range(0, nfr, win_n):
        sel = vmask[w0:w0 + win_n]
        if sel.sum() < 100:
            continue
        pb = bands[w0:w0 + win_n][sel].mean(axis=0)
        tot = pb.sum() + 1e-20
        profiles.append([10 * math.log10(max(float(pb[[j for j, fc in enumerate(THIRD_OCT) if lo <= fc < hi]].sum()), 1e-20) / tot)
                         for _n, lo, hi in BROAD])
        starts_.append(w0)
    if len(profiles) >= 4:
        P = np.array(profiles)
        med = np.median(P, axis=0)
        dev = P - med
        usable = [i for i in range(1, 4) if med[i] > -25.0]  # sub is pops and rumble, not voice colour  # voice-carrying bands; sibilance is reported apart
        dev_u = np.abs(dev[:, usable]) if usable else np.zeros((len(P), 1))
        flagged = dev_u.max(axis=1) >= 4.0
        timbre["median_profile_db"] = {BROAD[i][0]: round(float(med[i]), 1) for i in range(len(BROAD))}
        for s, e in _runs(flagged):
            mean_dev = dev[s:e].mean(axis=0)
            j = usable[int(np.argmax(np.abs(mean_dev[usable])))] if usable else 0
            timbre["segments"].append(tlm(t_of(starts_[s]), end=timecode(start_s + t_of(starts_[e - 1] + win_n)),
                                          band=BROAD[j][0], change_db=round(float(mean_dev[j]), 1)))
        timbre["count"] = len(timbre["segments"])
        timbre["segments"] = sorted(timbre["segments"], key=lambda x: -abs(x["change_db"]))[:max_events]
        timbre["note"] = ("5-second windows of voiced speech whose band balance differs from the median by 4 dB "
                          "or more: low up = closer to the mic (proximity), presence/sibilance down = off-axis or "
                          "further away")

    # ---------------- noise floor in pauses
    pause_mask = valid & ~active
    pauses_s: List[Tuple[float, float]] = [(s * HOP_S, e * HOP_S) for s, e in _runs(pause_mask) if (e - s) * HOP_S >= 0.3]
    noise: Dict[str, Any] = {}
    if pause_mask.sum() > 20:
        nl = L_full[pause_mask]
        speech_full = float(np.median(L_full[speech_frames])) if speech_frames.any() else speech_level
        noise["floor_dbfs"] = round(float(np.median(nl)), 1)
        noise["floor_p90_dbfs"] = round(float(np.percentile(nl, 90)), 1)
        noise["snr_db"] = round(speech_full - float(np.median(nl)), 1)
        nmin = []
        for m0 in range(0, nfr, per_min):
            sel = pause_mask[m0:m0 + per_min]
            if sel.sum() > 100:
                nmin.append((m0, float(np.median(L_full[m0:m0 + per_min][sel]))))
        if len(nmin) >= 3:
            base = float(np.median([v for _m, v in nmin]))
            noise["noisier_minutes"] = [tlm(t_of(m0), floor_dbfs=round(v, 1), over_median_db=round(v - base, 1))
                                        for m0, v in nmin if v - base >= 6.0][:max_events]
    else:
        noise["floor_dbfs"] = None
        noise["note"] = "no pauses with signal (digital silence between phrases: a gate or noise reducer is active)"
    if hum_check and pauses_s:
        noise.update(_hum_and_noise(path, sr, start_s, pauses_s))
    gated = float((~valid).mean())
    if gated > 0.02:
        noise["digital_silence_share"] = round(gated, 3)
    long_pauses = []
    for a, b2 in zip(ph, ph[1:]):
        gap = (b2["s"] - a["e"]) * HOP_S
        if gap >= 2.5:
            long_pauses.append(tlm(t_of(a["e"]), dur_s=round(gap, 2)))

    # ---------------- loudness / peaks / format
    loud = _loudness_from_kms(kms)
    loud["true_peak_dbtp"] = round(20 * math.log10(max(F.block_tp, 1e-9)), 2)
    loud["sample_peak_dbfs"] = round(20 * math.log10(max(F.sample_peak, 1e-9)), 2)
    channels = info["channels"]
    is_mono = channels == 1 or F.dual_mono
    clips = [tlm(t, clipped_samples=n, span_ms=round(sp / sr * 1000, 1)) for t, n, sp in F.clips]
    dc = (F.dc_sum / max(1, F.n_samples)).tolist() if F.dc_sum is not None else []

    tgt = PODCAST_TARGETS
    want = target_lufs if target_lufs is not None else (tgt["mono_lufs"] if channels == 1 else tgt["stereo_lufs"])
    checks = []

    def chk(name: str, ok: Optional[bool], value: Any, target: str) -> None:
        checks.append({"check": name, "ok": ok, "value": value, "target": target})
    chk("integrated loudness", abs(loud["integrated_lufs"] - want) <= tgt["lufs_tolerance"], loud["integrated_lufs"],
        f"{want:g} LUFS ±{tgt['lufs_tolerance']:g}")
    chk("true peak", loud["true_peak_dbtp"] <= tgt["true_peak_max"], loud["true_peak_dbtp"], f"<= {tgt['true_peak_max']:g} dBTP")
    if loud.get("loudness_range_lu") is not None:
        chk("loudness range", loud["loudness_range_lu"] <= tgt["lra_max"], loud["loudness_range_lu"], f"<= {tgt['lra_max']:g} LU")
    if noise.get("floor_dbfs") is not None:
        chk("noise floor", noise["floor_dbfs"] <= tgt["noise_floor_max_dbfs"], noise["floor_dbfs"],
            f"<= {tgt['noise_floor_max_dbfs']:g} dBFS")
        chk("signal to noise", noise["snr_db"] >= tgt["snr_min_db"], noise["snr_db"], f">= {tgt['snr_min_db']:g} dB")
    chk("clipping", len(clips) == 0, len(clips), "0 clipped runs")
    chk("DC offset", all(abs(x) < 0.001 for x in dc), [round(x, 5) for x in dc], "< 0.001")

    recs = _recommendations(sibilance, plosives, breaths, cl_p, cl_s, dyn, timbre, noise, loud, want, clips,
                            channels, is_mono)
    report = {
        "file": path, "range": {"start_s": round(start_s, 3), "end_s": round(start_s + dur, 3), "duration": timecode(dur)},
        "format": {**info, "dual_mono": bool(channels > 1 and F.dual_mono)},
        "time_codes": "t_s / tc are file time" + (", project_tc = project time" if tl.off else "") +
                      (", bar = project bar" if tl.bpm else ""),
        "speech": {"speech_s": round(float(speech_mask.sum()) * HOP_S, 1), "phrases": len(ph),
                   "speech_level_dbfs": round(speech_level, 1), "noise_floor_estimate_dbfs": round(floor, 1),
                   "speech_threshold_dbfs": round(thr, 1), "long_pauses": long_pauses[:max_events],
                   "long_pause_count": len(long_pauses)},
        "loudness": loud,
        "delivery_checks": checks,
        "sibilance": sibilance,
        "plosives": {"count": len(plosives), "worst": _top(plosives, "excess_db", max_events)},
        "breaths": breaths,
        "clicks": {"in_pauses": len(cl_p), "in_speech": len(cl_s),
                   "note": "impulsive clicks (1 ms) at least 15 dB above their surroundings: mouth/lip clicks, "
                           "edits without crossfade, digital errors",
                   "worst_in_pauses": _top(cl_p, "excess_db", max_events),
                   "worst_in_speech": _top(cl_s, "excess_db", max_events)},
        "other_noises": {"bumps": len(bumps), "noises": len(noises),
                         "note": "non-speech sounds between phrases: bumps = short and low-frequency (desk, stand, "
                                 "handling), noises = anything else that is neither speech nor a breath",
                         "worst_bumps": sorted(bumps, key=lambda x: x["below_speech_db"])[:max_events],
                         "worst_noises": sorted(noises, key=lambda x: x["below_speech_db"])[:max_events]},
        "dynamics": dyn,
        "timbre": timbre,
        "noise": noise,
        "room": room_decay(L, [(p["s"], p["e"]) for p in ph], floor),
        "clipping": {"runs": len(clips), "first": clips[:max_events]},
        "recommendations": recs,
        "all_events": {"sibilance": sib_events, "plosives": plosives, "breaths": br, "clicks": clicks,
                       "bumps": bumps, "noises": noises, "spikes": spikes, "jumps": jumps, "clipping": clips,
                       "phrases": [tlm(t_of(p["s"]), end_s=round(start_s + t_of(p["e"]), 3), lufs=round(p["lufs"], 1)) for p in ph]},
    }
    return report


def _recommendations(sib, plosives, breaths, cl_p, cl_s, dyn, timbre, noise, loud, want, clips, channels,
                     is_mono) -> List[str]:
    r: List[str] = []
    if sib.get("harsh_count", 0) >= 3 or (sib.get("p90_excess_db") or -99) > -3:
        r.append(f"Sibilance: {sib['harsh_count']} harsh sibilants; de-ess around {sib.get('dominant_hz')} Hz "
                 f"(split-band, 3-6 dB on the worst ones).")
    if len(plosives) >= 3:
        r.append(f"Plosives: {len(plosives)} low-frequency pops; high-pass at 80-100 Hz and/or a dynamic band "
                 "below 150 Hz; for the worst ones clip-gain or a pop filter at the source.")
    if breaths.get("loud_count", 0) >= 3:
        r.append(f"Breaths: {breaths['loud_count']} of {breaths['count']} breaths are within 15 dB of the voice; "
                 "reduce them by 10-15 dB (breath control / expander), do not remove them completely.")
    if len(cl_p) + len(cl_s) >= 5:
        r.append(f"Clicks: {len(cl_p)} in pauses and {len(cl_s)} in speech; a de-click / mouth-de-click pass "
                 "before compression.")
    if (dyn.get("phrase_spread_db_p10_p90") or 0) > 8 or dyn.get("jump_count", 0) >= 3:
        r.append(f"Level: phrase loudness spreads {dyn.get('phrase_spread_db_p10_p90')} dB (p10-p90) with "
                 f"{dyn.get('jump_count')} jumps of 6 dB or more; level the phrases (clip gain / volume "
                 "automation) before the compressor so it does not pump.")
    if dyn.get("spike_count", 0) >= 3:
        r.append(f"Spikes: {dyn['spike_count']} short peaks {SPIKE_DB:g} dB above their phrase; a fast peak limiter or "
                 "clip gain on them.")
    if timbre.get("count"):
        r.append(f"Timbre: {timbre['count']} stretches where the voice colour changes (mic distance/angle); "
                 "check them and match with EQ or clip gain.")
    hum = noise.get("hum")
    if hum:
        r.append(f"Hum at {hum['mains_hz']:g} Hz and harmonics in the pauses: a notch/de-hum before other processing.")
    if (noise.get("rumble_share_db") or -99) > -10:
        r.append("Rumble: much of the pause noise is below 80 Hz; a high-pass at 70-90 Hz.")
    if noise.get("floor_dbfs") is not None and noise["floor_dbfs"] > -60:
        r.append(f"Noise floor {noise['floor_dbfs']} dBFS in pauses (target below -60): gentle denoise "
                 "(learned profile) or an expander; keep the room natural.")
    if noise.get("noisier_minutes"):
        r.append("The noise floor rises noticeably in some minutes (see noise.noisier_minutes): something was "
                 "switched on or the gain changed.")
    if clips:
        r.append(f"Clipping: {len(clips)} clipped runs; declip those places (cannot be fixed by gain).")
    if abs(loud["integrated_lufs"] - want) > 1.0:
        r.append(f"Loudness {loud['integrated_lufs']} LUFS; the podcast target is {want:g} LUFS"
                 f"{' (mono)' if channels == 1 else ''}: adjust the final gain/limiter.")
    if loud["true_peak_dbtp"] > -1.0:
        r.append(f"True peak {loud['true_peak_dbtp']} dBTP: set the limiter ceiling to -1 dBTP (true-peak mode).")
    if channels > 1 and is_mono:
        r.append("The file is dual mono (both channels identical): a mono master at -19 LUFS is an option, "
                 "or keep stereo at -16 LUFS.")
    return r


def report_summary(rep: Dict[str, Any]) -> Dict[str, Any]:
    """A few comparable numbers from a voice report (for before/after comparisons)."""
    s, d, n = rep["sibilance"], rep["dynamics"], rep["noise"]
    return {"integrated_lufs": rep["loudness"]["integrated_lufs"], "true_peak_dbtp": rep["loudness"]["true_peak_dbtp"],
            "loudness_range_lu": rep["loudness"].get("loudness_range_lu"),
            "speech_level_dbfs": rep["speech"]["speech_level_dbfs"], "noise_floor_dbfs": n.get("floor_dbfs"),
            "snr_db": n.get("snr_db"), "sibilants": s["count"], "harsh_sibilants": s["harsh_count"],
            "sibilance_p90_excess_db": s["p90_excess_db"], "sibilance_hz": s["dominant_hz"],
            "plosives": rep["plosives"]["count"], "breaths": rep["breaths"]["count"],
            "loud_breaths": rep["breaths"]["loud_count"],
            "breath_median_below_speech_db": rep["breaths"]["median_below_speech_db"],
            "clicks": rep["clicks"]["in_pauses"] + rep["clicks"]["in_speech"],
            "phrase_spread_db": d.get("phrase_spread_db_p10_p90"), "level_jumps": d.get("jump_count"),
            "spikes": d.get("spike_count"), "clipping_runs": rep["clipping"]["runs"],
            "timbre_changes": rep["timbre"].get("count", 0),
            "room_rt60_estimate_s": (rep.get("room") or {}).get("rt60_estimate_s")}


def compare_summaries(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for k, v in after.items():
        b = before.get(k)
        if isinstance(v, (int, float)) and isinstance(b, (int, float)) and not isinstance(v, bool):
            out[k] = {"before": b, "after": v, "change": round(v - b, 2)}
        else:
            out[k] = {"before": b, "after": v}
    return out


# ----------------------------------------------------------------------------- levelling

def phrase_gains(phrases: List[Dict[str, Any]], target_lufs: Optional[float], max_gain_db: float,
                 min_change_db: float, step_db: float = 0.1, max_boost_db: Optional[float] = None,
                 skipped: Optional[List[int]] = None) -> Tuple[float, List[float]]:
    """Gain per phrase toward the median (or target) phrase loudness, clamped to +-max_gain_db, 0 under
    min_change_db, rounded to step_db. Returns (target, gains).
    max_boost_db: a phrase that needs a boost larger than this (judged on the exact need, before clamping and
    rounding) is left alone (gain 0) and its index appended to `skipped`; cuts are clamped to max_gain_db."""
    if not phrases:
        return (-70.0 if target_lufs is None else float(target_lufs)), []
    levels = np.array([p["lufs"] for p in phrases])
    tgt = float(np.median(levels)) if target_lufs is None else float(target_lufs)
    gains = []
    for i, p in enumerate(phrases):
        need = tgt - p["lufs"]
        if max_boost_db is not None and need > max_boost_db:
            gains.append(0.0)
            if skipped is not None:
                skipped.append(i)
            continue
        g = max(-max_gain_db, min(max_gain_db, need))
        g = 0.0 if abs(g) < min_change_db else round(round(g / step_db) * step_db, 1)
        gains.append(0.0 if g == 0 else g)
    return tgt, gains


def _phrase_bounds(phrases: List[Dict[str, Any]], i: int) -> Tuple[float, float]:
    """Edges of phrase i for cutting: the middle of the pause before it and after it (file seconds)."""
    p = phrases[i]
    prev_end = float(phrases[i - 1]["end_s"]) if i > 0 else None
    nxt_start = float(phrases[i + 1]["t_s"]) if i + 1 < len(phrases) else None
    a = (prev_end + float(p["t_s"])) / 2 if prev_end is not None else max(0.0, float(p["t_s"]) - 0.1)
    e = (float(p["end_s"]) + nxt_start) / 2 if nxt_start is not None else float(p["end_s"]) + 0.1
    return a, e


def event_gain_spots(phrases: List[Dict[str, Any]], gains: List[float]) -> List[Dict[str, Any]]:
    """Spans (file seconds) for event-volume levelling: each run of neighbouring phrases with the same non-zero
    gain, from the middle of the pause before it to the middle of the pause after it (so cuts fall in pauses)."""
    spans: List[Dict[str, Any]] = []
    for i, g in enumerate(gains):
        if not g:
            continue
        a, e = _phrase_bounds(phrases, i)
        if spans and spans[-1]["gain_db"] == g and spans[-1]["last"] == i - 1:
            spans[-1].update(end_s=round(e, 3), last=i, phrases=spans[-1]["phrases"] + 1)
        else:
            spans.append({"start_s": round(a, 3), "end_s": round(e, 3), "gain_db": g, "last": i, "phrases": 1})
    for s_ in spans:
        s_.pop("last")
    return spans


def quiet_pieces(phrases: List[Dict[str, Any]], skipped: List[int], target: float) -> List[Dict[str, Any]]:
    """Runs of neighbouring phrases left alone by max_boost_db (see phrase_gains), with the same edges as
    event_gain_spots: start_s, end_s, duration_s (file seconds), phrases and boost_needed_db (the largest
    boost one of its phrases needed)."""
    out: List[Dict[str, Any]] = []
    last = None
    for i in sorted(skipped):
        a, e = _phrase_bounds(phrases, i)
        need = round(target - float(phrases[i]["lufs"]), 1)
        if out and last == i - 1:
            out[-1].update(end_s=round(e, 3), phrases=out[-1]["phrases"] + 1,
                           boost_needed_db=max(out[-1]["boost_needed_db"], need))
        else:
            out.append({"start_s": round(a, 3), "end_s": round(e, 3), "phrases": 1, "boost_needed_db": need})
        last = i
    for q in out:
        q["duration_s"] = round(q["end_s"] - q["start_s"], 2)
    return out


def leveling_plan(rep: Dict[str, Any], target_lufs: Optional[float] = None, max_gain_db: float = 6.0,
                  min_change_db: float = 1.0, ramp_s: float = 0.15,
                  max_boost_db: Optional[float] = None) -> Dict[str, Any]:
    """Volume-automation breakpoints that bring every phrase toward the median (or target) phrase loudness.
    Points are in file seconds ('t_s') with a gain in dB relative to the current fader. With max_boost_db,
    phrases that need a larger boost stay at 0 dB and are listed in 'skipped_quiet' (see quiet_pieces)."""
    phrases = rep["all_events"]["phrases"]
    if not phrases:
        return {"points": [], "phrases": 0}
    levels = np.array([p["lufs"] for p in phrases])
    skipped: List[int] = []
    tgt, gains = phrase_gains(phrases, target_lufs, max_gain_db, min_change_db, max_boost_db=max_boost_db,
                              skipped=skipped)
    pts: List[Dict[str, Any]] = []
    last = None
    for p, g in zip(phrases, gains):
        if last is not None and g == last:
            continue
        t0 = float(p["t_s"])
        if pts:
            pts.append({"t_s": round(max(pts[-1]["t_s"], t0 - ramp_s), 3), "gain_db": last})
        pts.append({"t_s": round(t0, 3), "gain_db": g})
        last = g
    changed = sum(1 for g in gains if g != 0.0)
    extra: Dict[str, Any] = {}
    if max_boost_db is not None:
        extra = {"max_boost_db": max_boost_db, "skipped_quiet": quiet_pieces(phrases, skipped, tgt)}
        extra["skipped_quiet_count"] = len(extra["skipped_quiet"])
    return {"target_phrase_lufs": round(tgt, 1), "phrases": len(phrases), "phrases_changed": changed,
            "max_gain_db": max_gain_db, "points": pts, **extra,
            "spread_before_db": round(float(np.percentile(levels, 90) - np.percentile(levels, 10)), 1) if len(levels) > 3 else None,
            "spread_after_db_estimate": round(float(np.percentile(levels + np.array(gains), 90) -
                                                    np.percentile(levels + np.array(gains), 10)), 1) if len(levels) > 3 else None}
