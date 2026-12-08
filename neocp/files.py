"""Files NeoCP writes: collision-free names, atomic replacement and a cross-process lock. No Cubase here."""
from __future__ import annotations

import contextlib
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Iterator, Optional, Union

PathLike = Union[str, Path]


def safe_part(text: str, default: str = "item") -> str:
    """A file-name fragment: letters, digits, dot, dash and underscore only."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text or "").strip()).strip("._") or default


def stamp() -> str:
    """Time stamp to the millisecond plus a random suffix: two saves in the same second never share a name."""
    t = time.time()
    return f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(t))}{int(t * 1000) % 1000:03d}-{uuid.uuid4().hex[:6]}"


def unique_path(folder: PathLike, stem: str, suffix: str) -> Path:
    """A path in folder that does not exist yet: <stem>_<stamp><suffix>, created empty right away (O_EXCL), so
    two concurrent callers can never get the same one."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for _ in range(20):
        p = folder / f"{stem}_{stamp()}{suffix}"
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            continue
        os.close(fd)
        return p
    raise OSError(f"could not create a unique file name in {folder}")


def temp_beside(target: PathLike, suffix: Optional[str] = None) -> Path:
    """A fresh, unpredictable temporary file in the target's folder (same volume, so os.replace is atomic)."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=suffix or f"{target.suffix}.part",
                                dir=str(target.parent))
    os.close(fd)
    return Path(name)


def atomic_write_text(path: PathLike, text: str, encoding: str = "utf-8") -> None:
    """Write text to a temporary file next to path and move it into place: readers see the old or the new
    content, never a half-written file."""
    path = Path(path)
    tmp = temp_beside(path, suffix=".tmp")
    try:
        with open(tmp, "w", encoding=encoding, newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


@contextlib.contextmanager
def file_lock(path: PathLike, timeout: float = 10.0, stale_s: float = 60.0) -> Iterator[None]:
    """Exclusive lock between processes: a '<path>.lock' file created with O_EXCL. A lock file older than
    stale_s (a crashed writer) is broken. Raises TimeoutError when the lock cannot be taken in time."""
    lock = Path(f"{path}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > stale_s:
                    os.remove(lock)
                    continue
            except OSError:
                continue
            if time.monotonic() > deadline:
                raise TimeoutError(f"{path} is locked by another NeoCP process ({lock})")
            time.sleep(0.05)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.remove(lock)


def same_file(a: PathLike, b: PathLike) -> bool:
    """Whether two paths name the same file (also through links or different spellings)."""
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
    except OSError:
        pass
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
