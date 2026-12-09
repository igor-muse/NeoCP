"""Plug-in parameter snapshots: save, diff and restore through DirectAccess."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..bridge import CubaseBridge, CubaseError
from ..models import PluginState, ReadablePlugin, UnknownSlot, UnreadablePlugin
from ..app import TrackRef, _finite, bridge, tool
from ..clients.directaccess import _selected_title, _plugin_param_object, _read_all_params, da
from .common import _export_dir, _select
from .plugins import _occupancy, _plugin_slots


def _snapshot_dir() -> Path:
    d = _export_dir() / "plugin_snapshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


SNAPSHOT_FORMAT = 2


def _read_chain(b: CubaseBridge) -> List[PluginState]:
    """Every loaded plug-in of the selected track: rack position, section, slot title, plug-in name and all its
    parameters. complete=False marks a plug-in whose parameter pages could not all be read."""
    chain: List[PluginState] = []
    for pos, sl in enumerate(_plugin_slots(b, None)):
        occ = _occupancy(sl)
        if occ == "empty":
            continue
        if occ == "unknown":  # may hold a plug-in NeoCP cannot name: kept, so a chain is never called complete
            chain.append(UnknownSlot(position=pos, section=sl.get("section"), slot_title=sl.get("title"),
                                     plugin=None, occupancy="unknown", object_id=None, param_count=0,
                                     complete=False, unreadable=True, params=[]))
            continue
        obj = _plugin_param_object(b, sl["id"])
        if not obj:  # a loaded plug-in whose parameters cannot be reached: listed, never silently left out
            chain.append(UnreadablePlugin(position=pos, section=sl.get("section"), slot_title=sl.get("title"),
                                          plugin=sl.get("plugin"), object_id=None, param_count=0,
                                          complete=False, unreadable=True, params=[]))
            continue
        count = int(obj.get("params") or 0)
        params = _read_all_params(b, obj["id"], count)
        tags = [p.get("tag") for p in params]
        complete = (len(params) >= count and len(set(tags)) == len(tags)
                    and all(_valid_value(p.get("value")) for p in params))
        chain.append(ReadablePlugin(position=pos, section=sl.get("section"), slot_title=sl.get("title"),
                                    plugin=sl.get("plugin"), object_id=obj["id"], param_count=count,
                                    complete=complete, params=params))
    return chain


def _valid_value(v: Any) -> bool:
    """A normalized parameter value: a finite number in 0..1 (bool excluded)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0.0 <= float(v) <= 1.0


def _find_snapshot(name: str) -> Path:
    p = Path(os.path.expanduser(name))
    if p.is_file():
        return p
    cands = sorted(_snapshot_dir().glob(f"*{re.sub(r'[^A-Za-z0-9_.-]+', '_', name)}*.json"))
    if not cands:
        raise ValueError(f"no snapshot matching '{name}' in {_snapshot_dir()}")
    return cands[-1]


def _match_chain(saved: List[Dict[str, Any]], now: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]]:
    """Pair each saved plug-in with the plug-in now on the track. Exact match: same plug-in in the same rack
    position (and section, when both know it). Otherwise only an unambiguous move is accepted: the plug-in name
    occurs once in the snapshot and once now, and neither chain has a slot of unknown content (such a slot could
    hold another instance of the same plug-in, so a move is never inferred then). Both lists are whole chains,
    unknown slots included. Returns (saved, now or None, status) for every readable saved plug-in, with status
    matched | moved | missing | ambiguous."""
    unknown = any(not x.get("plugin") for x in list(saved) + list(now))
    saved = [x for x in saved if x.get("plugin")]
    now = [x for x in now if x.get("plugin")]
    pairs = []
    used = set()
    for s in saved:
        def same_place(n: Dict[str, Any]) -> bool:
            if n["plugin"] != s["plugin"] or n["position"] != s["position"]:
                return False
            return not (s.get("section") and n.get("section")) or s["section"] == n["section"]
        m = next((n for n in now if id(n) not in used and same_place(n)), None)
        status = "matched"
        if m is None:
            same_saved = [x for x in saved if x["plugin"] == s["plugin"]]
            same_now = [n for n in now if id(n) not in used and n["plugin"] == s["plugin"]]
            if len(same_saved) == 1 and len(same_now) == 1 and not unknown:
                m, status = same_now[0], "moved"
            else:
                status = "ambiguous" if (same_now or unknown) else "missing"
        if m is not None:
            used.add(id(m))
        pairs.append((s, m, status))
    return pairs


def _diff_params(saved: Dict[str, Any], now: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Parameters whose value differs between a saved plug-in and the current one."""
    cur = {p["tag"]: p for p in now["params"]}
    out = []
    for p in saved["params"]:
        c = cur.get(p["tag"])
        if c is None or p.get("value") is None or c.get("value") is None:
            continue
        if abs(float(c["value"]) - float(p["value"])) > 1e-4:
            out.append({"tag": p["tag"], "title": p.get("title"), "saved": p.get("display"), "now": c.get("display"),
                        "saved_value": p["value"], "now_value": c["value"]})
    return out


def _param_set_changes(saved: Dict[str, Any], now: Dict[str, Any]) -> Dict[str, Any]:
    """Parameters that cannot be compared: in the snapshot but not now (missing), new now (added), without a
    readable value on either side (unreadable), and incomplete reads."""
    cur = {p["tag"]: p for p in now["params"]}
    old = {p["tag"]: p for p in saved["params"]}
    out: Dict[str, Any] = {}
    missing = [p.get("title") or p["tag"] for t, p in old.items() if t not in cur]
    added = [p.get("title") or p["tag"] for t, p in cur.items() if t not in old]
    unreadable = [p.get("title") or t for t, p in old.items()
                  if t in cur and (p.get("value") is None or cur[t].get("value") is None)]
    if missing:
        out["parameters_missing"] = missing[:30]
    if added:
        out["parameters_added"] = added[:30]
    if unreadable:
        out["parameters_unreadable"] = unreadable[:30]
    if saved.get("complete") is False or now.get("complete") is False:
        out["incomplete_read"] = True
    return out


@tool
def plugin_snapshot(name: str = "snapshot", track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Save every parameter of every plug-in on the track (inserts, strip, instrument; DirectAccess, Cubase 15+)
    to a JSON snapshot, so settings can be compared (plugin_snapshot_diff) and rolled back
    (plugin_snapshot_restore). Take one before experimenting."""
    b = bridge()
    if track is not None:
        _select(b, track)
    tname = _selected_title(b)
    chain = _read_chain(b)
    data = {"format": SNAPSHOT_FORMAT, "track": tname, "name": name, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "chain": chain}
    from ..files import atomic_write_text, safe_part, unique_path
    path = unique_path(_snapshot_dir(), safe_part(f"{tname.strip()}_{name}"), ".json")
    atomic_write_text(path, json.dumps(_finite(data), ensure_ascii=False, indent=1, allow_nan=False))
    return {"saved_to": str(path), "track": tname,
            "plugins": [{"position": c["position"], "plugin": c["plugin"], "parameters": len(c["params"]),
                         **({} if c["complete"] else {"incomplete": True}),
                         **({"occupancy": "unknown"} if c.get("occupancy") == "unknown" else {})} for c in chain]}


@tool
def list_plugin_snapshots() -> Dict[str, Any]:
    """Saved plug-in snapshots (newest last)."""
    out = []
    for p in sorted(_snapshot_dir().glob("*.json"), key=lambda x: x.stat().st_mtime):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out.append({"file": str(p), "track": d.get("track"), "name": d.get("name"), "time": d.get("time"),
                        "plugins": [c["plugin"] for c in d.get("chain", [])]})
        except Exception:  # noqa: BLE001
            continue
    return {"snapshots": out}


def _load_snapshot(path: Path) -> Dict[str, Any]:
    """Read and validate a whole snapshot before anything is written to Cubase (format 1 files from older
    versions are accepted): plug-in entries with a name, an integer position, unique parameter tags and values
    that are finite numbers in 0..1 (or missing, for a parameter that could not be read)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read snapshot {path}: {e}") from None
    fmt = data.get("format", 1) if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("chain"), list) or fmt not in (1, SNAPSHOT_FORMAT):
        raise ValueError(f"{path} is not a NeoCP plug-in snapshot this version understands")
    positions: List[int] = []
    for c in data["chain"]:
        bad = None
        unknown_slot = isinstance(c, dict) and c.get("plugin") is None and c.get("occupancy") == "unknown"
        if not isinstance(c, dict) or not (isinstance(c.get("plugin"), str) or unknown_slot) \
                or not isinstance(c.get("params"), list):
            bad = "entry without plug-in name or parameter list"
        elif not isinstance(c.get("position"), int) or isinstance(c.get("position"), bool) or c["position"] < 0:
            bad = "position is not a non-negative integer"
        else:
            tags = []
            for prm in c["params"]:
                if not isinstance(prm, dict) or not isinstance(prm.get("tag"), int) or isinstance(prm.get("tag"), bool):
                    bad = "parameter without an integer tag"
                    break
                if prm.get("value") is not None and not _valid_value(prm.get("value")):
                    bad = f"parameter {prm['tag']} has value {prm.get('value')!r} (not a number in 0..1)"
                    break
                tags.append(prm["tag"])
            if bad is None and len(set(tags)) != len(tags):
                bad = "duplicate parameter tags"
        if bad is None and c["position"] in positions:
            bad = f"rack position {c['position']} appears more than once"
        if bad:
            raise ValueError(f"{path}: malformed plug-in entry ({bad}): {str(c)[:120]}")
        positions.append(c["position"])
    return data


@tool
def plugin_snapshot_diff(snapshot: str, track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """What changed on the track since a snapshot (name or file): per plug-in, the parameters whose value
    differs (saved and current display values), parameters that appeared, disappeared or could not be read,
    plug-ins added or missing, and plug-ins that cannot be matched unambiguously (two of the same moved)."""
    b = bridge()
    if track is not None:
        _select(b, track)
    path = _find_snapshot(snapshot)
    saved = _load_snapshot(path)
    now_all = _read_chain(b)
    now = [n for n in now_all if n.get("plugin")]
    unknown_now = [n["position"] for n in now_all if not n.get("plugin")]
    unknown_saved = [c["position"] for c in saved["chain"] if not c.get("plugin")]
    pairs = _match_chain(saved["chain"], now_all)
    changes = []
    for s, n, status in pairs:
        if n is None:
            changes.append({"plugin": s["plugin"], "position": s["position"],
                            "status": "ambiguous: it may have moved, or a slot of unknown content may hold it; not compared"
                            if status == "ambiguous"
                            else "missing now"})
            continue
        if n.get("unreadable"):
            changes.append({"plugin": s["plugin"], "position": n["position"], "status": "parameters cannot be read now"})
            continue
        d = _diff_params(s, n)
        extra = _param_set_changes(s, n)
        if d or extra or status == "moved":
            item: Dict[str, Any] = {"plugin": s["plugin"], "position": n["position"], "changed": len(d),
                                    "parameters": d[:60], **extra}
            if status == "moved":
                item["moved_from"] = s["position"]
            changes.append(item)
    matched = {id(n) for _s, n, _st in pairs if n is not None}
    added = [n["plugin"] for n in now if id(n) not in matched]
    out: Dict[str, Any] = {"snapshot": str(path), "snapshot_track": saved.get("track"), "track": _selected_title(b),
                           "changes": changes, "added_plugins": added}
    if unknown_now:
        out["unknown_slots_now"] = unknown_now
    if unknown_saved:
        out["unknown_slots_in_snapshot"] = unknown_saved
    # identical only for a fully enumerated chain on both sides
    out["identical"] = not changes and not added and not unknown_now and not unknown_saved
    return out


@tool
def plugin_snapshot_restore(snapshot: str, track: Optional[TrackRef] = None, plugins: Optional[List[str]] = None,
                            dry_run: bool = False) -> Dict[str, Any]:
    """Roll plug-in parameters back to a snapshot (name or file). plugins = only these plug-in names.
    A plug-in is matched by name and rack position; a moved plug-in only when it is the single one of its name
    (two identical plug-ins that moved are skipped as ambiguous, so the wrong instance never receives values).
    Plug-ins no longer on the track are skipped (this does not load or remove plug-ins), and parameters that
    no longer exist are reported. dry_run=True lists what would change. Afterwards the values are read back
    and parameters that did not take are reported."""
    b = bridge()
    if track is not None:
        _select(b, track)
    path = _find_snapshot(snapshot)
    saved = _load_snapshot(path)  # the whole file is validated before anything is written
    now_all = _read_chain(b)
    now = [n for n in now_all if n.get("plugin")]
    unknown_now = [n["position"] for n in now_all if not n.get("plugin")]
    want = [p.lower() for p in plugins] if plugins else None
    out = []
    plan = []  # (report item, current plug-in, parameters to write): built in full before the first write
    for s, n, status in _match_chain(saved["chain"], now_all):
        if want and not any(w in s["plugin"].lower() for w in want):
            continue
        if n is None:
            out.append({"plugin": s["plugin"], "position": s["position"],
                        "status": "ambiguous (it may have moved, or a slot of unknown content may hold it), skipped"
                        if status == "ambiguous"
                        else "not on the track, skipped"})
            continue
        if n.get("unreadable") or s.get("unreadable"):
            out.append({"plugin": s["plugin"], "position": n["position"],
                        "status": "parameters cannot be read, skipped"})
            continue
        diff = [d for d in _diff_params(s, n) if _valid_value(d["saved_value"])]
        item: Dict[str, Any] = {"plugin": s["plugin"], "position": n["position"], "to_change": len(diff),
                                **_param_set_changes(s, n)}
        if status == "moved":
            item["moved_from"] = s["position"]
        if dry_run:
            item["parameters"] = diff[:60]
        out.append(item)
        if diff and not dry_run:
            plan.append((item, n, diff))
    for item, n, diff in plan:
        errors = {}
        for d in diff:
            try:
                da(b).set(root="selected", object_id=n["object_id"], tag=d["tag"], value=d["saved_value"])
            except CubaseError as e:
                errors[d["tag"]] = str(e)
        time.sleep(0.3)
        back = {p["tag"]: p for p in _read_all_params(b, n["object_id"], int(n.get("param_count") or len(n["params"])))}
        confirmed, rejected, unknown = [], [], []
        for d in diff:  # every attempted parameter is judged on its own read-back
            got = (back.get(d["tag"]) or {}).get("value")
            if d["tag"] in errors:
                rejected.append({"title": d["title"], "error": errors[d["tag"]]})
            elif not _valid_value(got):
                unknown.append(d["title"])
            elif abs(float(got) - float(d["saved_value"])) <= 1e-4:
                confirmed.append(d["title"])
            else:
                rejected.append({"title": d["title"], "now": (back.get(d["tag"]) or {}).get("display")})
        item.update({"restored": len(confirmed), "not_taken": rejected[:30], "unknown": unknown[:30]})
    res: Dict[str, Any] = {"snapshot": str(path), "track": _selected_title(b), "dry_run": dry_run, "plugins": out}
    if unknown_now:
        res["unknown_slots_now"] = unknown_now  # slots that may hold a plug-in NeoCP cannot read: not restored
    unknown_saved = [c["position"] for c in saved["chain"] if not c.get("plugin")]
    if unknown_saved:
        res["unknown_slots_in_snapshot"] = unknown_saved
    return res
