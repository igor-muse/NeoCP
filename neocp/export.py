"""Episode export: streamed loudness measurement, channel conversion, gain, WAV/FLAC/MP3 writing, tags and
chapters. Works block by block, so hours-long files need little memory."""
from __future__ import annotations

import io
import math
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import numpy as np

from .audio import _k_weighting, true_peak

BLOCK_S = 30.0
FORMATS = {".wav": ("WAV", None), ".flac": ("FLAC", None), ".mp3": ("MP3", "MPEG_LAYER_III")}
WAV_SUBTYPES = {16: "PCM_16", 24: "PCM_24", 32: "FLOAT"}
TAG_KEYS = ("title", "artist", "album", "date", "comment", "genre")


def _blocks(path: str, start_s: float, end_s: Optional[float], channels: Optional[int]
            ) -> Iterator[Tuple[np.ndarray, int]]:
    import soundfile as sf
    with sf.SoundFile(path) as f:
        sr = f.samplerate
        first = int(max(0.0, start_s) * sr)
        last = f.frames if end_s is None else min(f.frames, int(end_s * sr))
        if last <= first:
            raise ValueError("empty range")
        f.seek(first)
        pos, n = first, int(BLOCK_S * sr)
        while pos < last:
            data = f.read(min(n, last - pos), dtype="float32", always_2d=True)
            if data.shape[0] == 0:
                break
            pos += data.shape[0]
            yield convert_channels(data, channels), sr


def convert_channels(data: np.ndarray, channels: Optional[int]) -> np.ndarray:
    """channels=1: average of all channels (right for dual mono); 2: mono is copied to both sides."""
    if not channels or channels == data.shape[1]:
        return data
    if channels == 1:
        return data.mean(axis=1, keepdims=True)
    if channels == 2 and data.shape[1] == 1:
        return np.repeat(data, 2, axis=1)
    if channels == 2:
        return data[:, :2]
    raise ValueError("channels must be 1 or 2")


def measure(path: str, start_s: float = 0.0, end_s: Optional[float] = None,
            channels: Optional[int] = None) -> Dict[str, Any]:
    """Integrated loudness (BS.1770 gating on 400 ms blocks, 75 % overlap), sample and true peak, duration,
    streamed. A mono file is measured as one channel (like Cubase and most meters)."""
    ms100: List[np.ndarray] = []
    peak = tp = 0.0
    frames = 0
    sr = 0
    rest: Optional[np.ndarray] = None
    for data, sr in _blocks(path, start_s, end_s, channels):
        frames += data.shape[0]
        n = data.shape[0]
        w = _k_weighting(np.fft.rfftfreq(n, 1 / sr), sr)[:, None]
        kw = np.fft.irfft(np.fft.rfft(data, axis=0) * w, n=n, axis=0)
        sq = (kw.astype(np.float64) ** 2).sum(axis=1)
        if rest is not None:
            sq = np.concatenate([rest, sq])
        step = int(round(0.1 * sr))
        k = len(sq) // step
        ms100.append(sq[:k * step].reshape(k, step).mean(axis=1))
        rest = sq[k * step:]
        pk = float(np.max(np.abs(data)))
        peak = max(peak, pk)
        tp = max(tp, true_peak(data, max_samples=data.shape[0]) if pk > 10 ** (-12 / 20) else pk)
    m = np.concatenate(ms100) if ms100 else np.zeros(0)
    if m.size >= 4:
        blocks = (m[:-3] + m[1:-2] + m[2:-1] + m[3:]) / 4
    else:
        blocks = np.array([m.mean()]) if m.size else np.zeros(0)
    lk = -0.691 + 10 * np.log10(np.maximum(blocks, 1e-20))
    g = blocks[lk > -70]
    integ = None
    if g.size:
        rel = -0.691 + 10 * math.log10(float(g.mean())) - 10
        g2 = g[(-0.691 + 10 * np.log10(g)) > rel]
        if g2.size:
            integ = -0.691 + 10 * math.log10(float(g2.mean()))
    db = lambda x: round(20 * math.log10(x), 2) if x > 0 else None  # noqa: E731
    return {"integrated_lufs": None if integ is None else round(integ, 2), "sample_peak_dbfs": db(peak),
            "true_peak_dbtp": db(tp), "duration_s": round(frames / sr, 3) if sr else 0.0, "sample_rate": sr}


def mp3_level(kbps: int, sr: int, channels: int) -> Tuple[float, int]:
    """libsndfile sets the MP3 bitrate through a 0..1 'compression level' whose mapping is not documented:
    encode a short noise burst at a few levels and take the one closest to kbps. Returns (level, kbps)."""
    import soundfile as sf
    rng = np.random.default_rng(0)
    x = (rng.standard_normal((sr * 2, channels)) * 0.1).astype(np.float32)
    best = (0.0, 0, 1e9)
    for i in range(0, 39):
        lvl = i / 40
        buf = io.BytesIO()
        try:
            with sf.SoundFile(buf, "w", sr, channels, format="MP3", subtype="MPEG_LAYER_III",
                              compression_level=lvl, bitrate_mode="CONSTANT") as f:
                f.write(x)
        except Exception:  # noqa: BLE001
            continue
        got = buf.getbuffer().nbytes * 8 / 2 / 1000
        if abs(got - kbps) < best[2]:
            best = (lvl, int(round(got)), abs(got - kbps))
    if best[2] == 1e9:
        raise RuntimeError("this soundfile/libsndfile cannot write MP3 (needs soundfile >= 0.13)")
    return best[0], best[1]


def chapters_text(chapters: List[Dict[str, Any]]) -> str:
    out = []
    for c in chapters:
        s = int(round(float(c["start_s"])))
        out.append(f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d} {c['title']}")
    return "\n".join(out) + "\n"


def write_id3(path: str, tags: Dict[str, Any], chapters: List[Dict[str, Any]], duration_s: float) -> None:
    from mutagen.id3 import CHAP, COMM, CTOC, ID3, TALB, TCON, TDRC, TIT2, TPE1, CTOCFlags, ID3NoHeaderError
    try:
        id3 = ID3(path)
    except ID3NoHeaderError:
        id3 = ID3()
    frames = {"title": TIT2, "artist": TPE1, "album": TALB, "date": TDRC, "genre": TCON}
    for k, cls in frames.items():
        if tags.get(k):
            id3.setall(cls.__name__, [cls(encoding=3, text=str(tags[k]))])
    if tags.get("comment"):
        id3.setall("COMM", [COMM(encoding=3, lang="eng", desc="", text=str(tags["comment"]))])
    if chapters:
        ids = []
        for i, c in enumerate(chapters):
            t0 = int(round(float(c["start_s"]) * 1000))
            t1 = int(round(float(chapters[i + 1]["start_s"]) * 1000)) if i + 1 < len(chapters) else \
                int(round(duration_s * 1000))
            cid = f"chp{i}"
            ids.append(cid)
            id3.add(CHAP(element_id=cid, start_time=t0, end_time=t1,
                         sub_frames=[TIT2(encoding=3, text=str(c["title"]))]))
        id3.add(CTOC(element_id="toc", flags=CTOCFlags.TOP_LEVEL | CTOCFlags.ORDERED, child_element_ids=ids,
                     sub_frames=[TIT2(encoding=3, text="Chapters")]))
    id3.save(path, v2_version=3)


def check_chapters(chapters: Optional[List[Dict[str, Any]]], duration_s: float) -> List[Dict[str, Any]]:
    out = []
    for c in chapters or []:
        if "start_s" not in c or not str(c.get("title", "")).strip():
            raise ValueError("each chapter needs start_s (seconds from the start of the episode) and title")
        out.append({"start_s": float(c["start_s"]), "title": str(c["title"]).strip()})
    out.sort(key=lambda c: c["start_s"])
    if out and (out[0]["start_s"] < 0 or out[-1]["start_s"] >= duration_s):
        raise ValueError(f"chapter times must be within 0..{duration_s:.1f} s")
    return out


def export(src: str, output: str, start_s: float = 0.0, end_s: Optional[float] = None,
           channels: Optional[int] = None, target_lufs: Optional[float] = None, gain_db: float = 0.0,
           bit_depth: int = 24, mp3_kbps: int = 128, tags: Optional[Dict[str, Any]] = None,
           chapters: Optional[List[Dict[str, Any]]] = None, true_peak_max: float = -1.0) -> Dict[str, Any]:
    """Write src (start_s..end_s) to output. Format from the extension (.wav, .flac, .mp3). Gain: target_lufs
    (measured integrated loudness brought to it) or gain_db; nothing else is changed (no limiter): the
    resulting true peak is reported and a warning is given when it is above true_peak_max."""
    import soundfile as sf
    ext = Path(output).suffix.lower()
    if ext not in FORMATS:
        raise ValueError(f"output must end with one of {sorted(FORMATS)}")
    if channels not in (None, 1, 2):
        raise ValueError("channels must be 1, 2 or None (as the source)")
    with sf.SoundFile(src) as f:
        src_ch, sr = f.channels, f.samplerate
    out_ch = channels or min(src_ch, 2)
    before = measure(src, start_s, end_s, out_ch)
    chapters = check_chapters(chapters, before["duration_s"])
    if target_lufs is not None:
        if before["integrated_lufs"] is None:
            raise ValueError("the source is silent: cannot bring it to target_lufs")
        gain = float(target_lufs) - before["integrated_lufs"]
    else:
        gain = float(gain_db)
    g = 10 ** (gain / 20)
    fmt, subtype = FORMATS[ext]
    kw: Dict[str, Any] = {}
    res: Dict[str, Any] = {"file": output, "format": fmt, "channels": out_ch, "sample_rate": sr}
    if fmt == "MP3":
        lvl, got = mp3_level(int(mp3_kbps), sr, out_ch)
        kw = {"compression_level": lvl, "bitrate_mode": "CONSTANT"}
        res["mp3_kbps"] = got
    else:
        subtype = WAV_SUBTYPES.get(int(bit_depth)) if fmt == "WAV" else {16: "PCM_16", 24: "PCM_24"}.get(int(bit_depth))
        if not subtype:
            raise ValueError("bit_depth must be 16 or 24 (32 = float, WAV only)")
        res["bit_depth"] = bit_depth
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    tmp = output + ".part"
    clipped = 0
    with sf.SoundFile(tmp, "w", sr, out_ch, format=fmt, subtype=subtype, **kw) as f:
        for data, _ in _blocks(src, start_s, end_s, out_ch):
            y = data * g
            if subtype != "FLOAT":
                over = np.abs(y) > 1.0
                clipped += int(over.any(axis=1).sum())
                np.clip(y, -1.0, 1.0, out=y)
            f.write(y)
        if fmt != "MP3":
            for k in TAG_KEYS:
                if (tags or {}).get(k):
                    try:
                        setattr(f, k, str(tags[k]))
                    except Exception:  # noqa: BLE001
                        pass
    os.replace(tmp, output)
    if fmt == "MP3" and (tags or chapters):
        write_id3(output, tags or {}, chapters, before["duration_s"])
    if chapters:
        txt = str(Path(output).with_suffix(".chapters.txt"))
        Path(txt).write_text(chapters_text(chapters), encoding="utf-8")
        res["chapters_file"] = txt
    res.update({"duration_s": before["duration_s"], "gain_db": round(gain, 2), "source": before,
                "result_estimate": {
                    "integrated_lufs": None if before["integrated_lufs"] is None else
                    round(before["integrated_lufs"] + gain, 2),
                    "true_peak_dbtp": None if before["true_peak_dbtp"] is None else
                    round(before["true_peak_dbtp"] + gain, 2)},
                "chapters": chapters, "tags": {k: v for k, v in (tags or {}).items() if v},
                "size_mb": round(os.path.getsize(output) / 1e6, 2)})
    tp = res["result_estimate"]["true_peak_dbtp"]
    warn = []
    if tp is not None and tp > true_peak_max:
        warn.append(f"true peak {tp} dBTP is above {true_peak_max} dBTP: lower target_lufs or put a limiter "
                    "on the track in Cubase and export again")
    if clipped:
        warn.append(f"{clipped} samples were clipped at 0 dBFS")
    if fmt == "MP3":
        warn.append("MP3 encoding can add up to ~0.5 dB of true peak: check the file with master_check")
    if warn:
        res["warnings"] = warn
    return res
