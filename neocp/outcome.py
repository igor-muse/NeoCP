"""Operation-scoped results shared by every tool: writes Cubase did not confirm, independent cleanup steps,
three-state confirmations and errors that carry what was already done."""
from __future__ import annotations

import contextlib
import contextvars
import enum
from typing import Any, Callable, Dict, Iterator, List, Optional

from .bridge import CubaseError

_writes: contextvars.ContextVar[Optional[List[str]]] = contextvars.ContextVar("neocp_unconfirmed", default=None)


class Check(str, enum.Enum):
    """Result of asking Cubase to confirm something. UNAVAILABLE means Cubase has no way to tell (the capability
    is missing); only then may a caller fall back to a weaker source. REJECTED means Cubase answered and the
    answer contradicts the request, or the answer was incomplete."""
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"


@contextlib.contextmanager
def operation() -> Iterator[List[str]]:
    """Collect unconfirmed writes for one tool call (independent of when the bridge is created)."""
    log: List[str] = []
    token = _writes.set(log)
    try:
        yield log
    finally:
        _writes.reset(token)


def record_unconfirmed(key: str) -> None:
    log = _writes.get()
    if log is not None:
        log.append(key)


def unconfirmed() -> List[str]:
    return sorted(set(_writes.get() or []))


def forget_unconfirmed(since: int) -> None:
    """Drop entries recorded after position ``since`` (a step that judges its own writes, e.g. a sweep)."""
    log = _writes.get()
    if log is not None:
        del log[since:]


def unconfirmed_count() -> int:
    return len(_writes.get() or [])


class OperationError(CubaseError):
    """A failure that already changed or emitted something: ``details`` (partial results, cleanup problems) is
    returned to the caller next to the error."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.details: Dict[str, Any] = dict(details or {})


class Cleanup:
    """Run restore steps independently: every step runs even when an earlier one raised, and each failure is
    kept as a problem."""

    def __init__(self) -> None:
        self.problems: List[str] = []

    def run(self, what: str, fn: Callable[[], Any]) -> bool:
        try:
            fn()
            return True
        except Exception as e:  # noqa: BLE001 - every cleanup step must run
            self.problems.append(f"{what}: {e}")
            return False

    def attach(self, err: Optional[BaseException]) -> None:
        """Put the problems onto the error in flight (its details), never replacing it."""
        if self.problems and isinstance(err, CubaseError):
            if not isinstance(getattr(err, "details", None), dict):
                err.details = {}
            err.details.setdefault("cleanup_problems", []).extend(self.problems)

    def report(self, res: Dict[str, Any]) -> Dict[str, Any]:
        """Put the problems into a result (cleanup_problems) and return it."""
        if self.problems:
            res.setdefault("cleanup_problems", []).extend(self.problems)
        return res
