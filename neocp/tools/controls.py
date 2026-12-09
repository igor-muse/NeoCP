"""Control Room and raw control slots."""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..bridge import CubaseError
from ..clients.directaccess import _selected_title
from .. import validate as V
from ..app import TrackRef, bridge, tool
from ..clients.mixer import _flag, _set_level, _val
from .common import _select


def _on(v: Optional[bool]) -> Optional[float]:
    return None if v is None else (1.0 if v else 0.0)


def _apply(b: Any, pairs: Any) -> None:
    for key, v in pairs:
        if v is not None and b.has(key):
            b.set_and_wait(key, float(v))


def _read(b: Any, prefix: str, keys: Any) -> Dict[str, Any]:
    return {k: _val(b, f"{prefix}.{k}") for k in keys if b.has(f"{prefix}.{k}")}


_CR_MAIN_KEYS = ("level", "mute", "dim", "alertdim", "click", "clicklevel", "clickpan", "reflevel", "reflevelvalue",
                 "talkback", "talkbackdim", "listen", "listenlevel", "listendim", "bypassinserts", "srcmix", "srcext")


@tool
def control_room(level: Optional[float] = None, mute: Optional[bool] = None, dim: Optional[bool] = None,
                 click: Optional[bool] = None, click_level: Optional[float] = None,
                 reference_level: Optional[bool] = None, talkback: Optional[bool] = None,
                 listen: Optional[bool] = None, listen_level: Optional[float] = None,
                 click_pan: Optional[float] = None, alert_dim: Optional[bool] = None,
                 bypass_inserts: Optional[bool] = None, reference_level_value: Optional[float] = None,
                 talkback_dim_level: Optional[float] = None, listen_dim_level: Optional[float] = None,
                 next_downmix: bool = False) -> Dict[str, Any]:
    """Control Room main monitor and general settings (Cubase Pro / Nuendo with Control Room enabled). All levels
    and click pan are normalized 0..1. Main channel: level, mute, dim, click on/level/pan, reference level on,
    listen on/level, bypass inserts. General: talkback, alert dim, reference level value, talkback and listen dim
    levels; next_downmix=True steps to the next downmix preset. Call with no values to read everything."""
    for n_, v_ in (("level", level), ("click_level", click_level), ("listen_level", listen_level),
                   ("click_pan", click_pan), ("reference_level_value", reference_level_value),
                   ("talkback_dim_level", talkback_dim_level), ("listen_dim_level", listen_dim_level)):
        V.unit(n_, v_)
    b = bridge()
    if not b.has("cr.level"):
        raise CubaseError("Control Room is not available")
    _apply(b, (("cr.level", level), ("cr.clicklevel", click_level), ("cr.listenlevel", listen_level),
               ("cr.clickpan", click_pan), ("cr.reflevelvalue", reference_level_value),
               ("cr.talkbackdim", talkback_dim_level), ("cr.listendim", listen_dim_level),
               ("cr.mute", _on(mute)), ("cr.dim", _on(dim)), ("cr.click", _on(click)),
               ("cr.reflevel", _on(reference_level)), ("cr.talkback", _on(talkback)), ("cr.listen", _on(listen)),
               ("cr.alertdim", _on(alert_dim)), ("cr.bypassinserts", _on(bypass_inserts))))
    if next_downmix and b.has("cr.downmixnext"):
        b.set_and_wait("cr.downmixnext", 1.0)
        b.set_and_wait("cr.downmixnext", 0.0)
    out = _read(b, "cr", _CR_MAIN_KEYS)
    out["channels"] = _cr_channel_list(b)
    return out


_CR_KINDS = ("phones", "cue", "monitor", "extin", "talkback")
_CR_CHANNEL_KEYS = ("level", "mute", "bypassinserts", "click", "clicklevel", "clickpan", "talkback", "talkbacklevel",
                    "mixsource", "srcext", "listen", "listenlevel", "dim")


def _cr_channel_list(b: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for kind in _CR_KINDS:
        names = []
        for i in range(8):
            p = f"cr.{kind}{i}"
            if not b.has(f"{p}.level"):
                break
            names.append({"index": i, "name": (b.objects.get(p) or {}).get("title"),
                          "active": b.get(f"{p}.level")["value"] is not None})
        if names:
            out[kind] = names
    return out


@tool
def control_room_channel(kind: str = "phones", index: int = 0, level_db: Optional[float] = None,
                         level: Optional[float] = None, mute: Optional[bool] = None, click: Optional[bool] = None,
                         click_level: Optional[float] = None, talkback: Optional[bool] = None,
                         talkback_level: Optional[float] = None, source: Optional[float] = None,
                         bypass_inserts: Optional[bool] = None, click_pan: Optional[float] = None,
                         listen: Optional[bool] = None, listen_level: Optional[float] = None,
                         dim: Optional[bool] = None) -> Dict[str, Any]:
    """A Control Room channel: kind 'phones' | 'cue' | 'monitor' (speaker sets) | 'extin' (external inputs) |
    'talkback', index from 0. Every kind has level (dB or normalized 0..1), mute and bypass_inserts. Phones and
    cue also have click on/level/pan, talkback on/level and source (normalized: main mix or the channel's cue mix);
    phones also listen on/level and dim. Call with no values to read the channel. Cubase Pro / Nuendo."""
    if kind not in _CR_KINDS:
        raise ValueError(f"kind must be one of {_CR_KINDS}")
    V.integer("index", index, 0, 64)
    V.unit("source", source)
    b = bridge()
    p = f"cr.{kind}{int(index)}"
    if not b.has(f"{p}.level"):
        avail = sorted({k.split(".")[1] for k in b.keys if k.startswith("cr.") and k.count(".") >= 2})
        raise CubaseError(f"Control Room {kind} channel {index} is not available (have: {avail or 'none'})")
    if level_db is not None or level is not None:
        _set_level(b, f"{p}.level", level_db, level)
    _apply(b, ((f"{p}.mute", _on(mute)), (f"{p}.click", _on(click)), (f"{p}.talkback", _on(talkback)),
               (f"{p}.bypassinserts", _on(bypass_inserts)), (f"{p}.listen", _on(listen)), (f"{p}.dim", _on(dim)),
               (f"{p}.clicklevel", click_level), (f"{p}.talkbacklevel", talkback_level), (f"{p}.mixsource", source),
               (f"{p}.clickpan", click_pan), (f"{p}.listenlevel", listen_level)))
    out: Dict[str, Any] = {"kind": kind, "index": int(index), "name": (b.objects.get(p) or {}).get("title"),
                           "level_display": b.display(f"{p}.level")}
    out.update(_read(b, p, _CR_CHANNEL_KEYS))
    cues = _read(b, p, [f"srccue{i}" for i in range(8)])
    if cues:
        out["cue_sources"] = cues
    if b.get(f"{p}.level")["value"] is None:
        out["note"] = (f"Cubase sends no values for {kind} channel {index}: it is not set up in Audio Connections > "
                       "Control Room (add the channel there)")
    return out


@tool
def control_room_source(source: Optional[str] = None, index: int = 0, channel: str = "main",
                        monitor: Optional[int] = None) -> Dict[str, Any]:
    """Choose what the Control Room plays. source: 'mix' (main mix), 'external' (external input <index>) or 'cue'
    (cue mix <index>); channel: 'main' or 'phones0', 'phones1'... monitor=N switches the main output to speaker
    set N. Call with no values to read the current choice. Cubase Pro / Nuendo with Control Room on."""
    if not (channel == "main" or (channel.startswith("phones") and channel[6:].isdigit())):
        raise ValueError("channel must be 'main' or 'phonesN'")
    if source is not None and source not in ("mix", "external", "cue"):
        raise ValueError("source must be 'mix' | 'external' | 'cue'")
    V.integer("index", index, 0, 64)
    if monitor is not None:
        V.integer("monitor", monitor, 0, 64)
    b = bridge()
    if not b.has("cr.level"):
        raise CubaseError("Control Room is not available")
    if channel == "main":
        pre = "cr"
    elif channel.startswith("phones") and channel[6:].isdigit():
        pre = f"cr.{channel}"
        if not b.has(f"{pre}.level"):
            raise CubaseError(f"Control Room channel {channel} is not available")
    else:
        raise ValueError("channel must be 'main' or 'phonesN'")
    src_key = {"main": {"mix": "srcmix", "external": "srcext"}}.get(channel, {"mix": "mixsource", "external": "srcext"})
    if source is not None:
        if source == "mix":
            key = f"{pre}.{src_key['mix']}"
        elif source == "external":
            if b.has(f"cr.selext{int(index)}"):
                b.set_and_wait(f"cr.selext{int(index)}", 1.0)
            key = f"{pre}.{src_key['external']}"
        elif source == "cue":
            key = f"{pre}.srccue{int(index)}"
        else:
            raise ValueError("source must be 'mix' | 'external' | 'cue'")
        if not b.has(key):
            raise CubaseError(f"{source} source {index} is not available for {channel}")
        b.set_and_wait(key, 1.0)
    if monitor is not None:
        key = f"cr.selmon{int(monitor)}"
        if not b.has(key):
            raise CubaseError(f"monitor {monitor} is not available")
        b.set_and_wait(key, 1.0)
    out: Dict[str, Any] = {"channel": channel}
    out.update(_read(b, pre, (src_key["mix"], src_key["external"])))
    out.update(_read(b, pre, [f"srccue{i}" for i in range(8)]))
    out["external_inputs"] = _read(b, "cr", [f"selext{i}" for i in range(8)])
    out["monitors"] = _read(b, "cr", [f"selmon{i}" for i in range(8)])
    if b.get("cr.level")["value"] is None:
        out["note"] = "Cubase sends no Control Room values: enable Control Room in Audio Connections"
    return out


@tool
def set_cue_send(cue: int, track: Optional[TrackRef] = None, level_db: Optional[float] = None,
                 on: Optional[bool] = None, pan: Optional[float] = None, pre_fader: Optional[bool] = None,
                 normalized: Optional[float] = None) -> Dict[str, Any]:
    """Control Room cue send (cue 0-3) of a track (selected track if omitted): level in dB (or normalized 0..1),
    on/off, pan (normalized 0..1, 0.5 = centre), pre/post fader. Call with no values to read it. Needs Control
    Room with cue channels (Cubase Pro / Nuendo)."""
    V.integer("cue", cue, 0, 3)
    V.unit("pan", pan)
    V.level(level_db, normalized, required=False, db_name="level_db")
    b = bridge()
    name = _select(b, track)["name"] if track is not None else _selected_title(b)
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
    V.finite("value", value, 0.0, 1.0)
    b = bridge()
    st = b.set_and_wait(key, value)
    return {"key": key, **st}
