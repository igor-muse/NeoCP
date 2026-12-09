"""Cubase key commands as tools: search and execution."""
from __future__ import annotations

import time
from typing import Any, Dict, Optional

from .. import validate as V
from ..app import bridge, current_bridge, tool
from ..clients.commands import QUICK, _best_command, _observable_state, _search, commands, reload_commands
from .common import _sync_tracks


@tool
def search_commands(query: str, category: Optional[str] = None, limit: int = 25) -> Dict[str, Any]:
    """Search Cubase's 1400+ key commands (menu functions) by words, e.g. 'quantize', 'bounce', 'export mixdown',
    'add marker', 'zoom full', 'render in place'. Returns category/command pairs for execute_command."""
    hits = _search(query, limit, category)
    b = current_bridge() if (current_bridge() and current_bridge().connected) else None
    for h in hits:
        if b:
            h["available"] = (h["category"], h["command"]) in b.command_ids
    return {"results": hits}


@tool
def list_command_categories() -> Dict[str, int]:
    """All key-command categories with their number of commands."""
    out: Dict[str, int] = {}
    for c in commands():
        out[c["category"]] = out.get(c["category"], 0) + 1
    return dict(sorted(out.items()))


@tool
def execute_command(category: str, command: str, times: int = 1, observe: bool = True,
                    wait_s: float = 1.5) -> Dict[str, Any]:
    """Run a Cubase key command by its internal category/command (see search_commands), e.g.
    ("Edit","Undo"), ("Quantize Category","Quantize"), ("AddTrack","MIDI"), ("File","Save").
    observe=True compares what the script can see before and after (transport, locators, cursor, selected
    tracks and number of mixer channels as Cubase reports them through DirectAccess) and reports 'changes'. No change does not always mean failure: event
    selection, the edit tool, mute of events and dialogs are invisible to the API. But a command that should
    move something visible and reports no change most likely did not run, typically because the Project window
    had no keyboard focus or a dialog was open."""
    times = V.count("times", times)
    wait_s = V.non_negative("wait_s", wait_s, 30.0)
    b = bridge()
    if (category, command) not in b.command_ids:
        hits = _search(command, 1, category) or _search(f"{category} {command}", 1)
        if hits and (hits[0]["category"], hits[0]["command"]) in b.command_ids:
            category, command = hits[0]["category"], hits[0]["command"]
    if (category, command) not in b.command_ids:
        return {"error": f"'{category}/{command}' is not bound in the Cubase script.",
                "fix": "If it is a valid Cubase key command (e.g. new in Cubase 16, see Edit > Key Commands), call "
                       "bind_new_command with the exact category and command name, then reload scripts in Cubase."}
    before = _observable_state(b) if observe else None
    for _ in range(times):
        b.command(category, command)
        time.sleep(0.08)
    res: Dict[str, Any] = {"executed": f"{category}/{command}", "times": times}
    if before is not None:
        changed: Dict[str, Any] = {}

        def diff() -> bool:
            now = _observable_state(b, channels=False)
            changed.clear()
            changed.update({k: {"before": before[k], "after": v} for k, v in now.items() if before.get(k) != v})
            return bool(changed)

        b.wait_for(diff, max(0.0, wait_s))
        if "mixer_channels" in before:
            # The bank mirror's "selected track" can lag or miss Project-window selection changes; Cubase's own
            # mixer state (DirectAccess) is read once more after the wait and replaces it.
            time.sleep(0.2)
            after = _observable_state(b)
            changed.pop("selected_track", None)
            for k in ("mixer_channels", "selected_tracks"):
                if k in after and after[k] != before.get(k):
                    changed[k] = {"before": before.get(k), "after": after[k]}
            if "mixer_channels" in changed:
                _sync_tracks(b)
        res["changes"] = changed
        if not changed:
            res["note"] = ("nothing visible to the API changed; fine for selection/tool/edit commands, but if this "
                           "command should move the cursor, locators, transport or add/remove tracks, it probably "
                           "did not run (Project window focus, open dialog)")
    return res


@tool
def bind_new_command(category: str, command: str) -> Dict[str, Any]:
    """Make any Cubase key command available (e.g. new Cubase 16 functions such as stem separation, Strum,
    Stretch Selection, Instrument Stacks), using the category and the INTERNAL command name as shown in
    Edit > Key Commands. Re-installs the MIDI Remote script; then call reload_bridge_script (it runs Cubase's
    'Reload Scripts' and reconnects)."""
    from ..install import add_extra_command, reinstall_everywhere
    lst = add_extra_command(category, command)
    paths = reinstall_everywhere()
    reload_commands()
    return {"bound": f"{category}/{command}", "extra_commands": lst, "script_reinstalled": paths,
            "next": "In Cubase: MIDI Remote tab > Reload Scripts, then call reconnect."}


def project_action(action: str) -> Dict[str, Any]:
    if action not in QUICK:
        raise ValueError(f"action must be one of {', '.join(QUICK)}")
    b = bridge()
    cat, cmd = QUICK[action]
    if (cat, cmd) not in b.command_ids:
        cat, cmd = _best_command(cmd)
    b.command(cat, cmd)
    time.sleep(0.15)
    return {"done": action, "command": f"{cat}/{cmd}"}


project_action.__doc__ = ("Common edit/project actions. action: " + ", ".join(QUICK) +
                          ". (Edit actions act on the current selection in the project window.)")


project_action = tool(project_action)


@tool
def set_quantize_grid(grid: str = "1/16", triplet: bool = False, dotted: bool = False) -> Dict[str, Any]:
    """Set the project quantize value: 1/1, 1/2, 1/4, 1/8, 1/16, 1/32, 1/64, 1/128 (+ triplet / dotted toggles)."""
    m = {"1/1": "1th", "1/2": "2th", "1/4": "4th", "1/8": "8th", "1/16": "16th", "1/32": "32th", "1/64": "64th", "1/128": "128th"}
    if grid not in m:
        raise ValueError(f"grid must be one of {', '.join(m)}")
    b = bridge()
    b.command("Quantize Category", f"Set Quantize to {m[grid]}")
    if triplet:
        b.command("Quantize Category", "Toggle Quantize Triplet")
    if dotted:
        b.command("Quantize Category", "Toggle Quantize Dotted")
    return {"grid": grid, "triplet_toggled": triplet, "dotted_toggled": dotted}
