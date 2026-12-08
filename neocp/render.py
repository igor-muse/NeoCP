"""Offline render helpers: locate the open project's folder, pick speech fragments from long recordings,
and find the file Cubase's Render in Place just wrote."""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

AUDIO_EXT = (".wav", ".w64", ".aif", ".aiff", ".flac")


def _defaults_xml_candidates() -> List[Path]:
    out: List[Path] = []
    if sys.platform == "win32":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "Steinberg"
    else:
        root = Path.home() / "Library" / "Preferences"
    if root.is_dir():
        for d in root.iterdir():
            if d.is_dir() and re.match(r"(Cubase|Nuendo)", d.name):
                f = d / "Defaults.xml"
                if f.is_file():
                    out.append(f)
    out.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return out


def _open_project_name() -> Optional[str]:
    """Name of the project open in Cubase, from its Project window title ('Cubase Pro Project - Name')."""
    try:
        from . import winui
        for _h, title in winui.host_windows():
            low = title.lower()
            if low.startswith(("cubase", "nuendo")) and " - " in title and "project" in low:
                # an unsaved project may carry a trailing '*'
                return title.split(" - ", 1)[1].strip().rstrip("*").strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def _holds_project(folder: Path, name: str) -> bool:
    return (folder / f"{name}.cpr").is_file()


def project_dir(explicit: Optional[str] = None) -> Path:
    """Folder of the project open in Cubase: explicit argument, NEOCP_PROJECT_DIR, or a project folder recorded
    in Cubase's Defaults.xml. Renders are looked for in it, so it must be the open project's folder: when the
    open project is known (its Project window title), a folder without '<name>.cpr' is refused, also an explicit
    one; when it is not known, only an explicit folder (argument or NEOCP_PROJECT_DIR) is accepted."""
    name = _open_project_name()
    for cand in (explicit, os.environ.get("NEOCP_PROJECT_DIR")):
        if cand:
            p = Path(os.path.expanduser(cand))
            if not p.is_dir():
                raise FileNotFoundError(f"project folder not found: {p}")
            if name and not _holds_project(p, name):
                raise FileNotFoundError(f"{p} has no '{name}.cpr': it is not the folder of the project open in "
                                        "Cubase. Pass the open project's folder as project_dir")
            return p
    if not name:
        raise FileNotFoundError("cannot tell which project is open in Cubase (no Project window title), so its "
                                "folder cannot be chosen safely: pass project_dir or set NEOCP_PROJECT_DIR")
    found: List[Path] = []
    for xml in _defaults_xml_candidates():
        try:
            text = xml.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in re.finditer(r'<string name="Project" value="([^"]+)"', text):
            if Path(m.group(1)).is_dir():
                found.append(Path(m.group(1)))
    # several Cubase versions each keep a Defaults.xml, and the newest file can come from another version that
    # was only started: only the folder that holds the project open in Cubase counts
    for d in found:
        if _holds_project(d, name):
            return d
    raise FileNotFoundError(f"the folder of the open project '{name}' is not among the project folders Cubase "
                            "recorded: pass project_dir (the folder that holds "
                            f"'{name}.cpr') or set NEOCP_PROJECT_DIR")


def audio_files(folder: Path) -> Dict[str, Tuple[int, float]]:
    out: Dict[str, Tuple[int, float]] = {}
    if folder.is_dir():
        for f in folder.iterdir():
            if f.suffix.lower() in AUDIO_EXT and f.is_file():
                st = f.stat()
                out[str(f)] = (st.st_size, st.st_mtime)
    return out


class RenderFileError(RuntimeError):
    """The file a render wrote cannot be identified or read safely."""


def _changed(now: Dict[str, Tuple[int, float]], before: Dict[str, Tuple[int, float]], since: float,
             min_bytes: int) -> List[str]:
    return [p for p, (size, mtime) in now.items()
            if size > min_bytes and mtime >= since - 1 and before.get(p) != (size, mtime)]


def wait_new_file(folder: Path, before: Dict[str, Tuple[int, float]], since: float, timeout: float = 120.0,
                  settle: float = 1.0, min_bytes: int = 44) -> Optional[Path]:
    """Wait for a new (or rewritten) non-empty audio file in folder whose size stops growing. More than one
    such file (another render or a recording writing to the same folder) raises RenderFileError: which one is
    this render cannot be told."""
    deadline = time.monotonic() + timeout  # since stays wall-clock time: it is compared with file mtimes
    last: Dict[str, int] = {}
    stable_since: Dict[str, float] = {}
    while time.monotonic() < deadline:
        now = audio_files(folder)
        changed = _changed(now, before, since, min_bytes)
        if len(changed) > 1:
            raise RenderFileError(f"{len(changed)} audio files changed in {folder} during the render "
                                  f"({[Path(p).name for p in changed]}): which one is this render cannot be told")
        for path in changed:
            size = now[path][0]
            if last.get(path) == size:
                if time.monotonic() - stable_since.get(path, time.monotonic()) >= settle:
                    return Path(path)
            else:
                last[path] = size
                stable_since[path] = time.monotonic()
        time.sleep(0.25)
    return None


def wait_readable(path: Path, timeout: float = 15.0) -> float:
    """Length in seconds once the file's header is complete. Cubase writes the samples first and the WAV
    header's length when it closes the file, so a finished-looking file can read as 0 s for a moment. A file
    still unreadable after timeout raises RenderFileError (its length cannot be checked)."""
    deadline = time.monotonic() + timeout
    got = duration_s(path)
    while (got is None or got < 0.05) and time.monotonic() < deadline:
        time.sleep(0.5)
        got = duration_s(path)
    if got is None or got < 0.05:
        raise RenderFileError(f"{path.name} cannot be read as audio (its header is incomplete or broken)")
    return got


def duration_s(path: Path) -> Optional[float]:
    """Length of an audio file in seconds (None if it cannot be read)."""
    try:
        import soundfile as sf
        info = sf.info(str(path))
        return info.frames / float(info.samplerate)
    except Exception:  # noqa: BLE001
        return None


def _frame_stats(path: str, frame_s: float = 0.05, block_s: float = 30.0) -> Tuple[np.ndarray, np.ndarray, int, float]:
    """Stream a (possibly hours long) file: per-frame RMS (dBFS) and 4–10 kHz share (dB) of a mono mix."""
    import soundfile as sf
    with sf.SoundFile(path) as f:
        sr = f.samplerate
        hop = max(1, int(sr * frame_s))
        rms: List[np.ndarray] = []
        hf: List[np.ndarray] = []
        block = hop * max(1, int(block_s / frame_s))
        for data in f.blocks(blocksize=block, dtype="float32", always_2d=True):
            x = data.mean(axis=1)
            n = len(x) // hop
            if n == 0:
                continue
            fr = x[: n * hop].reshape(n, hop)
            e = np.mean(fr ** 2, axis=1) + 1e-12
            rms.append(10 * np.log10(e))
            spec = np.abs(np.fft.rfft(fr * np.hanning(hop), axis=1)) ** 2
            freqs = np.fft.rfftfreq(hop, 1 / sr)
            band = spec[:, (freqs >= 4000) & (freqs <= 10000)].sum(axis=1)
            tot = spec.sum(axis=1) + 1e-12
            hf.append(10 * np.log10(band / tot + 1e-9))
        duration = f.frames / sr
    return (np.concatenate(rms) if rms else np.zeros(0)), (np.concatenate(hf) if hf else np.zeros(0)), sr, duration


def speech_segments(path: str, length_s: float = 20.0, frame_s: float = 0.05,
                    threshold_db: Optional[float] = None) -> Dict[str, Any]:
    """Find speech in a long recording and pick representative windows of length_s seconds:
    loudest, quietest (still speech), most sibilant, and the one with most pause (noise floor)."""
    rms, hf, sr, duration = _frame_stats(path, frame_s)
    if len(rms) == 0:
        raise ValueError("empty audio file")
    floor = float(np.percentile(rms, 10))
    thr = threshold_db if threshold_db is not None else max(floor + 12.0, -60.0)
    speech = rms > thr
    win = max(1, int(length_s / frame_s))
    if len(rms) < win:
        win = len(rms)
    csum = lambda a: np.concatenate([[0.0], np.cumsum(a)])  # noqa: E731
    sp = csum(speech.astype(float))
    lin = csum(np.where(speech, 10 ** (rms / 10), 0.0))
    hfs = csum(np.where(speech, hf, 0.0))
    starts = np.arange(0, len(rms) - win + 1, max(1, int(1.0 / frame_s)))
    sp_w = sp[starts + win] - sp[starts]
    ratio = sp_w / win
    with np.errstate(divide="ignore", invalid="ignore"):
        level = 10 * np.log10((lin[starts + win] - lin[starts]) / np.maximum(sp_w, 1) + 1e-12)
        sib = (hfs[starts + win] - hfs[starts]) / np.maximum(sp_w, 1)
    busy = ratio >= 0.6
    picks: Dict[str, Any] = {}

    def add(name: str, idx: Optional[int]) -> None:
        if idx is None:
            return
        s = float(starts[idx] * frame_s)
        picks[name] = {"start_s": round(s, 2), "end_s": round(s + win * frame_s, 2),
                       "speech_ratio": round(float(ratio[idx]), 2), "speech_level_db": round(float(level[idx]), 1)}

    if busy.any():
        cand = np.where(busy)[0]
        add("loudest", int(cand[np.argmax(level[cand])]))
        add("quietest", int(cand[np.argmin(level[cand])]))
        add("most_sibilant", int(cand[np.argmax(sib[cand])]))
    pausy = (ratio > 0.2) & (ratio < 0.6)
    if pausy.any():
        cand = np.where(pausy)[0]
        add("with_pauses", int(cand[np.argmin(ratio[cand])]))
    # contiguous speech regions (gaps under 0.5 s are bridged)
    regions: List[Tuple[float, float]] = []
    gap = int(0.5 / frame_s)
    i, n = 0, len(speech)
    while i < n:
        if speech[i]:
            j = i
            while j < n and (speech[j] or (j + gap < n and speech[j:j + gap].any())):
                j += 1
            regions.append((i * frame_s, j * frame_s))
            i = j
        else:
            i += 1
    total = sum(e - s for s, e in regions)
    return {"file": path, "duration_s": round(duration, 1), "sample_rate": sr,
            "noise_floor_db": round(floor, 1), "speech_threshold_db": round(thr, 1),
            "speech_s": round(total, 1), "speech_regions": len(regions),
            "first_speech_s": round(regions[0][0], 2) if regions else None, "picks": picks}
