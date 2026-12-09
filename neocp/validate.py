"""Shared input validation for tool arguments and pure helpers.

Every check raises ValueError naming the argument, before anything is sent to Cubase. The MCP layer
(neocp.app.tool) also rejects any non-finite float anywhere in the arguments.
"""
from __future__ import annotations

import math
from typing import Any, Optional

MAX_NOTES = 20000          # notes one generator call may produce
MAX_BEATS = 4096.0         # longest generated passage (1024 bars of 4/4)
MAX_REPEAT = 64            # repeats of one key command / tracks added in one call


def finite(name: str, value: Any, lo: Optional[float] = None, hi: Optional[float] = None,
           lo_open: bool = False) -> float:
    """value as a finite float within [lo, hi] (lo excluded when lo_open)."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number, not {value!r}")
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number, not {value!r}") from None
    if not math.isfinite(x):
        raise ValueError(f"{name} must be a finite number, not {value!r}")
    if lo is not None and (x <= lo if lo_open else x < lo):
        raise ValueError(f"{name} must be {'>' if lo_open else '>='} {lo:g} (got {x:g})")
    if hi is not None and x > hi:
        raise ValueError(f"{name} must be <= {hi:g} (got {x:g})")
    return x


def positive(name: str, value: Any, hi: Optional[float] = None) -> float:
    """A strictly positive finite number (durations, rates, steps)."""
    return finite(name, value, 0.0, hi, lo_open=True)


def non_negative(name: str, value: Any, hi: Optional[float] = None) -> float:
    return finite(name, value, 0.0, hi)


def optional_finite(name: str, value: Any, lo: Optional[float] = None, hi: Optional[float] = None) -> Optional[float]:
    return None if value is None else finite(name, value, lo, hi)


def integer(name: str, value: Any, lo: Optional[int] = None, hi: Optional[int] = None) -> int:
    """An integral value within [lo, hi]; 2.0 is accepted, 2.5 and True are not."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, not {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise ValueError(f"{name} must be an integer, not {value!r}")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer, not {value!r}") from None
    if lo is not None and n < lo:
        raise ValueError(f"{name} must be >= {lo} (got {n})")
    if hi is not None and n > hi:
        raise ValueError(f"{name} must be <= {hi} (got {n})")
    return n


def count(name: str, value: Any, hi: int = MAX_REPEAT) -> int:
    """How many times to do something: 1..hi. Zero or negative is an error, never 'once'."""
    return integer(name, value, 1, hi)


def midi_channel(name: str, value: Any) -> int:
    """A MIDI channel as the tools take it: 1..16."""
    return integer(name, value, 1, 16)


MAX_BPM = 999.0


def bpm(name: str, value: Any) -> float:
    return finite(name, value, 1.0, MAX_BPM)


def beats_per_bar(value: Any) -> int:
    return integer("beats_per_bar", value, 1, 32)


def span(start_name: str, start: Any, end_name: str, end: Any, lo: Optional[float] = None) -> tuple:
    """A time range: both finite, end after start."""
    a = finite(start_name, start, lo)
    b = finite(end_name, end, lo)
    if b <= a:
        raise ValueError(f"{end_name} ({b:g}) must be after {start_name} ({a:g})")
    return a, b


def find_non_finite(obj: Any, path: str = "") -> Optional[str]:
    """Path of the first NaN/Infinity float inside nested lists/dicts, or None."""
    if isinstance(obj, float):
        return None if math.isfinite(obj) else (path or "value")
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = find_non_finite(v, f"{path}.{k}" if path else str(k))
            if p:
                return p
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            p = find_non_finite(v, f"{path}[{i}]")
            if p:
                return p
    return None


def unit(name: str, value: Any) -> Optional[float]:
    """An optional normalized control value: None, or a finite number in 0..1."""
    return None if value is None else finite(name, value, 0.0, 1.0)


def level(db: Any, normalized: Any, required: bool = True, max_db: Optional[float] = None,
          db_name: str = "db") -> None:
    """A level given as dB (<= -120 = -inf) or normalized 0..1: at most one of them, and one when required."""
    if db is not None and normalized is not None:
        raise ValueError(f"give {db_name} or normalized, not both")
    if required and db is None and normalized is None:
        raise ValueError(f"give {db_name} or normalized")
    unit("normalized", normalized)
    if db is not None:
        finite(db_name, db, None, max_db)
