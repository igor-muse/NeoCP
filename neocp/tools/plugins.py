"""Plug-ins: slots, search, loading, removing and parameters."""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional

from ..bridge import CubaseBridge, CubaseError
from ..models import PluginSlot
from ..app import TrackRef, bridge, tool
from ..clients.directaccess import da
from ..clients.mixer import _flag, _val
from .common import _select


@tool
def set_plugin_parameter(plugin: str, parameter: str, value: Optional[float] = None, display: Optional[str] = None,
                         track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Convenience: find a plug-in on the (selected) track by name and set one parameter by (partial) title."""
    b = bridge()
    if track is not None:
        _select(b, track)
    found = da(b).find(root="selected", query=plugin, depth=6, limit=10, timeout=15)["found"]
    found = [f for f in found if f.get("params")]
    if not found:
        raise CubaseError(f"plug-in '{plugin}' not found on the selected track")
    obj = found[0]
    params = da(b).params(root="selected", object_id=obj["id"], filter=parameter, limit=5)["params"]
    if not params:
        raise CubaseError(f"parameter '{parameter}' not found in '{obj.get('title')}'")
    p = params[0]
    res = da(b).set(root="selected", object_id=obj["id"], tag=p["tag"], value=value, display=display)
    return {"plugin": obj.get("title"), "object_id": obj["id"], "parameter": p.get("title"), "result": res}


@tool
def list_available_plugins(slot_object_id: int, filter: Optional[str] = None, collection: Optional[int] = None,
                           limit: int = 100, offset: int = 0) -> Dict[str, Any]:
    """List plug-ins that can be loaded into a plug-in slot object (DirectAccess plug-in manager, Cubase 15+).
    Find slot ids with explore_host_objects/find_host_objects (insert slots, instrument slot)."""
    return da(bridge()).plugins(root="selected", object_id=slot_object_id, filter=filter,
                            collection=collection, limit=limit, offset=offset, timeout=15)


@tool
def load_plugin(slot_object_id: int, plugin_uid: Optional[str] = None, plugin_name: Optional[str] = None) -> Dict[str, Any]:
    """Load a plug-in into a slot (Cubase 15+). Give plugin_uid from list_available_plugins, or plugin_name
    to pick the first match."""
    b = bridge()
    if not plugin_uid:
        if not plugin_name:
            raise ValueError("give plugin_uid or plugin_name")
        items = da(b).plugins(root="selected", object_id=slot_object_id, filter=plugin_name, limit=5,
                          timeout=15).get("items", [])
        if not items:
            raise CubaseError(f"no plug-in matching '{plugin_name}'")
        plugin_uid = items[0].get("pluginuid") or items[0].get("uid")
        if not plugin_uid:
            raise CubaseError(f"could not read UID from entry {items[0]}")
    res = da(b).load_plugin(root="selected", object_id=slot_object_id, uid=plugin_uid)
    return {"loaded": plugin_uid, **res}


@tool
def remove_plugin(slot_object_id: int) -> Dict[str, Any]:
    """Empty a plug-in slot (Cubase 15+)."""
    return da(bridge()).reset_plugin(root="selected", object_id=slot_object_id)


def _rank_plugins(items: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    q = query.lower().strip()
    words = [w for w in re.split(r"\W+", q) if w]

    def score(it: Dict[str, Any]) -> float:
        name = str(it.get("name", "")).lower()
        sc = 0.0
        if name == q:
            sc += 100
        if name.startswith(q):
            sc += 50
        sc += 15 * sum(1 for w in words if w in name)
        sc += 5 * sum(1 for w in words if w in str(it.get("vendor", "")).lower())
        return sc - len(name) * 0.05
    return sorted(items, key=score, reverse=True)


def _plugin_slots_raw(b: CubaseBridge, track: Optional[TrackRef]) -> Dict[str, Any]:
    if track is not None:
        _select(b, track)
    res = da(b).plugin_slots(root="selected", depth=5, timeout=15)
    for sl in res["slots"]:
        kinds = [k.lower() for k in sl.get("entry_kinds", [])]
        sl["kind"] = "instrument" if "instrument" in kinds and "fx" not in kinds else "effect"
    return res


def _plugin_slots(b: CubaseBridge, track: Optional[TrackRef]) -> List[PluginSlot]:
    """Instrument and insert slots (modulator slots are left out: they cannot host instruments or effects)."""
    return [s for s in _plugin_slots_raw(b, track)["slots"] if (s.get("section") or "") != "Modulators"]


@tool
def list_plugin_slots(track: Optional[TrackRef] = None, include_modulators: bool = False) -> Dict[str, Any]:
    """Plug-in slots of a track (Cubase 15+): instrument slot and insert slots with their object ids, the
    section they belong to (Inserts, Strip...) and the plug-in currently loaded. The track name comes from
    Cubase itself (DirectAccess), so it is right even right after a selection change. Modulator slots are
    listed only with include_modulators=True."""
    b = bridge()
    res = _plugin_slots_raw(b, track)
    slots = [s for s in res["slots"] if include_modulators or (s.get("section") or "") != "Modulators"]
    return {"track": res.get("channel") or b.channel_title("sel"),
            "slots": [{"object_id": s["id"], "kind": s["kind"], "section": s.get("section"),
                       "title": s.get("title") or None, "type": s.get("type"), "plugin": s.get("plugin") or None}
                      for s in slots]}


@tool
def search_plugins(query: str = "", kind: Optional[str] = None, track: Optional[TrackRef] = None,
                   limit: int = 30) -> Dict[str, Any]:
    """Search installed plug-ins by name / vendor / category (Cubase 15+). kind: instrument | effect.
    Examples: 'piano', 'halion', 'reverb', 'compressor', 'Arturia'."""
    b = bridge()
    slots = _plugin_slots(b, track)
    if not slots:
        raise CubaseError("no plug-in slot found on the selected track (select an audio/instrument track)")
    want = (kind or "").lower()
    slot = next((s for s in slots if want and s["kind"] == want), slots[0])
    sub = "instrument" if want == "instrument" else ("fx" if want == "effect" else None)
    items = da(b).search_plugins(root="selected", object_id=slot["id"], query=query, kind=sub,
                      limit=200, timeout=15)["items"]
    if not items and query:  # query may be a category word ('piano', 'reverb')
        items = da(b).search_plugins(root="selected", object_id=slot["id"], query="", kind=sub,
                          limit=1000, timeout=20)["items"]
        items = [i for i in items if query.lower() in json.dumps(i).lower()]
    return {"results": _rank_plugins(items, query)[:limit] if query else items[:limit]}


def _load_into(b: CubaseBridge, slot: Dict[str, Any], name: str, kind_filter: Optional[str]) -> Dict[str, Any]:
    items = da(b).search_plugins(root="selected", object_id=slot["id"], query=name, kind=kind_filter,
                      limit=100, timeout=15)["items"]
    if not items:
        words = [w for w in re.split(r"\W+", name.lower()) if w]
        allv = da(b).search_plugins(root="selected", object_id=slot["id"], query="", kind=kind_filter,
                         limit=2000, timeout=20)["items"]
        items = [i for i in allv if any(w in json.dumps(i).lower() for w in words)]
    if not items:
        raise CubaseError(f"no plug-in matching '{name}' (try search_plugins)")
    best = _rank_plugins(items, name)[0]
    res = da(b).load_plugin(root="selected", object_id=slot["id"], uid=best["uid"], dont_ask=True)
    return {"loaded": best["name"], "vendor": best.get("vendor"), "uid": best["uid"], "ok": res.get("ok"),
            "slot_object_id": slot["id"], "alternatives": [i["name"] for i in _rank_plugins(items, name)[1:6]]}


@tool
def load_instrument(name: str, track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Load a VST instrument by name into an instrument track (Cubase 15+), e.g. 'HALion Sonic', 'Retrologue',
    'Groove Agent', 'Padshop', or a category word like 'piano' / 'drum'. Replaces the current instrument."""
    b = bridge()
    slots = [s for s in _plugin_slots(b, track) if s["kind"] == "instrument"]
    if not slots:
        raise CubaseError("this track has no instrument slot: use an instrument track (create_instrument_track)")
    r = _load_into(b, slots[0], name, "instrument")
    b.wait_for(lambda: ((b.objects.get("sel.inst") or {}).get("plugin") or {}).get("name") == r["loaded"], 3.0)
    r["track"] = b.channel_title("sel")
    r["instrument_now"] = ((b.objects.get("sel.inst") or {}).get("plugin") or {}).get("name")
    return r


@tool
def load_effect(name: str, track: Optional[TrackRef] = None, slot: Optional[int] = None) -> Dict[str, Any]:
    """Insert an effect by name (Cubase 15+), e.g. 'Compressor', 'REVerence', 'FabFilter Pro-Q', 'delay'.
    slot = insert position (0-based); default = first empty insert slot."""
    b = bridge()
    fx = [s for s in _plugin_slots(b, track) if s["kind"] == "effect"]
    if not fx:
        raise CubaseError("no insert slots found on this track")
    if slot is not None:
        if not 0 <= slot < len(fx):
            raise ValueError(f"slot must be 0..{len(fx) - 1}")
        target = fx[slot]
    else:
        empty = [s for s in fx if not s.get("title") or str(s.get("title")).lower() in ("no effect", "empty", "none")]
        target = (empty or fx)[0]
    r = _load_into(b, target, name, "fx")
    r["track"] = b.channel_title("sel")
    r["slot"] = fx.index(target)
    return r


@tool
def create_instrument_track(instrument: str, wait_seconds: float = 60.0) -> Dict[str, Any]:
    """Add an instrument track and load an instrument by name into it (Cubase 15+). Cubase may show its
    'Add Track' dialog: confirm it (any or no instrument) and NeoCP loads the requested one automatically."""
    b = bridge()
    before = {c["name"] for c in b.bank_channels()}
    count = len(before)
    b.command("AddTrack", "Instrument")
    ok = b.wait_for(lambda: len(b.bank_channels()) > count, wait_seconds)
    if not ok:
        raise CubaseError("no new track appeared (was the Add Track dialog cancelled?)")
    time.sleep(0.6)
    new = [c for c in b.bank_channels() if c["name"] not in before]
    if new:
        b.select_track(new[-1]["index"])
    r = load_instrument.__wrapped__(instrument)
    r["new_track"] = new[-1]["name"] if new else b.channel_title("sel")
    return r


_VIEWS = {"focus": "sel.insfocus", "used": "sel.insused", "empty": "sel.insempty"}


@tool
def insert_viewer(view: str = "focus", move: Optional[str] = None, on: Optional[bool] = None,
                  bypass: Optional[bool] = None, edit: Optional[bool] = None,
                  params_page: Optional[str] = None) -> Dict[str, Any]:
    """Filtered insert slot of the selected track. view 'focus': the plug-in whose window has keyboard focus, with
    its parameter bank (params_page next | prev | reset pages through it); 'used': walks only the loaded slots
    (move next | prev | reset); 'empty': the first free slot. on / bypass / edit (open the window) act on the slot."""
    if view not in _VIEWS:
        raise ValueError("view must be focus | used | empty")
    b = bridge()
    p = _VIEWS[view]
    if not b.has(f"{p}.on"):
        raise CubaseError(f"insert viewer '{view}' is not available (update the bridge script)")
    if move is not None:
        if view != "used" or move not in ("next", "prev", "reset"):
            raise ValueError("move works with view='used' and is next | prev | reset")
        before = (b.objects.get(p) or {}).get("title")
        b.action(f"ins_used_{move}")
        # the slot title arrives a moment after the action: wait for it (no change is normal at the ends)
        b.wait_for(lambda: (b.objects.get(p) or {}).get("title") != before, 1.0)
        # Cubase can pass through other slots on the way (seen with reset): wait until the slot stops changing
        last, deadline = None, time.time() + 1.5
        while time.time() < deadline:
            cur = (b.objects.get(p) or {}).get("title")
            if cur == last:
                break
            last = cur
            time.sleep(0.25)
    if params_page is not None:
        if view != "focus" or params_page not in ("next", "prev", "reset"):
            raise ValueError("params_page works with view='focus' and is next | prev | reset")
        b.action(f"focus_params_{params_page}")
        time.sleep(0.2)
    for key, v in (("on", on), ("bypass", bypass), ("edit", edit)):
        if v is not None:
            b.set_and_wait(f"{p}.{key}", 1.0 if v else 0.0)
    obj = b.objects.get(p) or {}
    out: Dict[str, Any] = {"view": view, "track": b.channel_title("sel"), "slot": obj.get("title") or None,
                           "plugin": (obj.get("plugin") or {}).get("name") or None,
                           "vendor": (obj.get("plugin") or {}).get("vendor") or None}
    for key in ("on", "bypass", "edit"):
        out[key] = _flag(b, f"{p}.{key}")
    if view == "focus":
        out["parameters"] = [{"index": i, **_val(b, f"{p}.p{i}")} for i in range(16) if b.has(f"{p}.p{i}")]
    return out
