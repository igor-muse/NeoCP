"""Track mixer tools: volume, pan, mute/solo, sends, meters, bank paging."""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..bridge import CubaseError
from ..clients.directaccess import _selected_title
from .. import validate as V
from ..app import TrackRef, bridge, tool
from ..clients.mixer import _flag, _set_level, _val
from .common import _channel_summary, _checked_prefix, _resolve_track, _select, _track_control


@tool
def select_track(track: TrackRef) -> Dict[str, Any]:
    """Select a track by index or name (makes it the target of channel-strip / plug-in tools)."""
    return _select(bridge(), track)


@tool
def set_track_volume(track: TrackRef, db: Optional[float] = None, normalized: Optional[float] = None) -> Dict[str, Any]:
    """Set fader level of a track (index or name) in dB (e.g. -6.0; <= -120 = -inf) or as normalized 0..1."""
    V.level(db, normalized)
    b = bridge()
    pre = _track_control(b, track)
    return _set_level(b, f"{pre}.volume", db, normalized)


@tool
def set_track_pan(track: TrackRef, pan: float) -> Dict[str, Any]:
    """Set pan: -1.0 = hard left, 0 = center, 1.0 = hard right."""
    V.finite("pan", pan, -1.0, 1.0)
    b = bridge()
    pre = _track_control(b, track)
    st = b.set_and_wait(f"{pre}.pan", (max(-1.0, min(1.0, pan)) + 1.0) / 2.0)
    return {"pan": pan, "display": b.display(f"{pre}.pan"), "value": st["value"]}


@tool
def set_track_state(track: TrackRef, mute: Optional[bool] = None, solo: Optional[bool] = None,
                    record_arm: Optional[bool] = None, monitor: Optional[bool] = None,
                    automation_read: Optional[bool] = None, automation_write: Optional[bool] = None,
                    open_editor: Optional[bool] = None, open_instrument: Optional[bool] = None) -> Dict[str, Any]:
    """Set any of mute / solo / record-arm / monitor / automation read / write, or open the track's
    editor / instrument window. Only given flags change."""
    b = bridge()
    idx = _resolve_track(b, track)
    pre = _checked_prefix(b, idx)
    for key, val in (("mute", mute), ("solo", solo), ("rec", record_arm), ("monitor", monitor),
                     ("aread", automation_read), ("awrite", automation_write),
                     ("editor", open_editor), ("instrument", open_instrument)):
        if val is None:
            continue
        if key in ("editor", "instrument"):  # window toggles: Cubase does not always echo them
            b.set_and_wait(f"{pre}.{key}", 1.0 if val else 0.0)
        else:
            b.set_flag(f"{pre}.{key}", bool(val))
    return _channel_summary(b, pre, idx)


@tool
def set_send(track: TrackRef, send_slot: int, level_db: Optional[float] = None, on: Optional[bool] = None,
             pre_fader: Optional[bool] = None, normalized: Optional[float] = None) -> Dict[str, Any]:
    """Configure a send (slot 0-7) of a track: level in dB, on/off, pre/post fader. The send's destination
    must already be assigned in Cubase (see get_track_info → sends[].destination)."""
    V.integer("send_slot", send_slot, 0, 7)
    V.level(level_db, normalized, required=False, db_name="level_db")
    b = bridge()
    pre = _track_control(b, track)
    sp = f"{pre}.send{int(send_slot)}"
    if on is not None:
        b.set_flag(f"{sp}.on", bool(on))
    if pre_fader is not None:
        b.set_flag(f"{sp}.prepost", bool(pre_fader))
    if level_db is not None or normalized is not None:
        _set_level(b, f"{sp}.level", level_db, normalized)
    return {"destination": (b.objects.get(sp) or {}).get("title"), "on": _flag(b, f"{sp}.on"),
            "level": _val(b, f"{sp}.level"), "pre_fader": _flag(b, f"{sp}.prepost")}


@tool
def mixer_overview() -> Dict[str, Any]:
    """Compact mixer table of all mirrored tracks (volume dB, pan, M/S/R) plus live meters."""
    b = bridge()
    meters = {}
    try:
        for sid, v in b.request("meters")["slots"]:
            k = b.key_of(sid)
            if k:
                meters[k] = v
    except CubaseError:
        pass
    rows = []
    for c in b.bank_channels():
        pre = f"ch{c['bank_slot']}"
        rows.append({"index": c["index"], "name": c["name"], "volume": b.display(f"{pre}.volume"),
                     "pan": b.display(f"{pre}.pan"), "mute": _flag(b, f"{pre}.mute"), "solo": _flag(b, f"{pre}.solo"),
                     "arm": _flag(b, f"{pre}.rec"), "meter": meters.get(f"{pre}.meter"),
                     "peak": meters.get(f"{pre}.meterpeak"), "clip": meters.get(f"{pre}.meterclip")})
    return {"tracks": rows}


@tool
def get_meters() -> Dict[str, Any]:
    """Live VU meter values (0..1) for all mirrored tracks and output busses."""
    b = bridge()
    res = b.request("meters")
    out: Dict[str, Any] = {}
    for sid, v in res["slots"]:
        key = b.key_of(sid)
        if not key:
            continue
        pre, _, kind = key.partition(".")
        name = (b.objects.get(pre) or {}).get("title")
        if not name:
            continue
        out.setdefault(name, {})[kind] = v
    return out


@tool
def bank(action: str = "reset", times: int = 1) -> Dict[str, Any]:
    """Move the mirrored mixer bank (for projects with many tracks): next | prev | reset | page (times = page
    number). Movement is verified with Cubase, so the reported indexes are always real."""
    if action not in ("reset", "next", "prev", "page"):
        raise ValueError("action must be next | prev | reset | page")
    V.integer("times", times, 0, 10000)
    b = bridge()
    cur = b.bank_offset // b.bank_size
    target = {"reset": 0, "next": cur + times, "prev": max(0, cur - times), "page": times}.get(action)
    if target is None:
        raise ValueError("action must be next | prev | reset | page")
    moved = b.move_bank(target)
    return {"bank_page": moved, "bank_offset": b.bank_offset, "requested_page": target,
            "at_last_page": moved < target, "tracks": b.bank_channels()}


@tool
def channel_meters(track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Meters of one track (selected track if omitted): overall meter, peak, clip, the held maximum, and the meter
    and held maximum of each speaker channel (L, R, ... for stereo and surround tracks). Values 0..1."""
    b = bridge()
    name = _select(b, track)["name"] if track is not None else _selected_title(b)
    vals: Dict[str, float] = {}
    for sid, v in b.request("meters")["slots"]:
        key = b.key_of(sid)
        if key and key.startswith("sel."):
            vals[key[4:]] = v
    out: Dict[str, Any] = {"track": name}
    for k in ("meter", "meterpeak", "meterclip", "metermax"):
        if k in vals:
            out[{"meterpeak": "peak", "meterclip": "clip", "metermax": "max"}.get(k, k)] = vals[k]
    chans = []
    for i in range(8):
        if vals.get(f"meterch{i}") is None and vals.get(f"metermaxch{i}") is None:
            continue  # the track has fewer speaker channels
        chans.append({"channel": i, "meter": vals.get(f"meterch{i}"), "max": vals.get(f"metermaxch{i}")})
    if chans:
        out["channels"] = chans
    return out
