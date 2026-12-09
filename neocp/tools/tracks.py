"""Creating, editing and removing tracks."""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from .. import validate as V
from ..app import TrackRef, bridge, tool
from ..clients.commands import _best_command
from ..clients.directaccess import _da_channels, _mixer_tracks, _norm_title, _selected_channels
from .common import _require_exclusive, _select, _select_exclusive, _sync_tracks, _wait_restored, _wait_vanished


TRACK_TYPES = {
    "audio": ("AddTrack", "Audio"), "audio_mono": ("AddTrack", "Audio Mono"),
    "instrument": ("AddTrack", "Instrument"), "midi": ("AddTrack", "MIDI"), "sampler": ("AddTrack", "Sampler"),
    "fx": ("AddTrack", "FX Channel"), "group": ("AddTrack", "Group Channel"), "folder": ("AddTrack", "Folder"),
    "marker": ("AddTrack", "Marker"), "chord": ("AddTrack", "Chord"), "arranger": ("AddTrack", "Arranger"),
    "tempo": ("AddTrack", "Tempo"), "signature": ("AddTrack", "Signature"), "ruler": ("AddTrack", "Ruler"),
    "transpose": ("AddTrack", "TransposeTrack"), "vca": ("AddTrack", "VCA Fader"), "video": ("AddTrack", "Video"),
    "dialog": ("AddTrack", "OpenDialog"), "from_preset": ("AddTrack", "From Track Presets"),
}


MIXER_TRACK_TYPES = {"audio", "audio_mono", "instrument", "midi", "sampler", "fx", "group", "vca"}


NO_DIALOG_TYPES = {"audio_mono"}  # verified on Cubase 16.0.5; audio, midi and group open the Add Track dialog


@tool
def create_track(track_type: str = "audio_mono", count: int = 1, after_track: Optional[TrackRef] = None) -> Dict[str, Any]:
    """Add tracks. track_type: audio_mono (default), audio, instrument, midi, sampler, fx, group, folder,
    marker, chord, arranger, tempo, signature, ruler, transpose, vca, video, dialog (opens Add Track dialog),
    from_preset. New tracks are inserted below the selected track (after_track selects first).
    On Cubase 16.0.5 only audio_mono is added directly; audio (stereo), midi, group and instrument open
    Cubase's Add Track dialog (often on another monitor), which needs a click on Add Track or Cancel. For mixer
    track types the result is checked with DirectAccess; when nothing was added the call stops and says so
    instead of pressing the command again (each press would open another dialog)."""
    count = V.count("count", count, 16)
    if track_type not in TRACK_TYPES:
        raise ValueError(f"track_type must be one of {', '.join(TRACK_TYPES)}")
    b = bridge()
    if after_track is not None:
        _select(b, after_track)
    verify = track_type in MIXER_TRACK_TYPES and bool(_da_channels(b))
    added: List[str] = []
    for i in range(count):
        before = [c["title"] for c in _mixer_tracks(b)] if verify else []
        b.command(*TRACK_TYPES[track_type])
        if not verify:
            time.sleep(0.35)
            continue
        new: List[str] = []
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not new:
            time.sleep(0.25)
            now = [c["title"] for c in _mixer_tracks(b)]
            if len(now) > len(before):
                rest = list(before)
                new = [t for t in now if not (t in rest and not rest.remove(t))]
        if not new:
            _sync_tracks(b)
            return {"created": len(added), "added": added, "error": (
                f"Cubase did not add the {track_type} track: it most likely opened its Add Track dialog (look on "
                "every monitor) or the Project window had no focus. Click Add Track or Cancel there. "
                "audio_mono is added without a dialog.")}
        added += new
    _sync_tracks(b)
    res: Dict[str, Any] = {"created": len(added) if verify else count, "track_type": track_type,
                           "tracks": b.bank_channels()}
    if verify:
        res["added"] = added
    else:
        res["note"] = "not checked (not a mixer track, or DirectAccess is unavailable); look at the track list"
    return res


@tool
def track_operation(operation: str, track: Optional[TrackRef] = None, confirm: bool = False) -> Dict[str, Any]:
    """Operations on the selected track (track selects first): duplicate | remove (needs confirm=True) |
    remove_empty (needs confirm) | fold | unfold | move_to_folder | lock | freeze | disable | colorize |
    select_next | select_prev | select_all_events | show_automation | hide_automation | rename (starts inline rename)."""
    ops = {
        "duplicate": ("Project", "Duplicate Tracks"),
        "remove": ("Project", "Remove Selected Tracks"),
        "remove_empty": ("Project", "Remove Empty Tracks"),
        "fold": ("Project", "Folding: Fold Tracks"), "unfold": ("Project", "Folding: Unfold Tracks"),
        "move_to_folder": ("Project", "Folding: Tracks To Folder"),
        "lock": ("Edit", "Lock/Unlock Track"),
        "freeze": ("Edit", "Freeze/Unfreeze Selected Tracks (with Current Settings)"),
        "disable": ("Audio", "Disable/Enable Track"),
        "colorize": ("Project", "Set Track/Event Color"),
        "select_next": ("Project", "Select Track: Next"), "select_prev": ("Project", "Select Track: Prev"),
        "select_all_events": ("Edit", "Select All on Tracks"),
        "show_automation": ("Automation", "Show Used Automation (Selected Tracks)"),
        "hide_automation": ("Automation", "Hide All Automation"),
        "rename": ("Edit", "Rename First Selected Track"),
    }
    if operation not in ops:
        raise ValueError(f"operation must be one of {', '.join(ops)}")
    if operation in ("remove", "remove_empty") and not confirm:
        raise ValueError("destructive: call again with confirm=True")
    b = bridge()
    sel = _select(b, track) if track is not None else None
    if sel is not None and operation not in ("remove", "remove_empty", "hide_automation", "select_next", "select_prev"):
        # these commands act on every selected track: the named track must be the only one
        _require_exclusive(b, sel["name"], sel["index"])
    cat, cmd = ops[operation]
    if (cat, cmd) not in b.command_ids:
        cat, cmd = _best_command(cmd)
    if operation == "remove":
        # Same safe path as remove_tracks: exclusive selection, DirectAccess checks, undo if more went.
        sel = _selected_channels(b)
        if len(sel) != 1:
            return {"error": f"not removing: Cubase reports these tracks selected: {sel}", "selected": sel}
        return remove_tracks.__wrapped__([sel[0]], confirm=True)
    if operation == "duplicate":
        n0 = len(_mixer_tracks(b))
        b.command(cat, cmd)
        changed = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not changed:
            time.sleep(0.25)
            changed = len(_mixer_tracks(b)) != n0
        _sync_tracks(b)
        out = {"done": operation if changed else None, "selected_track": b.channel_title("sel"),
               "tracks": b.bank_channels()}
        if not changed:
            out["error"] = ("Cubase did not duplicate the track: a dialog may be open, "
                            "or the Project window does not have focus")
        return out
    b.command(cat, cmd)
    time.sleep(0.3)
    return {"done": operation, "selected_track": b.channel_title("sel"), "tracks": b.bank_channels()}


@tool
def remove_tracks(tracks: List[str], confirm: bool = False) -> Dict[str, Any]:
    """Remove tracks by exact name, safely. Without confirm it only reports what would be removed: show that
    list to the user and get an explicit yes before calling again with confirm=True (Cubase may delete
    tracks with events without asking when its warning is switched off; Edit > Undo restores them).
    Names are matched exactly (case and repeated spaces ignored); a missing or ambiguous name refuses the
    whole call. Tracks are removed one at a time: the bank mirror is refreshed, the track is selected with
    Cubase's exclusive Select Track: Prev/Next commands (stepping by bank index), Cubase
    (DirectAccess) must report exactly that track selected on two reads, and after the command exactly that
    track must be gone. If Cubase removed anything else, Edit > Undo is run at once and the restore is
    checked. Any check that fails stops the run."""
    names = [t for t in (tracks or []) if str(t).strip()]
    if not names:
        raise ValueError("give the names of the tracks to remove")
    b = bridge()
    chans = _mixer_tracks(b)
    plan, problems = [], []
    for name in names:
        hits = [c for c in chans if _norm_title(c["title"]) == _norm_title(name)]
        if len(hits) != 1:
            problems.append({"track": name, "matches": [c["title"] for c in hits]})
        else:
            plan.append(hits[0]["title"])
    if problems:
        return {"error": "every name must match exactly one track; nothing was removed", "problems": problems,
                "tracks": [c["title"] for c in chans]}
    if len(set(_norm_title(p) for p in plan)) != len(plan):
        return {"error": "a track is listed twice; nothing was removed"}
    if not confirm:
        return {"would_remove": plan, "remaining": [c["title"] for c in chans if c["title"] not in plan],
                "next": "show this list to the user; after an explicit yes call again with confirm=True"}
    cat, cmd = ("Project", "Remove Selected Tracks")
    if (cat, cmd) not in b.command_ids:
        cat, cmd = _best_command(cmd)
    removed: List[str] = []
    for title in plan:
        b.connected = False
        b.connect()
        idx = next((c["index"] for c in b.bank_channels() if _norm_title(c["name"]) == _norm_title(title)), None)
        if idx is None:
            return {"removed": removed, "error": f"'{title}' is not in the track bank; stopped"}
        _select_exclusive(b, title, idx)
        sel = []
        for _ in range(2):
            time.sleep(0.5)
            sel = _selected_channels(b)
            if [_norm_title(x) for x in sel] != [_norm_title(title)]:
                return {"removed": removed,
                        "error": f"not removing '{title}': Cubase reports {sel} selected; stopped"}
        before = [c["title"] for c in _mixer_tracks(b)]
        b.command(cat, cmd)
        vanished = _wait_vanished(b, before)
        if [_norm_title(v) for v in vanished] != [_norm_title(title)]:
            extra = [v for v in vanished if _norm_title(v) != _norm_title(title)]
            if extra:
                b.command("Edit", "Undo")
                back = _wait_restored(b, before)
                res = {"removed": removed, "undone": vanished, "restored": back,
                       "error": f"Cubase removed {vanished} instead of only '{title}'; stopped"}
                if not back:
                    res["error"] += ". Edit > Undo did not bring them back yet: check the project and undo by hand"
                return res
            return {"removed": removed, "error": f"Cubase did not remove '{title}' (a confirmation dialog may be "
                                                 "open, or the Project window has no focus); stopped"}
        removed.append(title)
        from . import journal as J
        J.forget(title)
    b.connected = False
    b.connect()
    return {"removed": removed, "tracks": [c["title"] for c in _mixer_tracks(b)]}
