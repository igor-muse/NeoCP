"""Journal of the edits NeoCP makes on tracks. Cubase does not expose events to scripts, so this is the only
record of where a track was cut, which pieces got which event volume and where time was removed. It also tells
whether a voice report is older than an edit that moved time on the track (its time codes are then stale)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..app import tool
from .common import _export_dir

JOURNAL = "edit_journal.jsonl"
SHIFTING = {"delete_time", "insert_silence", "shorten_pauses"}


def _path() -> Path:
    return _export_dir() / JOURNAL


def _project() -> Optional[str]:
    try:
        from .. import winui
        for _h, title in winui.host_windows():
            low = title.lower()
            if low.startswith(("cubase", "nuendo")) and " - " in title and "project" in low:
                return title.split(" - ", 1)[1].strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def record(tool_name: str, track: str, operation: str, bars: List[float], **extra: Any) -> Dict[str, Any]:
    e = {"t": round(time.time(), 3), "time": time.strftime("%Y-%m-%d %H:%M:%S"), "project": _project(),
         "tool": tool_name, "track": track.strip(), "operation": operation,
         "bars": [round(float(x), 4) for x in bars], "shifts_time": operation in SHIFTING,
         # the key commands were pressed (Cubase does not report edits back); a verified self-check may say more
         "status": "dispatched", **extra}
    with _path().open("a", encoding="utf-8") as f:
        f.write(json.dumps(e, ensure_ascii=False) + "\n")
    return e


def forget(track: str) -> int:
    """Drop the current project's entries of a track that was removed (a later track with the same name, such
    as a new '(R)' copy, must not inherit them). Returns how many were dropped."""
    p = _path()
    if not p.exists():
        return 0
    proj = _project()
    keep, dropped = [], 0
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("track", "").strip().lower() == track.strip().lower() and (not proj or e.get("project") in (None, proj)):
            dropped += 1
            continue
        keep.append(line)
    if dropped:
        p.write_text("".join(x + "\n" for x in keep), encoding="utf-8")
    return dropped


def entries(track: Optional[str] = None, project: Optional[str] = "current") -> List[Dict[str, Any]]:
    p = _path()
    if not p.exists():
        return []
    proj = _project() if project == "current" else project
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if proj and e.get("project") and e["project"] != proj:
            continue
        if track is not None and e.get("track", "").strip().lower() != track.strip().lower():
            continue
        out.append(e)
    return out


def shifts_after(t: float, track: Optional[str] = None) -> List[Dict[str, Any]]:
    """Edits that moved time (Delete Time, Insert Silence, shortened pauses) after the moment t."""
    return [e for e in entries(track) if e.get("shifts_time") and float(e.get("t", 0)) > t]


def stale_report(report: Path, track: Optional[str] = None) -> List[Dict[str, Any]]:
    return shifts_after(report.stat().st_mtime, track)


def stale_error(what: str, shifts: List[Dict[str, Any]]) -> str:
    last = shifts[-1]
    return (f"{what} is older than {len(shifts)} edit(s) that moved time on the track (last: {last['tool']} "
            f"{last['operation']} on '{last['track']}' at {last['time']}), so its time codes no longer match: make "
            "a new voice_report first (or pass ignore_stale=True if those edits were undone)")


@tool
def edit_journal(track: Optional[str] = None, last: int = 50, all_projects: bool = False) -> Dict[str, Any]:
    """The edits NeoCP made on tracks (edit_range, shorten_pauses, fix_spot, level_voice with event_gain), newest
    last: tool, operation, bars, gain, fades and whether time was moved. Cubase does not let scripts read the
    events on a track, so this is the record of where a track was cut and which pieces got which event volume.
    Edits undone in Cubase (Edit > Undo) are still listed. Only the current project unless all_projects."""
    es = entries(track, project=None if all_projects else "current")
    gains = [e for e in es if e.get("operation") in ("gain", "mute")]
    return {"journal": str(_path()), "project": None if all_projects else _project(), "count": len(es),
            "time_moving_edits": sum(1 for e in es if e.get("shifts_time")),
            "pieces_changed": len(gains), "entries": es[-max(1, int(last)):],
            "note": "edits undone in Cubase are still listed"}
