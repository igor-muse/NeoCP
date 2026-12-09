"""DirectAccess client: Cubase's live object tree (mixer channels, selection, plug-in parameters)."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from ..bridge import CubaseBridge, CubaseError
from ..models import Channel, Parameter


def _norm_title(t: Any) -> str:
    return " ".join(str(t or "").split()).lower()


class ChannelListIncomplete(CubaseError):
    """DirectAccess answered, but with only part of the channel list: never treated as 'unavailable'."""


def da_supported(b: CubaseBridge) -> bool:
    """Whether the loaded script and Cubase offer DirectAccess at all (a capability, decided at the handshake).
    Only when it is not offered may a caller fall back to the MIDI Remote mirrors; a failed request with
    DirectAccess offered is a communication problem, not a missing capability."""
    return bool((b.info.get("features") or {}).get("direct_access"))


def _da_channels(b: CubaseBridge) -> List[Channel]:
    """Every mixer channel as Cubase reports it right now (DirectAccess): id, title, type, selected (None when
    unknown). One request with scripts that have da_channels; older scripts fall back to the tree."""
    try:
        # every child of the mixer root is a channel; instrument channels report their own type name (seen
        # live on Cubase 16.0.5: an instrument track "Synth" has type "Synth"), so the type is not filtered
        r = b.request("da_channels", timeout=10)
        chans = r["channels"]
        if isinstance(r.get("total"), int) and r["total"] > len(chans):
            raise ChannelListIncomplete(f"Cubase lists {r['total']} mixer channels but only {len(chans)} were "
                                        "read; NeoCP cannot check the whole project")
    except ChannelListIncomplete:
        raise
    except CubaseError as e:
        # only a script that does not know the op (older build) may use the tree; timeouts and other failures
        # are communication problems and propagate
        if "unknown op da_channels" not in str(e):
            raise
        tree = da(b).tree(root="mixconsole", depth=1, max_nodes=600, timeout=10)
        n = tree.get("children")
        if not isinstance(n, int) or isinstance(n, bool):  # the script could not read the child count
            raise ChannelListIncomplete("Cubase did not report how many mixer channels it has; "
                                        "NeoCP cannot check the whole project")
        if tree.get("truncated") or len(tree.get("kids") or []) < n:
            raise ChannelListIncomplete("Cubase lists more mixer channels than NeoCP could read; "
                                        "NeoCP cannot check the whole project")
        # same classification as da_channels: every child of the mixer root is a channel, whatever its type
        chans = [{"id": k["id"], "title": k.get("title"), "type": k.get("type")} for k in tree.get("kids", [])]
    out, seen = [], set()
    for c in chans:
        if c["id"] in seen:
            continue
        seen.add(c["id"])
        out.append({"id": c["id"], "title": c.get("title"), "type": str(c.get("type", "")),
                    "selected": c.get("selected"), "armed": c.get("armed"), "solo": c.get("solo")})
    return out


def _mixer_tracks(b: CubaseBridge) -> List[Channel]:
    """Track channels as Cubase reports them right now (DirectAccess), without input/output busses."""
    return [c for c in _da_channels(b) if c["type"] not in {"InputChannel", "OutputChannel"}]


class SelectionUnknown(CubaseError):
    """A track channel whose Selected state Cubase did not report: a selection check cannot be complete."""


def _selected_channels(b: CubaseBridge) -> List[str]:
    """Titles of the selected mixer channels, read from Cubase through DirectAccess (the bank mirror can lag
    right after tracks are added or removed, so it is not trusted for destructive operations). Every track
    channel must report its Selected state positively (on or off): a channel whose state cannot be read raises
    SelectionUnknown, because it may be selected and a command on "all selected tracks" would act on it too.
    Input/output busses are not project tracks and are skipped when they have no Selected parameter."""
    out = []
    for c in _da_channels(b):
        sel = c.get("selected")
        if sel is None:
            try:
                prm = da(b).params(root="mixconsole", object_id=c["id"], filter="selected", limit=4)["params"]
            except CubaseError:
                prm = []
            vals = [x.get("value") for x in prm if (x.get("title") or "").lower() == "selected"]
            if len(vals) == 1 and isinstance(vals[0], (int, float)):
                sel = vals[0] > 0.5
            elif c.get("type") in ("InputChannel", "OutputChannel"):
                continue
            else:
                raise SelectionUnknown(f"Cubase does not report whether track '{c.get('title')}' is selected, so "
                                       "NeoCP cannot tell which tracks a command on selected tracks would affect; "
                                       "nothing was changed")
        if sel:
            out.append(c.get("title"))
    return out


def _plugin_param_object(b: CubaseBridge, slot_id: int) -> Optional[Dict[str, Any]]:
    tree = da(b).tree(root="selected", object_id=slot_id, depth=3, max_nodes=60, timeout=10)
    queue = list(tree.get("kids", []))
    while queue:
        n = queue.pop(0)
        if (n.get("params") or 0) > 0:
            return n
        queue.extend(n.get("kids", []))
    return None


def _read_all_params(b: CubaseBridge, obj_id: int, count: int) -> List[Parameter]:
    out: List[Parameter] = []
    off = 0
    while off < count:
        page = da(b).params(root="selected", object_id=obj_id, offset=off, limit=64, timeout=15)["params"]
        if not page:
            break
        out.extend({k: p.get(k) for k in ("tag", "title", "value", "display", "units")} for p in page)
        off += len(page)
    return out


class DirectAccess:
    """Thin client for the script's DirectAccess operations (da_* requests).

    Every method takes the request parameters of its operation (root, object_id, tag, depth, limit, offset,
    timeout, ...) and returns the script's answer unchanged. root is "selected" (the selected channel),
    "mixconsole", "transport" or "bank<N>".
    """

    def __init__(self, b: CubaseBridge) -> None:
        self.b = b

    def _req(self, op: str, **kw: Any) -> Any:
        return self.b.request("da_" + op, **kw)

    # raw operations of the MIDI Remote script
    def tree(self, **kw: Any) -> Dict[str, Any]:
        return self._req("tree", **kw)

    def find(self, **kw: Any) -> Dict[str, Any]:
        return self._req("find", **kw)

    def params(self, **kw: Any) -> Dict[str, Any]:
        return self._req("params", **kw)

    def set(self, **kw: Any) -> Dict[str, Any]:
        return self._req("set", **kw)

    def scan(self, **kw: Any) -> Dict[str, Any]:
        return self._req("scan", **kw)

    def plugin_slots(self, **kw: Any) -> Dict[str, Any]:
        return self._req("plugin_slots", **kw)

    def plugins(self, **kw: Any) -> Dict[str, Any]:
        return self._req("plugins", **kw)

    def search_plugins(self, **kw: Any) -> Dict[str, Any]:
        return self._req("search_plugins", **kw)

    def load_plugin(self, **kw: Any) -> Dict[str, Any]:
        return self._req("load_plugin", **kw)

    def reset_plugin(self, **kw: Any) -> Dict[str, Any]:
        return self._req("reset_plugin", **kw)

    # higher level
    def channels(self) -> List[Channel]:
        return _da_channels(self.b)

    def mixer_tracks(self) -> List[Channel]:
        return _mixer_tracks(self.b)

    def selected_channels(self) -> List[str]:
        return _selected_channels(self.b)

    def all_params(self, object_id: int, count: int) -> List[Parameter]:
        return _read_all_params(self.b, object_id, count)

    def param_object(self, slot_id: int) -> Optional[Dict[str, Any]]:
        return _plugin_param_object(self.b, slot_id)


def da(b: CubaseBridge) -> DirectAccess:
    return DirectAccess(b)


def _resolve_plugin_param(b: CubaseBridge, plugin: str, parameter: str,
                          instance: Optional[int] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Find one plug-in (parameter object) on the selected track and one of its parameters by name. An exact
    (case-insensitive) title beats partial matches; when several plug-ins or parameters still match, raise with
    the candidates instead of taking the first one. instance (0-based) picks one of several identical plug-ins
    in the order listed in that error."""
    if not str(plugin or "").strip() or not str(parameter or "").strip():
        raise CubaseError("give a plug-in name and a parameter name (empty names match everything); nothing was changed")
    limit = 200
    res = da(b).find(root="selected", query=plugin, depth=6, limit=limit, max_nodes=5000, timeout=15)
    raw = res["found"]
    if len(raw) >= limit or (res.get("visited") or 0) >= 5000:
        raise CubaseError(f"'{plugin}' matches {limit} or more objects on the track, so NeoCP cannot tell whether it "
                          "is unique; use a longer name; nothing was changed")
    found = [f for f in raw if f.get("params")]
    if not found:
        raise CubaseError(f"plug-in '{plugin}' not found on the selected track")
    exact = [f for f in found if _norm_title(f.get("title")) == _norm_title(plugin)]
    cands = exact or found
    if instance is not None:
        if not 0 <= int(instance) < len(cands):
            raise CubaseError(f"instance must be 0..{len(cands) - 1} for '{plugin}'")
        obj = cands[int(instance)]
    elif len(cands) > 1:
        lst = ", ".join(f"{i}: '{f.get('title')}' (object {f['id']})" for i, f in enumerate(cands[:10]))
        raise CubaseError(f"'{plugin}' matches {len(cands)} plug-ins ({lst}). Use the exact name or pass "
                          "instance; nothing was changed")
    else:
        obj = cands[0]
    params: List[Dict[str, Any]] = []
    while True:  # every page: a match beyond the first page must count for uniqueness too
        page = da(b).params(root="selected", object_id=obj["id"], filter=parameter, offset=len(params),
                            limit=64)["params"]
        params += page
        if len(page) < 64:
            break
    exact_p = [p for p in params if _norm_title(p.get("title")) == _norm_title(parameter)]
    pc = exact_p or params
    if not pc:
        raise CubaseError(f"parameter '{parameter}' not found in '{obj.get('title')}'")
    if len(pc) > 1:
        lst = ", ".join(f"'{p.get('title')}'" for p in pc[:12])
        raise CubaseError(f"'{parameter}' matches {len(pc)} parameters of '{obj.get('title')}' ({lst}). "
                          "Use the exact parameter name; nothing was changed")
    return obj, pc[0]


def _selected_title(b: CubaseBridge) -> Optional[str]:
    """Name of the selected channel (the target of the sel.* controls), asked from Cubase through DirectAccess.
    The title mirrored from the selection callback can lag by one track (a snapshot of CR77 was saved as
    "Stereo Out"), so it is only the fallback."""
    if (b.info.get("features") or {}).get("direct_access"):
        try:
            t = da(b).tree(root="selected", depth=0, max_nodes=1, timeout=3).get("title")
            if t:
                return t
        except CubaseError:
            pass
    return b.channel_title("sel")
