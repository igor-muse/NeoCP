"""Transport, locators, cursor, tempo and metronome tools."""
from __future__ import annotations

import time
from typing import Any, Dict, Optional

from .. import validate as V
from ..app import bridge, tool
from ..clients.mixer import _flag, _set_toggle, _val
from ..clients.transport import _locate, _set_locators


_TRANSPORT_ACTIONS = ("play", "stop", "record", "record_stop", "rewind", "forward", "toggle_play", "go_to_start",
                      "go_to_end", "go_to_left_locator", "go_to_right_locator", "next_marker", "previous_marker")


@tool
def transport(action: str) -> Dict[str, Any]:
    """Transport control. action: play | stop | record | record_stop | rewind | forward | toggle_play |
    go_to_start | go_to_end | go_to_left_locator | go_to_right_locator | next_marker | previous_marker."""
    a = str(action).lower()
    if a not in _TRANSPORT_ACTIONS:
        raise ValueError(f"unknown transport action '{action}'")
    b = bridge()
    if a == "play":
        b.set("transport.play", 1.0)
    elif a == "stop":
        b.set("transport.stop", 1.0)
        time.sleep(0.05)
        b.set("transport.stop", 0.0)
    elif a == "record":
        b.set("transport.record", 1.0)
    elif a == "record_stop":
        b.set("transport.record", 0.0)
    elif a == "toggle_play":
        b.set("transport.play", 0.0 if _flag(b, "transport.play") else 1.0)
    elif a in ("rewind", "forward"):
        b.set(f"transport.{a}", 1.0)
        time.sleep(0.3)
        b.set(f"transport.{a}", 0.0)
    else:
        cmd = {"go_to_start": ("Transport", "Return to Zero"), "go_to_end": ("Transport", "Goto End"),
               "go_to_left_locator": ("Transport", "To Left Locator"),
               "go_to_right_locator": ("Transport", "To Right Locator"),
               "next_marker": ("Transport", "Locate Next Marker"),
               "previous_marker": ("Transport", "Locate Previous Marker")}.get(a)
        if not cmd:
            raise ValueError(f"unknown transport action '{action}'")
        b.command(*cmd)
    time.sleep(0.15)
    return get_transport_state.__wrapped__()


@tool
def get_transport_state() -> Dict[str, Any]:
    """Tempo, play/record state, cursor/locator positions, cycle and metronome state."""
    b = bridge()
    tr = b.transport
    return {"tempo_bpm": tr.get("tempo"), "playing": _flag(b, "transport.play"),
            "recording": _flag(b, "transport.record"), "cycle": _flag(b, "transport.cycle"),
            "metronome": _flag(b, "transport.metronome"), "click_level": _val(b, "transport.clicklevel"),
            "cursor": tr.get("cursor"), "cursor_format": tr.get("cursor_format"),
            "cursor_secondary": tr.get("cursor2"), "left_locator": tr.get("left"), "right_locator": tr.get("right")}


@tool
def set_tempo(bpm: float) -> Dict[str, Any]:
    """Set the project tempo (BPM, 20-300). Affects the fixed tempo (or the tempo track at the cursor)."""
    if not 20 <= bpm <= 300:
        raise ValueError("bpm must be between 20 and 300")
    b = bridge()
    b.request("tempo", bpm=float(bpm))
    b.wait_for(lambda: b.transport.get("tempo") is not None and abs(b.transport["tempo"] - bpm) < 0.01, 1.0)
    return {"tempo_bpm": b.transport.get("tempo")}


@tool
def set_position(bar: Optional[float] = None, beat: float = 1, position: Optional[str] = None,
                 locator: str = "cursor") -> Dict[str, Any]:
    """Move the project cursor (or the left/right locator). Use bar (1-based, may be fractional) and beat,
    or a raw position string in Cubase's primary time format (e.g. "17.1.1.0" or "0:01:30.000").
    locator: cursor | left | right."""
    if locator not in ("cursor", "left", "right"):
        raise ValueError("locator must be cursor | left | right")
    if not position:
        if bar is None:
            raise ValueError("give bar or position")
        V.finite("bar", bar, 1.0)
        V.finite("beat", beat, 1.0, 33.0)
    b = bridge()
    pos = _locate(b, locator, bar, beat, position)
    time.sleep(0.1)
    return {"set": pos, **get_transport_state.__wrapped__()}


@tool
def set_loop_range(start_bar: float, end_bar: float, enable_cycle: bool = True) -> Dict[str, Any]:
    """Set left/right locators to a bar range (end exclusive) and optionally enable cycle. The locators are
    moved in an order Cubase accepts (the left one may not pass the right one) and checked afterwards."""
    if end_bar <= start_bar:
        raise ValueError("end_bar must be after start_bar")
    if start_bar < 1:
        raise ValueError("start_bar must be bar 1 or later")
    b = bridge()
    chk = _set_locators(b, start_bar, end_bar, strict=False)
    if enable_cycle and chk["verified"]:
        b.set_flag("transport.cycle", True)
    out = get_transport_state.__wrapped__()
    out["locators_verified"] = chk["verified"]
    if enable_cycle and not chk["verified"]:
        out["note"] = "cycle was not switched on: the locators could not be verified"
    return out


@tool
def set_cycle(on: bool) -> Dict[str, Any]:
    """Enable/disable cycle (loop) playback."""
    return _set_toggle(bridge(), "transport.cycle", on)


@tool
def set_metronome(on: bool, click_level: Optional[float] = None) -> Dict[str, Any]:
    """Enable/disable the metronome click; optional click_level 0..1."""
    V.unit("click_level", click_level)
    b = bridge()
    r = _set_toggle(b, "transport.metronome", on)
    if click_level is not None:
        r["click_level"] = b.set_and_wait("transport.clicklevel", click_level)
    return r
