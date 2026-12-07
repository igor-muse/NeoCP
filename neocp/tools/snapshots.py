"""Plug-in parameter snapshots: save, diff and restore through DirectAccess."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..bridge import CubaseBridge, CubaseError
from ..models import PluginState
from ..app import TrackRef, bridge, tool
from ..clients.directaccess import _selected_title, _plugin_param_object, _read_all_params, da
from .common import _export_dir, _select
from .plugins import _plugin_slots


def _snapshot_dir() -> Path:
    d = _export_dir() / "plugin_snapshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_chain(b: CubaseBridge) -> List[PluginState]:
    chain = []
    for pos, sl in enumerate(_plugin_slots(b, None)):
        if not sl.get("plugin"):
            continue
        obj = _plugin_param_object(b, sl["id"])
        if not obj:
            continue
        chain.append({"position": pos, "section": sl.get("section"), "slot_title": sl.get("title"),
                      "plugin": sl.get("plugin"), "object_id": obj["id"],
                      "params": _read_all_params(b, obj["id"], int(obj.get("params") or 0))})
    return chain


def _find_snapshot(name: str) -> Path:
    p = Path(os.path.expanduser(name))
    if p.is_file():
        return p
    cands = sorted(_snapshot_dir().glob(f"*{re.sub(r'[^A-Za-z0-9_.-]+', '_', name)}*.json"))
    if not cands:
        raise ValueError(f"no snapshot matching '{name}' in {_snapshot_dir()}")
    return cands[-1]


def _match_chain(saved: List[Dict[str, Any]], now: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]]:
    pairs = []
    used = set()
    for s in saved:
        m = next((n for n in now if id(n) not in used and n["plugin"] == s["plugin"] and n["position"] == s["position"]), None)
        if m is None:
            m = next((n for n in now if id(n) not in used and n["plugin"] == s["plugin"]), None)
        if m is not None:
            used.add(id(m))
        pairs.append((s, m))
    return pairs


def _diff_params(saved: Dict[str, Any], now: Dict[str, Any]) -> List[Dict[str, Any]]:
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
    data = {"track": tname, "name": name, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "chain": chain}
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{tname.strip()}_{name}")
    path = _snapshot_dir() / f"{safe}_{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"saved_to": str(path), "track": tname,
            "plugins": [{"position": c["position"], "plugin": c["plugin"], "parameters": len(c["params"])} for c in chain]}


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


@tool
def plugin_snapshot_diff(snapshot: str, track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """What changed on the track since a snapshot (name or file): per plug-in, the parameters whose value
    differs (saved and current display values), plug-ins added or missing."""
    b = bridge()
    if track is not None:
        _select(b, track)
    path = _find_snapshot(snapshot)
    saved = json.loads(path.read_text(encoding="utf-8"))
    now = _read_chain(b)
    pairs = _match_chain(saved["chain"], now)
    changes = []
    for s, n in pairs:
        if n is None:
            changes.append({"plugin": s["plugin"], "status": "missing now"})
            continue
        d = _diff_params(s, n)
        if d:
            changes.append({"plugin": s["plugin"], "position": n["position"], "changed": len(d), "parameters": d[:60]})
    matched = {id(n) for _s, n in pairs if n is not None}
    added = [n["plugin"] for n in now if id(n) not in matched]
    return {"snapshot": str(path), "snapshot_track": saved.get("track"), "track": _selected_title(b),
            "changes": changes, "added_plugins": added, "identical": not changes and not added}


@tool
def plugin_snapshot_restore(snapshot: str, track: Optional[TrackRef] = None, plugins: Optional[List[str]] = None,
                            dry_run: bool = False) -> Dict[str, Any]:
    """Roll plug-in parameters back to a snapshot (name or file). plugins = only these plug-in names.
    Plug-ins are matched by name and position; plug-ins that are no longer on the track are skipped (this
    does not load or remove plug-ins). dry_run=True lists what would change. Afterwards the values are read
    back and parameters that did not take are reported."""
    b = bridge()
    if track is not None:
        _select(b, track)
    path = _find_snapshot(snapshot)
    saved = json.loads(path.read_text(encoding="utf-8"))
    now = _read_chain(b)
    want = [p.lower() for p in plugins] if plugins else None
    out = []
    for s, n in _match_chain(saved["chain"], now):
        if want and not any(w in s["plugin"].lower() for w in want):
            continue
        if n is None:
            out.append({"plugin": s["plugin"], "status": "not on the track, skipped"})
            continue
        diff = _diff_params(s, n)
        item: Dict[str, Any] = {"plugin": s["plugin"], "position": n["position"], "to_change": len(diff)}
        if not dry_run and diff:
            failed = []
            for d in diff:
                try:
                    da(b).set(root="selected", object_id=n["object_id"], tag=d["tag"], value=d["saved_value"])
                except CubaseError as e:
                    failed.append({"title": d["title"], "error": str(e)})
            time.sleep(0.3)
            left = _diff_params(s, {"params": _read_all_params(b, n["object_id"], len(n["params"]))})
            item.update({"restored": len(diff) - len(left), "not_taken": [x["title"] for x in left][:30],
                         "errors": failed[:10]})
        elif dry_run:
            item["parameters"] = diff[:60]
        out.append(item)
    return {"snapshot": str(path), "track": _selected_title(b), "dry_run": dry_run, "plugins": out}
