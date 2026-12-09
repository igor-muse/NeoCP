"""Channel strip of the selected track: EQ, pre-filter, inserts, strip modules, quick controls."""
from __future__ import annotations

import time
from typing import Any, Dict, Optional

from ..bridge import CubaseBridge
from ..clients.directaccess import _selected_title
from .. import validate as V
from ..app import TrackRef, bridge, tool
from ..clients.mixer import _flag, _val
from .common import _plugin, _select


def _target(b: CubaseBridge, track: Optional[TrackRef]) -> Dict[str, Any]:
    if track is not None:
        return _select(b, track)
    return {"name": _selected_title(b)}


@tool
def set_eq_band(band: int, track: Optional[TrackRef] = None, on: Optional[bool] = None, gain_db: Optional[float] = None,
                freq_hz: Optional[float] = None, q: Optional[float] = None, filter_type: Optional[float] = None) -> Dict[str, Any]:
    """Channel EQ of a track (selected track if omitted). band 1-4. gain_db (-24..24), freq_hz (20..20000),
    q (display value), filter_type as normalized 0..1 (Cubase cycles through band types)."""
    V.integer("band", band, 1, 4)
    V.optional_finite("gain_db", gain_db, -24.0, 24.0)
    V.optional_finite("freq_hz", freq_hz, 20.0, 20000.0)
    if q is not None:
        V.positive("q", q, 100.0)
    V.unit("filter_type", filter_type)
    b = bridge()
    tgt = _target(b, track)
    p = f"sel.eq{int(band)}"
    if on is not None:
        b.set_and_wait(f"{p}.on", 1.0 if on else 0.0)
    elif any(v is not None for v in (gain_db, freq_hz, q)):
        b.set_and_wait(f"{p}.on", 1.0)
    if gain_db is not None:
        b.set_display_target(f"{p}.gain", gain_db, tolerance=0.1)
    if freq_hz is not None:
        b.set_display_target(f"{p}.freq", freq_hz, tolerance=max(1.0, freq_hz * 0.01), iterations=16)
    if q is not None:
        b.set_display_target(f"{p}.q", q, tolerance=0.05)
    if filter_type is not None:
        b.set_and_wait(f"{p}.type", filter_type)
    return {"track": tgt.get("name"), "band": band, "on": _flag(b, f"{p}.on"), "gain": _val(b, f"{p}.gain"),
            "freq": _val(b, f"{p}.freq"), "q": _val(b, f"{p}.q"), "type": _val(b, f"{p}.type")}


@tool
def set_pre_filter(track: Optional[TrackRef] = None, low_cut_hz: Optional[float] = None, low_cut_on: Optional[bool] = None,
                   high_cut_hz: Optional[float] = None, high_cut_on: Optional[bool] = None,
                   gain_db: Optional[float] = None, phase_invert: Optional[bool] = None,
                   bypass: Optional[bool] = None) -> Dict[str, Any]:
    """Pre-section of the channel strip: low/high cut filters, input gain, phase, bypass."""
    for n_, v_ in (("low_cut_hz", low_cut_hz), ("high_cut_hz", high_cut_hz)):
        if v_ is not None:
            V.positive(n_, v_)
    b = bridge()
    tgt = _target(b, track)
    if low_cut_on is not None or low_cut_hz is not None:
        b.set_and_wait("sel.pre.lcon", 1.0 if (low_cut_on is not False) else 0.0)
    if low_cut_hz is not None:
        b.set_display_target("sel.pre.lcfreq", low_cut_hz, tolerance=max(1.0, low_cut_hz * 0.01), iterations=16)
    if high_cut_on is not None or high_cut_hz is not None:
        b.set_and_wait("sel.pre.hcon", 1.0 if (high_cut_on is not False) else 0.0)
    if high_cut_hz is not None:
        b.set_display_target("sel.pre.hcfreq", high_cut_hz, tolerance=max(5.0, high_cut_hz * 0.01), iterations=16)
    if gain_db is not None:
        # Cubase pre gain is linear (value = 0.5 + dB / 96): start the search where the target should be
        b.set_display_target("sel.pre.gain", gain_db, tolerance=0.1, guess=lambda db: 0.5 + db / 96.0)
    if phase_invert is not None:
        b.set_and_wait("sel.pre.phase", 1.0 if phase_invert else 0.0)
    if bypass is not None:
        b.set_and_wait("sel.pre.bypass", 1.0 if bypass else 0.0)
    return {"track": tgt.get("name"), **{k: _val(b, f"sel.pre.{k}") for k in
                                         ("bypass", "gain", "phase", "lcon", "lcfreq", "hcon", "hcfreq")}}


@tool
def set_strip_module(module: str, track: Optional[TrackRef] = None, active: Optional[bool] = None,
                     bypass: Optional[bool] = None, open_editor: Optional[bool] = None) -> Dict[str, Any]:
    """Channel-strip modules: module = gate | comp | tools | sat | limit. Toggle active / bypass / editor."""
    if module not in ("gate", "comp", "tools", "sat", "limit"):
        raise ValueError("module must be gate|comp|tools|sat|limit")
    b = bridge()
    tgt = _target(b, track)
    pre = f"sel.strip.{module}"
    if not b.has(f"{pre}.on"):
        raise ValueError("module must be gate|comp|tools|sat|limit")
    for k, v in (("on", active), ("bypass", bypass), ("edit", open_editor)):
        if v is not None:
            b.set_and_wait(f"{pre}.{k}", 1.0 if v else 0.0)
    return {"track": tgt.get("name"), "module": module, **_plugin(b, pre)}


@tool
def set_insert_state(slot: int, track: Optional[TrackRef] = None, active: Optional[bool] = None,
                     bypass: Optional[bool] = None, open_editor: Optional[bool] = None) -> Dict[str, Any]:
    """Insert slot (0-15) of a track: activate/deactivate, bypass, open/close the plug-in window."""
    V.integer("slot", slot, 0, 15)
    b = bridge()
    tgt = _target(b, track)
    pre = f"sel.ins{int(slot)}"
    for k, v in (("on", active), ("bypass", bypass), ("edit", open_editor)):
        if v is not None:
            b.set_and_wait(f"{pre}.{k}", 1.0 if v else 0.0)
    return {"track": tgt.get("name"), "slot": slot, **_plugin(b, pre)}


@tool
def set_instrument_parameter(index: int, value: float, track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Set parameter #index (0-15) of the current parameter bank of the track's instrument (normalized 0..1).
    Use instrument_parameter_bank to page; get_selected_track_info lists names/values."""
    V.integer("index", index, 0, 15)
    V.finite("value", value, 0.0, 1.0)
    b = bridge()
    tgt = _target(b, track)
    st = b.set_and_wait(f"sel.inst.p{int(index)}", value)
    return {"track": tgt.get("name"), "parameter": st["value_title"], "value": st["value"], "display": b.display(f"sel.inst.p{int(index)}")}


@tool
def instrument_parameter_bank(direction: str = "next") -> Dict[str, Any]:
    """Page the selected instrument's 16-parameter bank: next | prev | reset."""
    if direction not in ("next", "prev", "reset"):
        raise ValueError("direction must be next | prev | reset")
    b = bridge()
    b.action(f"inst_params_{direction}")
    time.sleep(0.2)
    return {"parameters": [{"index": i, **_val(b, f"sel.inst.p{i}")} for i in range(16) if b.has(f"sel.inst.p{i}")]}


@tool
def set_quick_control(index: int, value: float, track: Optional[TrackRef] = None, focused: bool = False) -> Dict[str, Any]:
    """Set track quick control 0-7 (normalized 0..1). focused=True targets the focused quick controls instead."""
    V.integer("index", index, 0, 7)
    V.finite("value", value, 0.0, 1.0)
    b = bridge()
    if focused:
        key = f"fqc{int(index)}"
        tgt = {"name": "focused"}
    else:
        tgt = _target(b, track)
        key = f"sel.qc{int(index)}"
    st = b.set_and_wait(key, value)
    return {"track": tgt.get("name"), "quick_control": index, "name": st["value_title"], "display": b.display(key)}
