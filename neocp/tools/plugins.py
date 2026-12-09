"""Plug-ins: slots, search, loading, removing and parameters."""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional

from ..bridge import CubaseBridge, CubaseError
from ..models import PluginSlot, SlotInfo
from .. import validate as V
from ..app import TrackRef, bridge, tool
from ..clients.directaccess import _resolve_plugin_param, _selected_title, da
from ..clients.mixer import _flag, _val
from .common import _select, _select_index


@tool
def set_plugin_parameter(plugin: str, parameter: str, value: Optional[float] = None, display: Optional[str] = None,
                         track: Optional[TrackRef] = None, instance: Optional[int] = None) -> Dict[str, Any]:
    """Convenience: find a plug-in on the (selected) track by name and set one parameter by title.
    Give exactly one of value (normalized 0..1) or display (text as Cubase shows it). An exact plug-in or
    parameter name wins over partial matches; when the name still matches several plug-ins or parameters the
    call refuses and lists them (instance = 0-based pick among identical plug-ins). Returns the value Cubase
    reports after the write."""
    if (value is None) == (display is None):
        raise ValueError("give exactly one of value (0..1) or display")
    if value is not None:
        value = float(value)
        if value != value or not 0.0 <= value <= 1.0:
            raise ValueError("value must be a normalized number in 0..1")
    b = bridge()
    if track is not None:
        _select(b, track)
    obj, p = _resolve_plugin_param(b, plugin, parameter, instance)
    res = da(b).set(root="selected", object_id=obj["id"], tag=p["tag"], value=value, display=display)
    out = {"plugin": obj.get("title"), "object_id": obj["id"], "parameter": p.get("title"), "result": res}
    if value is not None and isinstance(res, dict) and res.get("value") is not None:
        out["confirmed"] = abs(float(res["value"]) - value) <= 0.01
    elif display is not None and isinstance(res, dict) and res.get("display") is not None:
        out["confirmed"] = _display_matches(display, str(res["display"]))
    else:  # no read-back: never reported as confirmed
        out["confirmed"] = False
    return out


_TOKEN = re.compile(r"[-+]?\d+(?:\.\d+)?|[-+]?[a-zµ%°∞]+|[:/.]|\?")
# suffixes a request may leave out ("-30" for "-30.0 dB"): measurement units only, never modes or modifiers
_UNITS = {"db", "dbfs", "dbtp", "lufs", "lu", "hz", "s", "ms", "smp", "%", "°", "st", "ct", "cent", "cents", "x"}
_SCALE = {"k": 1e3, "m": 1e-3, "µ": 1e-6, "u": 1e-6}
_BASE_UNITS = ("hz", "s", "db", "%", "smp", "ms")


_NUM_COMMAS = re.compile(r"\d+(?:,\d+)+(?:\.\d+)?")


def _unambiguous_commas(m: "re.Match[str]") -> str:
    """Resolve commas inside one number. A comma is a thousands separator only when that is the sole reading
    (several 3-digit groups, or a decimal point after them: 1,250,000 / 1,250.5); a single comma before other than
    3 digits, or after a leading 0 (0,125), is a decimal comma. "1,250" could be either and becomes "?" so the
    display is never confirmed from it."""
    s = m.group(0)
    head, _, frac = s.partition(".")
    groups = head.split(",")
    thousands = groups[0] != "0" and len(groups[0]) <= 3 and all(len(g) == 3 for g in groups[1:])
    if len(groups) > 2 or frac:
        return head.replace(",", "") + ("." + frac if frac else "") if thousands else "?"
    if not thousands:
        return head.replace(",", ".")
    return "?"


def _tokens(text: str) -> List[Any]:
    """Display text as numbers (unit prefixes applied: 1.2 kHz -> 1200 hz) and lower-case words/separators."""
    t = _NUM_COMMAS.sub(_unambiguous_commas, text.strip().lower()).replace("−", "-")
    out: List[Any] = []
    for tok in _TOKEN.findall(t):
        if tok == "?":
            out.append(["amb"])
            continue
        if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", tok):
            out.append(["num", float(tok), len(tok.partition(".")[2])])
            continue
        if out and out[-1][0] == "num" and len(tok) > 1 and tok[0] in _SCALE and tok[1:] in _BASE_UNITS and tok != "ms":
            out[-1][1] *= _SCALE[tok[0]]
            out[-1][2] += {"k": -3, "m": 3, "µ": 6, "u": 6}[tok[0]]  # shown precision in base units
            tok = tok[1:]
        out.append(["word", tok])
    return out


def _display_matches(wanted: str, got: str) -> bool:
    """True when Cubase shows the requested display value. Numbers are compared with their units (100 Hz is not
    100 kHz; 1.2 kHz is 1200 Hz) and position (2:1 is not 2:4), to the precision Cubase shows; words must be
    equal, signs included (On is not Off, -inf is not +inf, 1/4 T is not 1/4). Only a measurement unit that Cubase
    adds and the request left out ("-30" vs "-30.0 dB") is accepted."""
    w, g = _tokens(wanted), _tokens(got)
    if not w or not g or any(x[0] == "amb" for x in w + g):  # ambiguous decimal separator: never confirmed
        return False
    if len(g) == len(w) + 1 and g[-1][0] == "word" and g[-1][1] in _UNITS and w[-1][0] == "num":
        g = g[:len(w)]  # a measurement unit only on Cubase's side
    if len(w) != len(g):
        return False
    for a, c in zip(w, g):
        if a[0] != c[0]:
            return False
        if a[0] == "word":
            if a[1] != c[1]:
                return False
        elif abs(a[1] - c[1]) > 0.5 * 10.0 ** -c[2] + 1e-9 * max(1.0, abs(c[1])):
            return False
    return True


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
    if not plugin_uid and not plugin_name:
        raise ValueError("give plugin_uid or plugin_name")
    b = bridge()
    if not plugin_uid:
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


def _plugin_slots(b: CubaseBridge, track: Optional[TrackRef]) -> List[SlotInfo]:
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
    return {"track": res.get("channel") or _selected_title(b),
            "slots": [_wire_slot(s) for s in slots]}


def _wire_slot(s: SlotInfo) -> PluginSlot:
    return PluginSlot(object_id=s["id"], kind=s["kind"], section=s.get("section"), title=s.get("title") or None,
                      type=s.get("type"), plugin=s.get("plugin") or None, occupancy=_occupancy(s))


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
    if res.get("ok") is False:
        raise CubaseError(f"Cubase refused to load '{best['name']}' into the slot; nothing was changed")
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
    r["track"] = _selected_title(b)
    r["instrument_now"] = ((b.objects.get("sel.inst") or {}).get("plugin") or {}).get("name")
    return r


def _insert_slots(slots: List[SlotInfo]) -> List[SlotInfo]:
    """The track's insert slots in rack order: slots of the Inserts section when Cubase names sections (the
    channel strip and other sections are left out), else every effect slot."""
    fx = [s for s in slots if s["kind"] == "effect"]
    ins = [s for s in fx if (s.get("section") or "").lower() == "inserts"]
    return ins or [s for s in fx if not s.get("section")]


def _occupancy(slot: SlotInfo) -> str:
    """occupied (a plug-in name was read), empty (the slot object has no children: nothing loaded) or unknown
    (children but no readable plug-in, or no child count at all)."""
    if slot.get("plugin"):
        return "occupied"
    return "empty" if slot.get("children") == 0 else "unknown"


@tool
def load_effect(name: str, track: Optional[TrackRef] = None, slot: Optional[int] = None,
                replace: bool = False) -> Dict[str, Any]:
    """Insert an effect by name (Cubase 15+), e.g. 'Compressor', 'REVerence', 'FabFilter Pro-Q', 'delay'.
    slot = insert position (0-based); default = first empty insert slot, and the call refuses when every
    insert is taken. A slot that already holds a plug-in is only replaced with replace=True."""
    if slot is not None:
        V.integer("slot", slot, 0, 63)
    b = bridge()
    fx = _insert_slots(_plugin_slots(b, track))
    if not fx:
        raise CubaseError("no insert slots found on this track")
    if slot is not None:
        if not 0 <= slot < len(fx):
            raise ValueError(f"slot must be 0..{len(fx) - 1}")
        target = fx[slot]
        occ = _occupancy(target)
        if occ != "empty" and not replace:
            what = f"already holds '{target['plugin']}'" if occ == "occupied" else "may hold a plug-in (NeoCP could not read it)"
            raise CubaseError(f"insert slot {slot} {what}: pass replace=True to replace it, or leave slot out to use "
                              "the first empty slot; nothing was changed")
    else:
        empty = [s for s in fx if _occupancy(s) == "empty"]
        if not empty:
            raise CubaseError("no insert slot is known to be empty: free one or pass slot and replace=True; "
                              "nothing was changed")
        target = empty[0]
    replaced = target.get("plugin") or None
    r = _load_into(b, target, name, "fx")
    r["track"] = _selected_title(b)
    r["slot"] = fx.index(target)
    if replaced:
        r["replaced"] = replaced
    # read the rack back: the plug-in must now be in that slot
    time.sleep(0.2)
    now = next((s for s in _insert_slots(_plugin_slots(b, None)) if s["id"] == target["id"]), None)
    r["plugin_now"] = (now or {}).get("plugin")
    r["confirmed"] = bool(r["plugin_now"]) and r["plugin_now"] == r["loaded"]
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
        _select_index(b, new[-1]["index"])
    r = load_instrument.__wrapped__(instrument)
    r["new_track"] = new[-1]["name"] if new else _selected_title(b)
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
    if move is not None and (view != "used" or move not in ("next", "prev", "reset")):
        raise ValueError("move works with view='used' and is next | prev | reset")
    if params_page is not None and (view != "focus" or params_page not in ("next", "prev", "reset")):
        raise ValueError("params_page works with view='focus' and is next | prev | reset")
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
        last, deadline = None, time.monotonic() + 1.5
        while time.monotonic() < deadline:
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
    out: Dict[str, Any] = {"view": view, "track": _selected_title(b), "slot": obj.get("title") or None,
                           "plugin": (obj.get("plugin") or {}).get("name") or None,
                           "vendor": (obj.get("plugin") or {}).get("vendor") or None}
    for key in ("on", "bypass", "edit"):
        out[key] = _flag(b, f"{p}.{key}")
    if view == "focus":
        out["parameters"] = [{"index": i, **_val(b, f"{p}.p{i}")} for i in range(16) if b.has(f"{p}.p{i}")]
    return out
