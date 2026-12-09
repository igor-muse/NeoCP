"""Settings from environment variables, read and checked when they are used (never at import).

An invalid value is an error naming the variable, raised before the operation that needs it changes
anything; a missing or empty one takes the default. check() lists every problem at once (run_selftest).
"""
from __future__ import annotations

import math
import os
from typing import Dict, List, Optional


def _raw(name: str) -> Optional[str]:
    v = os.environ.get(name)
    return v.strip() if v is not None and v.strip() else None


def env_int(name: str, default: int, lo: int, hi: int) -> int:
    v = _raw(name)
    if v is None:
        return default
    try:
        n = int(v)
    except ValueError:
        raise ValueError(f"{name}={v!r} is not an integer") from None
    if not lo <= n <= hi:
        raise ValueError(f"{name}={n} is outside {lo}..{hi}")
    return n


def env_float(name: str, default: float, lo: float, hi: float) -> float:
    v = _raw(name)
    if v is None:
        return default
    try:
        x = float(v)
    except ValueError:
        raise ValueError(f"{name}={v!r} is not a number") from None
    if not math.isfinite(x) or not lo <= x <= hi:
        raise ValueError(f"{name}={v} is outside {lo:g}..{hi:g}")
    return x


def env_choice(name: str, default: str, choices: List[str]) -> str:
    v = _raw(name)
    if v is None:
        return default
    if v.lower() not in choices:
        raise ValueError(f"{name}={v!r} must be one of {', '.join(choices)}")
    return v.lower()


def env_str(name: str, default: str) -> str:
    return _raw(name) or default


# --- the settings ---------------------------------------------------------------------------------------------

def seq_per_idle() -> int:
    """Steps of an edit batch the MIDI Remote script runs per idle cycle."""
    return env_int("NEOCP_SEQ_PER_IDLE", 6, 1, 64)


def record_latency_s() -> float:
    """Offset of played notes / automation against the record start (NEOCP_RECORD_LATENCY_MS, may be < 0)."""
    return env_float("NEOCP_RECORD_LATENCY_MS", 0.0, -2000.0, 2000.0) / 1000.0


def listen_latency_s() -> float:
    """Largest delay from Cubase's transport position to the sound reaching the capture device (Cubase's output
    latency plus the loopback's), NEOCP_LISTEN_LATENCY_MS, default 300 ms. listen_to_cubase keeps this much
    off the start of a measured section, so set it at least as high as the real delay."""
    return env_float("NEOCP_LISTEN_LATENCY_MS", 300.0, 0.0, 2000.0) / 1000.0


def write_mode() -> str:
    return env_choice("NEOCP_WRITE_MODE", "nrpn", ["nrpn", "sysex"])


def port_names() -> Dict[str, str]:
    return {"to_cubase": env_str("NEOCP_PORT_TO_CUBASE", "NeoCP to Cubase"),
            "from_cubase": env_str("NEOCP_PORT_FROM_CUBASE", "NeoCP from Cubase"),
            "notes": env_str("NEOCP_PORT_NOTES", "NeoCP Notes")}


def check() -> List[str]:
    """Every invalid setting, as messages (empty = all fine)."""
    out = []
    for f in (seq_per_idle, record_latency_s, listen_latency_s, write_mode, port_names):
        try:
            f()
        except ValueError as e:
            out.append(str(e))
    return out
