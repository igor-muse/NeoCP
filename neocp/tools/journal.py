"""Journal of the edits NeoCP makes on tracks. Cubase does not expose events to scripts, so this is the only
record of where a track was cut, which pieces got which event volume and where time was removed. It also tells
whether a voice report is older than an edit that moved time on the track (its time codes are then stale)."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from .. import validate as V
from ..app import _finite, tool
from ..files import atomic_write_text, file_lock
from .common import _export_dir

REPORT_SCHEMA = 2  # voice reports with a provenance block (see report_provenance)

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
    """Append one entry. It records what NeoCP sent (an intention, status dispatched/partial/outcome_unknown),
    not a verified effect: Cubase does not report edits back, and edits made by hand or undone are not seen."""
    e = {"id": uuid.uuid4().hex[:12], "t": round(time.time(), 3), "time": time.strftime("%Y-%m-%d %H:%M:%S"),
         "project": _project(), "tool": tool_name, "track": track.strip(), "operation": operation,
         "bars": [round(float(x), 4) for x in bars], "shifts_time": operation in SHIFTING,
         # the key commands were pressed (Cubase does not report edits back); a verified self-check may say more
         "status": "dispatched", **extra}
    p = _path()
    with file_lock(p):
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_finite(e), ensure_ascii=False, allow_nan=False) + "\n")
    return e


def forget(track: str) -> int:
    """Drop the current project's entries of a track that was removed (a later track with the same name, such
    as a new '(R)' copy, must not inherit them). Returns how many were dropped."""
    p = _path()
    if not p.exists():
        return 0
    proj = _project()
    if proj is None:
        return 0  # which entries belong to the open project cannot be told: drop none (keeping is the safe side)
    keep, dropped = [], 0
    with file_lock(p):  # no record() can append between the read and the replacement
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                keep.append(line)  # never drop what cannot be read
                continue
            if e.get("track", "").strip().lower() == track.strip().lower() and e.get("project") == proj:
                dropped += 1
                continue
            keep.append(line)
        if dropped:
            atomic_write_text(p, "".join(x + "\n" for x in keep))
    return dropped


def entries(track: Optional[str] = None, project: Optional[str] = "current",
            include_unknown: bool = False) -> List[Dict[str, Any]]:
    """Entries of one project (project='current': the project open in Cubase; None: every project). An entry
    matches when its project is the same; an entry or a current project whose name is unknown matches only
    other unknown ones, unless include_unknown (then entries of unknown projects count too: used where a missed
    entry would be unsafe, such as deciding whether a report is stale)."""
    p = _path()
    if not p.exists():
        return []
    every = project is None
    proj = _project() if project == "current" else project
    if not every and proj is None and not include_unknown:
        # the open project cannot be identified: no entry can be shown to belong to it, so none is used to infer
        # what was done in it (staleness, which must not miss anything, passes include_unknown)
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        ep = e.get("project")
        if not every and ep != proj and not (include_unknown and (ep is None or proj is None)):
            continue
        if track is not None and e.get("track", "").strip().lower() != track.strip().lower():
            continue
        out.append(e)
    return out


def shifts_after(t: float, track: Optional[str] = None, project: Optional[str] = "current") -> List[Dict[str, Any]]:
    """Edits that moved time (Delete Time, Insert Silence, shortened pauses) after the moment t. Entries whose
    project is unknown count too (a missed shift would let stale times be used)."""
    return [e for e in entries(track, project=project, include_unknown=True)
            if e.get("shifts_time") and float(e.get("t", 0)) > t]


def report_provenance(track: Optional[str], source: Optional[str], file_offset_s: float,
                      bpm: Optional[float], mapping: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Where a voice report comes from, saved in it: project, track, source file fingerprint, creation time,
    how its file times map to the project (mapping: kind 'file' or 'render', file_offset_s = project seconds of
    file second 0, origin_bar for a render) and the track's timeline revision (time-moving NeoCP edits so far)."""
    proj = _project()
    prov: Dict[str, Any] = {"schema": REPORT_SCHEMA, "report_id": uuid.uuid4().hex[:12],
                            "created_at": round(time.time(), 3), "project": proj, "track": track.strip() if track else None,
                            "file_offset_s": file_offset_s, "bpm": bpm}
    if mapping:
        prov["mapping"] = mapping
    # Cubase gives scripts no project id: the project is known by the name in its window title only
    prov["project_identity"] = ("window title" if proj else "unknown") + \
        " (two projects with the same name are not told apart)"
    if source:
        try:
            st = Path(source).stat()
            prov["source"] = {"name": Path(source).name, "bytes": st.st_size, "mtime": round(st.st_mtime, 3)}
        except OSError:
            prov["source"] = {"name": Path(source).name}
    if track:
        prov["timeline_revision"] = len([e for e in entries(track, include_unknown=True) if e.get("shifts_time")])
    return prov


def report_problems(path: Path, data: Dict[str, Any], track: Optional[str], explicit: bool,
                    require_track: bool = False) -> List[str]:
    """Reasons a report must not drive an edit of `track` in the open project: unknown or different project,
    another track, a newest report without provenance that the caller did not name. require_track (edits
    that change audio): the report must name its track, and it must be `track`. Empty when it may."""
    prov = data.get("provenance") if isinstance(data, dict) else None
    out: List[str] = []
    if not isinstance(prov, dict):
        if require_track:
            # naming the file does not tell which project and track it measured: an edit needs that said on purpose
            out.append(f"the report {path.name} has no provenance (made by an older NeoCP), so its project and "
                       "track are unknown: make a new voice_report, or pass ignore_stale=True to edit with it anyway")
        elif not explicit:
            out.append(f"the newest report {path.name} has no provenance (made by an older NeoCP): pass "
                       "report=<path> to use it anyway, or make a new voice_report")
        return out
    cur = _project()
    if cur is None:
        out.append("the project open in Cubase cannot be identified (no Project window title), so the report "
                   "cannot be matched to it")
    elif prov.get("project") is None:
        out.append(f"the report {path.name} does not say which project it was made in")
    elif prov["project"] != cur:
        out.append(f"the report {path.name} was made in project '{prov['project']}', not in '{cur}'")
    if track and prov.get("track") and prov["track"].strip().lower() != track.strip().lower():
        out.append(f"the report {path.name} is about track '{prov['track']}', not '{track}'")
    elif require_track and not prov.get("track"):
        out.append(f"the report {path.name} does not say which track it measured, so it cannot be shown to be "
                   f"about '{track}': make it with track=... (or from a render of the track)")
    return out


def report_time(path: Path, data: Optional[Dict[str, Any]] = None) -> float:
    """When a report was made: its provenance (survives copies and moves), else the file's modification time."""
    prov = (data or {}).get("provenance") if isinstance(data, dict) else None
    if isinstance(prov, dict) and isinstance(prov.get("created_at"), (int, float)):
        return float(prov["created_at"])
    return path.stat().st_mtime


def stale_report(report: Path, track: Optional[str] = None,
                 data: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    if data is None:
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
    return shifts_after(report_time(report, data), track)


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
            "pieces_changed": len(gains), "entries": es[-V.count("last", last, 100000):],
            "note": "edits undone in Cubase are still listed"}
