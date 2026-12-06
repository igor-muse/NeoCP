"""Control Room and raw control slots."""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..bridge import CubaseError
from ..app import bridge, tool
from ..clients.mixer import _val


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
    return {k: _val(b, f"cr.{k}") for k in ("level", "mute", "dim", "click", "clicklevel", "reflevel", "talkback")}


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
