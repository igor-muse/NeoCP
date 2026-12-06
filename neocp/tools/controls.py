"""Control Room and raw control slots."""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..bridge import CubaseError
from ..app import TrackRef, bridge, tool
from ..clients.mixer import _flag, _set_level, _val
from .common import _select


@tool
def control_room(level: Optional[float] = None, mute: Optional[bool] = None, dim: Optional[bool] = None,
                 click: Optional[bool] = None, click_level: Optional[float] = None,
                 reference_level: Optional[bool] = None, talkback: Optional[bool] = None) -> Dict[str, Any]:
    """Control Room main monitor (Cubase Pro / Nuendo with Control Room enabled). Levels normalized 0..1."""
    b = bridge()
    if not b.has("cr.level"):
        raise CubaseError("Control Room is not available")
    for key, v in (("cr.level", level), ("cr.clicklevel", click_level)):
        if v is not None:
            b.set_and_wait(key, v)
    for key, v in (("cr.mute", mute), ("cr.dim", dim), ("cr.click", click), ("cr.reflevel", reference_level),
                   ("cr.talkback", talkback)):
        if v is not None:
            b.set_and_wait(key, 1.0 if v else 0.0)
    return {k: _val(b, f"cr.{k}") for k in ("level", "mute", "dim", "click", "clicklevel", "reflevel", "talkback",
                                             "listen", "bypassinserts") if b.has(f"cr.{k}")}


_CR_KINDS = ("phones", "cue")


@tool
def control_room_channel(kind: str = "phones", index: int = 0, level_db: Optional[float] = None,
                         level: Optional[float] = None, mute: Optional[bool] = None, click: Optional[bool] = None,
                         click_level: Optional[float] = None, talkback: Optional[bool] = None,
                         talkback_level: Optional[float] = None, source: Optional[float] = None) -> Dict[str, Any]:
    """Control Room phones or cue channel (kind 'phones' | 'cue', index from 0): level (dB or normalized 0..1),
    mute, click on/off and level, talkback on/off and level, and source (normalized: switches between the main mix
    and the channel's cue mix). Call with no values to read the channel. Cubase Pro / Nuendo with Control Room on."""
    if kind not in _CR_KINDS:
        raise ValueError(f"kind must be one of {_CR_KINDS}")
    b = bridge()
    p = f"cr.{kind}{int(index)}"
    if not b.has(f"{p}.level"):
        avail = sorted({k.split(".")[1] for k in b.keys if k.startswith("cr.") and k.count(".") >= 2})
        raise CubaseError(f"Control Room {kind} channel {index} is not available (have: {avail or 'none'})")
    if level_db is not None or level is not None:
        _set_level(b, f"{p}.level", level_db, level)
    for key, v in (("mute", mute), ("click", click), ("talkback", talkback)):
        if v is not None:
            b.set_and_wait(f"{p}.{key}", 1.0 if v else 0.0)
    for key, v in (("clicklevel", click_level), ("talkbacklevel", talkback_level), ("mixsource", source)):
        if v is not None:
            b.set_and_wait(f"{p}.{key}", float(v))
    out: Dict[str, Any] = {"kind": kind, "index": int(index), "name": (b.objects.get(p) or {}).get("title"),
                           "level_display": b.display(f"{p}.level")}
    for key in ("level", "mute", "click", "clicklevel", "talkback", "talkbacklevel", "mixsource"):
        if b.has(f"{p}.{key}"):
            out[key] = _val(b, f"{p}.{key}")
    if b.get(f"{p}.level")["value"] is None:
        out["note"] = (f"Cubase sends no values for {kind} channel {index}: it is not set up in Audio Connections > "
                       "Control Room (add a Phones or Cue channel there)")
    return out


@tool
def set_cue_send(cue: int, track: Optional[TrackRef] = None, level_db: Optional[float] = None,
                 on: Optional[bool] = None, pan: Optional[float] = None, pre_fader: Optional[bool] = None,
                 normalized: Optional[float] = None) -> Dict[str, Any]:
    """Control Room cue send (cue 0-3) of a track (selected track if omitted): level in dB (or normalized 0..1),
    on/off, pan (normalized 0..1, 0.5 = centre), pre/post fader. Call with no values to read it. Needs Control
    Room with cue channels (Cubase Pro / Nuendo)."""
    b = bridge()
    name = _select(b, track)["name"] if track is not None else b.channel_title("sel")
    p = f"sel.cue{int(cue)}"
    if not b.has(f"{p}.level"):
        raise CubaseError(f"cue send {cue} is not available (Control Room off or not Cubase Pro?)")
    if on is not None:
        b.set_and_wait(f"{p}.on", 1.0 if on else 0.0)
    if pre_fader is not None:
        b.set_and_wait(f"{p}.prepost", 1.0 if pre_fader else 0.0)
    if pan is not None:
        b.set_and_wait(f"{p}.pan", float(pan))
    if level_db is not None or normalized is not None:
        _set_level(b, f"{p}.level", level_db, normalized)
    out = {"track": name, "cue": int(cue), "destination": (b.objects.get(p) or {}).get("title"),
           "on": _flag(b, f"{p}.on"), "level": _val(b, f"{p}.level"), "level_display": b.display(f"{p}.level"),
           "pan": _val(b, f"{p}.pan"), "pre_fader": _flag(b, f"{p}.prepost")}
    if b.get(f"{p}.level")["value"] is None:
        out["note"] = (f"Cubase sends no values for cue send {cue}: Control Room has no cue channel {cue} (add Cue "
                       "channels in Audio Connections > Control Room)")
    return out


@tool
def list_controls(prefix: str = "") -> Dict[str, Any]:
    """Advanced: list the bridge's raw control keys (e.g. prefix 'sel.' or 'ch0.') with current values."""
    b = bridge()
    out = {}
    for i, k in enumerate(b.keys):
        if b.kinds[i] == "v" and k.startswith(prefix):
            out[k] = _val(b, k)
        if len(out) >= 300:
            break
    return out


@tool
def set_control(key: str, value: float) -> Dict[str, Any]:
    """Advanced: set any raw control (see list_controls) to a normalized 0..1 value."""
    b = bridge()
    st = b.set_and_wait(key, value)
    return {"key": key, **st}
