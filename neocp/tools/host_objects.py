"""DirectAccess host-object tree: exploring and setting raw parameters."""
from __future__ import annotations

from typing import Any, Dict, Optional

from .. import validate as V
from ..app import TrackRef, bridge, tool
from ..clients.directaccess import da
from .common import _select


@tool
def explore_host_objects(root: str = "selected", object_id: Optional[int] = None, depth: int = 2,
                         max_nodes: int = 200, track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Browse Cubase's internal object tree (DirectAccess, Cubase 13.0.50+). root: selected (selected track's
    channel: inserts, sends, instrument...), mixconsole, transport, bank0. Each node lists id, title, type,
    number of parameters and children. Use with get_object_parameters / set_object_parameter."""
    b = bridge()
    if track is not None:
        _select(b, track)
    return da(b).tree(root=root, object_id=object_id, depth=depth, max_nodes=max_nodes, timeout=10)


@tool
def find_host_objects(query: str = "", root: str = "selected", track: Optional[TrackRef] = None,
                      depth: int = 6, limit: int = 40) -> Dict[str, Any]:
    """Search the DirectAccess object tree by title/type (e.g. a plug-in name like 'Compressor', 'Insert', 'EQ')."""
    b = bridge()
    if track is not None:
        _select(b, track)
    return da(b).find(root=root, query=query, depth=depth, limit=limit, timeout=15)


@tool
def get_object_parameters(object_id: int, root: str = "selected", filter: Optional[str] = None,
                          offset: int = 0, limit: int = 64, full: bool = False) -> Dict[str, Any]:
    """List the parameters of a host object (e.g. a plug-in found with find_host_objects): tag, title,
    normalized value, display value + units. filter matches parameter titles (e.g. 'threshold')."""
    return da(bridge()).params(root=root, object_id=object_id, filter=filter, offset=offset,
                            limit=limit, full=full, timeout=15)


@tool
def set_object_parameter(object_id: int, tag: int, value: Optional[float] = None, display: Optional[str] = None,
                         plain: bool = False, root: str = "selected") -> Dict[str, Any]:
    """Set a host-object/plug-in parameter: value = normalized 0..1 (or plain units when plain=True, API 1.3),
    or display = text as Cubase would display it (e.g. '-12 dB', '2.5 ms')."""
    if value is None and display is None:
        raise ValueError("give value or display")
    if value is not None and not plain:
        V.finite("value", value, 0.0, 1.0)
    return da(bridge()).set(root=root, object_id=object_id, tag=tag, value=value, display=display, plain=plain)


@tool
def parameter_edit_lock(object_id: int, tag: int, lock: Optional[bool] = None,
                        root: str = "selected") -> Dict[str, Any]:
    """Read or set the edit lock of a host-object/plug-in parameter (DirectAccess, API 1.2+). A locked parameter
    keeps its value while you change presets or load other settings. lock=None only reads."""
    params: Dict[str, Any] = {"root": root, "object_id": object_id, "tag": tag}
    if lock is not None:
        params["lock"] = bool(lock)
    return bridge().request("da_lock", **params)


@tool
def host_object_changes() -> Dict[str, Any]:
    """What changed in Cubase's object tree since the last call (DirectAccess events): per object, the changed
    parameter tags, whether the object itself changed (e.g. renamed, plug-in swapped) and whether it was removed.
    The first call starts the record; call again after an action to see its effect."""
    raw = bridge().request("da_changes")["changes"]
    out = []
    for key, info in sorted(raw.items()):
        root, _, oid = key.partition(":")
        tags = sorted(int(t) for t in info if t.lstrip("-").isdigit())
        out.append({"root": root, "object_id": int(oid) if oid.lstrip("-").isdigit() else oid, "tags": tags,
                    "object_changed": bool(info.get("obj")), "removed": bool(info.get("removed"))})
    return {"changes": out, "count": len(out)}
