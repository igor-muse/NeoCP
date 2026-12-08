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
def file_lock(path: PathLike, timeout: float = 10.0) -> Iterator[None]:
    """Exclusive lock between processes, held by the operating system on '<path>.lock' (fcntl.flock on POSIX,
    msvcrt.locking on Windows): it is released when the holder closes it or dies, so a slow live writer is
    never mistaken for a crashed one and a crashed one never blocks. The lock file itself stays. Raises
    TimeoutError when the lock cannot be taken in time."""
    lock = Path(f"{path}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock), os.O_CREAT | os.O_RDWR)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                _lock_fd(fd)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"{path} is locked by another NeoCP process ({lock})") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                _unlock_fd(fd)
    finally:
        os.close(fd)


if os.name == "nt":  # pragma: no cover - exercised on Windows
    import msvcrt

    def _lock_fd(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # one byte, non-blocking: OSError when another process holds it

    def _unlock_fd(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock_fd(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_fd(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class PublishError(OSError):
    """Publishing several files failed half way and could not be fully rolled back: ``state`` says, per
    destination, what it holds now."""

    def __init__(self, message: str, state: dict):
        super().__init__(message)
        self.state = state


def publish_new(tmp: PathLike, dest: PathLike) -> None:
    """Move a finished temporary file to dest only if dest does not exist, atomically: a file created there in
    the meantime is never replaced (FileExistsError). A hard link is the no-clobber primitive; where the volume
    has none, Windows' rename (which never replaces) or an O_EXCL reservation is used."""
    try:
        os.link(str(tmp), str(dest))
    except FileExistsError:
        raise
    except OSError:
        if os.name == "nt":
            os.rename(str(tmp), str(dest))  # raises FileExistsError when dest exists
            return
        fd = os.open(str(dest), os.O_CREAT | os.O_EXCL | os.O_WRONLY)  # reserve the name, then fill it
        os.close(fd)
        os.replace(str(tmp), str(dest))
        return
    with contextlib.suppress(OSError):
        os.remove(str(tmp))


def publish(pairs: "list[tuple[PathLike, PathLike]]", overwrite: bool) -> None:
    """Move finished temporary files to their destinations as one unit: if any step fails, the destinations
    published so far are rolled back (an earlier file put back, a new one removed) and the error is raised.
    overwrite=False never replaces an existing file (publish_new). When the rollback itself fails, PublishError
    says what each destination holds and where the earlier versions are kept."""
    done: list = []  # (dest, backup or None)
    try:
        for tmp, dest in pairs:
            backup: Optional[Path] = None
            if overwrite and os.path.exists(dest):
                backup = temp_beside(dest, suffix=".previous")
                os.replace(str(dest), str(backup))
            try:
                if overwrite:
                    os.replace(str(tmp), str(dest))
                else:
                    publish_new(tmp, dest)
            except BaseException:
                if backup is not None:
                    os.replace(str(backup), str(dest))
                raise
            done.append((dest, backup))
    except BaseException as e:
        state: dict = {}
        for dest, backup in reversed(done):
            try:
                if backup is not None:
                    os.replace(str(backup), str(dest))
                    state[str(dest)] = "previous version restored"
                else:
                    os.remove(str(dest))
                    state[str(dest)] = "removed (it did not exist before)"
            except OSError as e2:
                state[str(dest)] = (f"NEW version left in place ({e2})" +
                                    (f"; the previous one is {backup}" if backup is not None else ""))
        if any(v.startswith("NEW") for v in state.values()):
            raise PublishError(f"publishing failed ({e}) and could not be fully undone: {state}", state) from e
        raise
    for _dest, backup in done:
        if backup is not None:
            with contextlib.suppress(OSError):
                os.remove(str(backup))


def same_file(a: PathLike, b: PathLike) -> bool:
    """Whether two paths name the same file (also through links or different spellings)."""
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
    except OSError:
        pass
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
