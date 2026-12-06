"""Mixer client helpers: values of the MIDI Remote mirror (flags, levels, fader dB)."""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..bridge import CubaseBridge, _parse_number


def _flag(b: CubaseBridge, key: str) -> Optional[bool]:
    v = b.value(key)
    return None if v is None else v > 0.5


def _val(b: CubaseBridge, key: str) -> Dict[str, Any]:
    if not b.has(key):
        return {}
    st = b.get(key)
    out = {"value": None if st["value"] is None else round(st["value"], 4)}
    if st["display"] is not None:
        out["display"] = b.display(key)
    if st["value_title"]:
        out["name"] = st["value_title"]
    return out


def _set_toggle(b: CubaseBridge, key: str, on: bool) -> Dict[str, Any]:
    st = b.set_and_wait(key, 1.0 if on else 0.0)
    return {"control": key, "on": st["value"] is not None and st["value"] > 0.5}


def _set_level(b: CubaseBridge, key: str, db: Optional[float], normalized: Optional[float]) -> Dict[str, Any]:
    if normalized is not None:
        st = b.set_and_wait(key, float(normalized))
    elif db is not None:
        if db <= -120:
            st = b.set_and_wait(key, 0.0)
        else:
            st = b.set_display_target(key, float(db), tolerance=0.1)
    else:
        raise ValueError("give db or normalized")
    return {"control": key, "value": st["value"], "display": b.display(key)}


def _fader_db(b: CubaseBridge, key: str) -> Optional[float]:
    return _parse_number(b.display(key))
