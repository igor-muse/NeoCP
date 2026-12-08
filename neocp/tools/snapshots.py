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


SNAPSHOT_FORMAT = 2


def _read_chain(b: CubaseBridge) -> List[PluginState]:
    """Every loaded plug-in of the selected track: rack position, section, slot title, plug-in name and all its
    parameters. complete=False marks a plug-in whose parameter pages could not all be read."""
    chain = []
    for pos, sl in enumerate(_plugin_slots(b, None)):
        if not sl.get("plugin"):
            continue
        obj = _plugin_param_object(b, sl["id"])
        if not obj:
            continue
        count = int(obj.get("params") or 0)
        params = _read_all_params(b, obj["id"], count)
        chain.append({"position": pos, "section": sl.get("section"), "slot_title": sl.get("title"),
                      "plugin": sl.get("plugin"), "object_id": obj["id"], "param_count": count,
                      "complete": len(params) >= count, "params": params})
    return chain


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
    occurs once in the snapshot and once now. Returns (saved, now or None, status) with status matched | moved |
    missing | ambiguous."""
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
            if len(same_saved) == 1 and len(same_now) == 1:
                m, status = same_now[0], "moved"
            else:
                status = "ambiguous" if same_now else "missing"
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
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{tname.strip()}_{name}")
    path = _snapshot_dir() / f"{safe}_{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"saved_to": str(path), "track": tname,
            "plugins": [{"position": c["position"], "plugin": c["plugin"], "parameters": len(c["params"]),
                         **({} if c["complete"] else {"incomplete": True})} for c in chain]}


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
    """Read and check a snapshot file (format 1 files from older versions are accepted)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read snapshot {path}: {e}") from None
    fmt = data.get("format", 1) if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("chain"), list) or fmt not in (1, SNAPSHOT_FORMAT):
        raise ValueError(f"{path} is not a NeoCP plug-in snapshot this version understands")
    for c in data["chain"]:
        if not isinstance(c, dict) or not isinstance(c.get("plugin"), str) or not isinstance(c.get("params"), list) \
                or "position" not in c or any(not isinstance(p, dict) or "tag" not in p for p in c["params"]):
            raise ValueError(f"{path}: malformed plug-in entry {str(c)[:120]}")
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
    now = _read_chain(b)
    pairs = _match_chain(saved["chain"], now)
    changes = []
    for s, n, status in pairs:
        if n is None:
            changes.append({"plugin": s["plugin"], "position": s["position"],
                            "status": "ambiguous: several of this plug-in moved, not compared" if status == "ambiguous"
                            else "missing now"})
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
    return {"snapshot": str(path), "snapshot_track": saved.get("track"), "track": _selected_title(b),
            "changes": changes, "added_plugins": added, "identical": not changes and not added}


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
    saved = _load_snapshot(path)
    now = _read_chain(b)
    want = [p.lower() for p in plugins] if plugins else None
    out = []
    for s, n, status in _match_chain(saved["chain"], now):
        if want and not any(w in s["plugin"].lower() for w in want):
            continue
        if n is None:
            out.append({"plugin": s["plugin"], "position": s["position"],
                        "status": "ambiguous (several of this plug-in moved), skipped" if status == "ambiguous"
                        else "not on the track, skipped"})
            continue
        diff = _diff_params(s, n)
        item: Dict[str, Any] = {"plugin": s["plugin"], "position": n["position"], "to_change": len(diff),
                                **_param_set_changes(s, n)}
        if status == "moved":
            item["moved_from"] = s["position"]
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
