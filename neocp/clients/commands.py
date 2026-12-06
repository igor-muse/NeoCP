"""Key-command client: the command catalogue, search and checked execution."""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional

from ..bridge import CubaseBridge, CubaseError
from ..app import DATA
from .directaccess import _da_channels, _selected_channels
from .mixer import _flag


_COMMANDS: Optional[List[Dict[str, Any]]] = None


def reload_commands() -> None:
    """Forget the cached catalogue (re-read with user-added commands on next use)."""
    global _COMMANDS
    _COMMANDS = None


def commands() -> List[Dict[str, Any]]:
    global _COMMANDS
    if _COMMANDS is None:
        _COMMANDS = json.loads((DATA / "commands.json").read_text(encoding="utf-8"))
        try:
            from ..install import extra_commands
            for cat, cmd in extra_commands():
                _COMMANDS.append({"group": cat, "label": cmd, "category": cat, "command": cmd, "user_added": True})
        except Exception:
            pass
    return _COMMANDS


def _best_command(text: str) -> tuple:
    hits = _search(text, 1)
    if not hits:
        raise CubaseError(f"no command matching '{text}'")
    return hits[0]["category"], hits[0]["command"]


def _search(query: str, limit: int, category: Optional[str] = None) -> List[Dict[str, Any]]:
    q = query.lower().strip()
    words = [w for w in re.split(r"\W+", q) if w]
    scored = []
    for c in commands():
        if category and c["category"].lower() != category.lower():
            continue
        hay = f'{c["category"]} {c["group"]} {c["label"]} {c["command"]}'.lower()
        if not all(w in hay for w in words):
            continue
        score = 0
        lab = c["label"].lower()
        if lab == q or c["command"].lower() == q:
            score += 100
        if lab.startswith(q):
            score += 30
        score -= len(lab) * 0.1
        scored.append((score, c))
    scored.sort(key=lambda x: -x[0])
    return [c for _, c in scored[:limit]]


def _observable_state(b: CubaseBridge, channels: bool = True) -> Dict[str, Any]:
    """What the script can see of Cubase right now; used to tell whether a key command did anything."""
    tr = b.transport
    st: Dict[str, Any] = {k: tr.get(k) for k in ("cursor", "left", "right", "tempo")}
    for k in ("play", "record", "cycle", "metronome"):
        st[k] = _flag(b, f"transport.{k}")
    st["selected_track"] = b.channel_title("sel")
    if channels:
        try:
            chans = _da_channels(b)
            if chans:
                st["mixer_channels"] = len(chans)
                st["selected_tracks"] = _selected_channels(b)
        except Exception:  # noqa: BLE001
            pass
    return st


QUICK = {
    "undo": ("Edit", "Undo"), "redo": ("Edit", "Redo"), "save": ("File", "Save"),
    "save_new_version": ("File", "Save New Version"), "copy": ("Edit", "Copy"), "cut": ("Edit", "Cut"),
    "paste": ("Edit", "Paste"), "delete": ("Edit", "Delete"), "duplicate": ("Edit", "Duplicate"),
    "select_all": ("Edit", "Select All"), "select_none": ("Edit", "Select None"),
    "split_at_cursor": ("Edit", "Split at Cursor"), "glue": ("Edit", "Glue"),
    "quantize": ("Quantize Category", "Quantize"), "undo_quantize": ("Quantize Category", "Undo Quantize"),
    "quantize_ends": ("Quantize Category", "Quantize Ends"), "quantize_lengths": ("Quantize Category", "Quantize Lengths"),
    "legato": ("MIDI", "Legato"), "delete_doubles": ("MIDI", "Delete Doubles"), "dissolve_part": ("MIDI", "Dissolve Part"),
    "bounce_midi": ("MIDI", "Bounce"), "insert_marker": ("Marker", "Insert Marker"),
    "insert_cycle_marker": ("Marker", "Insert Cycle Marker"), "snap_on_off": ("Edit", "Snap On/Off"),
    "zoom_full": ("Zoom", "Zoom Full"), "open_mixer": ("Devices", "Mixer"), "open_editor": ("Edit", "Open"),
    "loop_selection": ("Transport", "Loop Selection"), "locators_to_selection": ("Transport", "Locators to Selection"),
    "export_mixdown": ("File", "Export Audio Mixdown"), "import_midi": ("File", "Import MIDI File"),
    "import_audio": ("File", "Import Audio File"), "mute_events": ("Edit", "Mute Events"),
    "unmute_all": ("Edit", "Unmute All"), "unsolo_all": ("Edit", "Deactivate All Solo"),
    "render_in_place": ("Render in Place", "Render"), "send_all_notes_off": ("MIDI", "Send All Notes Off Message"),
}


def _command_checked(b: CubaseBridge, category: str, command: str, check, timeout: float = 3.0) -> bool:
    """Run a key command once and wait until check() is true. False = it did not take effect (e.g. Cubase
    opened a confirmation dialog, or the focused window ignores the command). Never retried: most commands
    are not idempotent (a late success plus a retry would duplicate or delete twice)."""
    b.command(category, command)
    return b.wait_for(check, timeout)
