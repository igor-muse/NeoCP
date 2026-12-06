"""Track routing (read only) and DirectAccess value probing."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..bridge import CubaseBridge
from ..app import TrackRef, bridge, tool
from ..clients.directaccess import da
from .common import _select


def _routing_targets(b: CubaseBridge) -> Dict[str, Any]:
    """Object ids / tags of the selected channel's Input, Output and send/cue Out parameters."""
    tree = da(b).tree(root="selected", depth=2, max_nodes=200, timeout=10)
    out: Dict[str, Any] = {"channel": tree.get("id"), "title": tree.get("title"), "sends": [], "cues": []}
    params = da(b).params(root="selected", object_id=tree["id"], limit=200)["params"]
    for prm in params:
        t = (prm.get("title") or "").lower()
        if t in ("input", "output"):
            out[t] = {"object_id": tree["id"], "tag": prm["tag"], "display": prm.get("display")}
    for kid in tree.get("kids", []):
        kind = {"Sends": "sends", "Foldbacks": "cues"}.get(kid.get("type") or "")
        if not kind:
            continue
        for slot in kid.get("kids", []):
            sp = da(b).params(root="selected", object_id=slot["id"], filter="out", limit=4)["params"]
            sp = [x for x in sp if (x.get("title") or "").lower() == "out"]
            if sp:
                out[kind].append({"slot": len(out[kind]) + 1, "object_id": slot["id"], "tag": sp[0]["tag"],
                                  "destination": sp[0].get("display")})
    return out


@tool
def get_track_routing(track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Input bus, output bus and send / cue-send destinations of a track (DirectAccess, read-only:
    Cubase does not accept routing changes through DirectAccess)."""
    b = bridge()
    if track is not None:
        _select(b, track)
    r = _routing_targets(b)
    return {"track": r["title"], "input": (r.get("input") or {}).get("display"),
            "output": (r.get("output") or {}).get("display"),
            "sends": [{"slot": s["slot"], "destination": s["destination"]} for s in r["sends"]],
            "cue_sends": [{"slot": s["slot"], "destination": s["destination"]} for s in r["cues"]]}


@tool
def probe_parameter_values(object_id: int, tag: int, values: List[Any], root: str = "selected",
                           restore: bool = True) -> Dict[str, Any]:
    """Diagnostics: write each value to a host-object parameter (numbers as raw process values, unclamped;
    strings as display text), read back value and display, then try to restore the original. For finding
    how undocumented parameters (e.g. routing) behave. Use on a test track."""
    return da(bridge()).scan(root=root, object_id=object_id, tag=tag, values=list(values)[:512],
                            restore=restore, timeout=30)
