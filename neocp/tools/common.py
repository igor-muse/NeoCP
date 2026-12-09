"""Shared helpers for tools: mirror values, toggles, levels, track resolution and selection."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..bridge import CubaseBridge, CubaseError
from ..app import _finite, current_bridge
from ..clients.directaccess import ChannelListIncomplete, _da_channels, da_supported, _mixer_tracks, _norm_title, _selected_channels, da
from ..clients.mixer import _flag, _val
from ..outcome import Check


def _channel_summary(b: CubaseBridge, pre: str, index: Optional[int] = None) -> Dict[str, Any]:
    o = b.objects.get(pre) or {}
    d: Dict[str, Any] = {"name": b.channel_title(pre)}
    if index is not None:
        d["index"] = index
    if o.get("color"):
        d["color_rgba"] = o["color"]
    d["volume"] = _val(b, f"{pre}.volume")
    d["pan"] = _val(b, f"{pre}.pan")
    for k in ("mute", "solo", "rec", "monitor", "selected", "aread", "awrite"):
        if b.has(f"{pre}.{k}"):
            d[{"rec": "record_arm", "aread": "automation_read", "awrite": "automation_write"}.get(k, k)] = _flag(b, f"{pre}.{k}")
    return d


def _sends(b: CubaseBridge, pre: str) -> List[Dict[str, Any]]:
    out = []
    for i in range(int(b.info.get("send_slots", 8))):
        sp = f"{pre}.send{i}"
        if not b.has(f"{sp}.level"):
            continue
        o = b.objects.get(sp) or {}
        dest = o.get("title")
        out.append({"slot": i, "destination": dest, "on": _flag(b, f"{sp}.on"),
                    "level": _val(b, f"{sp}.level"), "pre_fader": _flag(b, f"{sp}.prepost")})
    return out


def _plugin(b: CubaseBridge, pre: str) -> Dict[str, Any]:
    o = b.objects.get(pre) or {}
    p = o.get("plugin") or {}
    d = {"plugin": p.get("name") or None, "vendor": p.get("vendor") or None, "title": o.get("title")}
    for k, n in (("on", "active"), ("bypass", "bypassed"), ("edit", "editor_open")):
        if b.has(f"{pre}.{k}"):
            d[n] = _flag(b, f"{pre}.{k}")
    return d


def _track_count_hint(b: CubaseBridge) -> int:
    return len(b.bank_channels())


def _sync_tracks(b: CubaseBridge) -> bool:
    """Refresh the bank mirror when it no longer matches the channels Cubase reports (it lags after tracks are
    added, removed or moved: slots keep old names). Compares the ordered channel names of the mirrored page with
    the same stretch of the DirectAccess list (Project order) and redoes the handshake on a mismatch. A mismatch
    that survives a successful reconnect is remembered for exactly that observation (channel list + bank page),
    so a permanent difference cannot cause a reconnect on every call, while any new change syncs again.
    Returns True when it reconnected."""
    b.bank_validator = lambda: _validate_bank(b)
    if not da_supported(b):
        return False
    try:
        chans = _da_channels(b)
    except ChannelListIncomplete:
        raise
    except CubaseError:
        return False  # resolution reads the list again and refuses if it still fails
    if not chans:  # no DirectAccess mixer (not even the input/output busses): nothing to compare with
        return False
    live = [_norm_title(c["title"]) for c in chans if c["type"] not in {"InputChannel", "OutputChannel"}]

    live_titles = [c["title"] for c in chans if c["type"] not in {"InputChannel", "OutputChannel"}]

    def matches() -> bool:
        return _bank_matches(b, live_titles)

    if matches():
        b._bank_unverified = False
        return False
    sig = (tuple(live), int(b.bank_offset or 0), tuple(_norm_title(c["name"]) for c in b.bank_channels()))
    if getattr(b, "_synced_sig", None) == sig:
        b._bank_unverified = True  # no reconnect loop, but the mapping stays unusable (see _resolve_track)
        return False
    b.connected = False
    b.connect()
    b._bank_unverified = not matches()
    b._synced_sig = (tuple(live), int(b.bank_offset or 0), tuple(_norm_title(c["name"]) for c in b.bank_channels()))
    return True


def _live_tracks(b: CubaseBridge) -> Optional[List[Dict[str, Any]]]:
    """Every track channel in Project order as Cubase reports it (DirectAccess), or None only when DirectAccess
    is not offered (or the mixer exposes no channel at all). A failed or incomplete request raises: a timeout
    is not a missing capability, so it never opens the fallback to the MIDI Remote mirrors."""
    if not da_supported(b):
        return None
    t = _mixer_tracks(b)  # raises on timeouts, errors and incomplete lists
    return t or None


def _live_titles(b: CubaseBridge) -> Optional[List[str]]:
    """Every track channel title in Project order (DirectAccess), or None when Cubase cannot list them at all."""
    t = _live_tracks(b)
    return [c.get("title") or "" for c in t] if t is not None else None


def _bank_matches(b: CubaseBridge, live: List[str]) -> bool:
    """Every slot of the mirrored bank page holds exactly the channel DirectAccess lists at that absolute index
    (Project order), and slots past the last track are empty. Compared slot by slot, so an empty or unreadable
    slot in the middle of the page cannot shift later tracks onto the wrong index."""
    got = {c["bank_slot"]: _norm_title(c["name"]) for c in b.bank_channels()}
    off = int(b.bank_offset or 0)
    for i in range(b.bank_size):
        want = _norm_title(live[off + i]) if off + i < len(live) else None
        if got.get(i) != want:
            return False
    return True


def _validate_bank(b: CubaseBridge) -> None:
    """Called after every bank movement (CubaseBridge.move_bank): the destination page must match the
    DirectAccess channel order before any track reference is turned into a bank slot. Without DirectAccess
    there is nothing to compare with (capability unavailable)."""
    live = _live_titles(b)
    if live is not None and not _bank_matches(b, live):
        b._bank_unverified = True
        raise CubaseError(f"after moving the MIDI Remote bank to offset {b.bank_offset}, its tracks do not match "
                          "the tracks Cubase reports there, so a bank slot could address the wrong channel; "
                          "nothing was changed. Call reconnect")


def _ambiguous(track: Any, names: List[str]) -> CubaseError:
    return CubaseError(f"track '{track}' is ambiguous: it matches {len(names)} tracks ({', '.join(repr(n) for n in names[:8])}). "
                       "Give the full, unique name or the track index (a number); nothing was changed")


def _resolve_track(b: CubaseBridge, track: Any) -> int:
    """Resolve a track reference to its absolute index. An int is an index. A string is a name: an exact
    (case- and whitespace-insensitive) match, else a unique partial match. Ambiguous references are refused
    (with the candidates) instead of picking the first one: an empty name, a name shared by several tracks, a
    partial name matching several tracks, or a digit string that is also a track's name. Names are checked
    against the whole project when DirectAccess lists it, and a track outside the mirrored bank page is found
    by paging the bank."""
    _sync_tracks(b)
    if getattr(b, "_bank_unverified", False):
        raise CubaseError("the MIDI Remote track bank does not match the tracks Cubase reports, even after a "
                          "reconnect, so a track index or name could address the wrong channel; nothing was changed. "
                          "Call reconnect, or check for tracks the bank cannot show")
    if isinstance(track, bool):
        raise CubaseError("track must be a name or an index")
    if isinstance(track, int):
        if track < 0:
            raise CubaseError("track index must be >= 0")
        live = _live_titles(b)
        if live is not None and track >= len(live):
            raise CubaseError(f"there is no track with index {track} (Cubase reports {len(live)} tracks)")
        return track
    raw = str(track if track is not None else "")
    key = _norm_title(raw)
    if not key:
        raise CubaseError("empty track name: give a track name or index")
    live = _live_titles(b)
    names = live if live is not None else [c["name"] for c in b.bank_channels()]
    exact = [n for n in names if _norm_title(n) == key]
    if key.lstrip("-").isdigit():
        if exact:
            raise CubaseError(f"'{raw.strip()}' is both a track index and the name of a track: pass the index as a "
                              "number, or rename the track; nothing was changed")
        if int(key) < 0:
            raise CubaseError("track index must be >= 0")
        return int(key)
    if len(exact) > 1:
        raise _ambiguous(track, exact)
    if not exact:
        partial = [n for n in names if key in _norm_title(n)]
        if len(partial) > 1:
            raise _ambiguous(track, partial)
        if not partial:
            raise CubaseError(f"no track named '{track}'")
        exact = partial
    want = _norm_title(exact[0])
    hit = [c for c in b.bank_channels() if _norm_title(c["name"]) == want]
    if len(hit) == 1:
        return hit[0]["index"]
    if live is not None and len(live) > b.bank_size:  # the track is on another bank page
        cur = int(b.bank_offset or 0) // b.bank_size
        for page in range((len(live) + b.bank_size - 1) // b.bank_size):
            if page == cur:
                continue
            if b.move_bank(page) != page:
                break
            hit = [c for c in b.bank_channels() if _norm_title(c["name"]) == want]
            if len(hit) == 1:
                return hit[0]["index"]
    raise CubaseError(f"track '{exact[0]}' exists in Cubase but was not found in the MIDI Remote bank "
                      "(call reconnect and try again)")


def _da_selected(b: CubaseBridge, name: str) -> Check:
    """Whether Cubase (DirectAccess) reports track ``name`` as THE selected channel: the channel behind
    DirectAccess root "selected" (the target of sel.* and of plug-in tools) must be that track, and, when the
    mixer reports Selected flags, its flag must be set. UNAVAILABLE only when DirectAccess is not offered (or
    lists no channel at all). Every failed request, incomplete or contradicting answer is REJECTED, so a
    transient error never opens the fallback to the selection mirror."""
    if not da_supported(b):
        return Check.UNAVAILABLE
    try:
        chans = _mixer_tracks(b)
    except CubaseError:
        return Check.REJECTED
    if not chans:
        return Check.UNAVAILABLE
    mine = [c for c in chans if _norm_title(c.get("title")) == _norm_title(name)]
    if len(mine) != 1 or mine[0].get("selected") is False:
        return Check.REJECTED
    try:
        root = da(b).tree(root="selected", depth=0, max_nodes=1, timeout=3).get("title")
    except CubaseError:
        return Check.REJECTED
    return Check.CONFIRMED if root and _norm_title(root) == _norm_title(name) else Check.REJECTED


def _checked_prefix(b: CubaseBridge, idx: int) -> str:
    """The bank prefix (chN) of absolute track ``idx``, verified: the bank is moved if needed (each move is
    validated slot by slot) and the slot must hold the track Cubase lists at ``idx``. Every tool that turns a
    track reference into a control (selected-channel or direct mixer writes) goes through here."""
    live = _live_titles(b)
    if live is not None and idx >= len(live):
        raise CubaseError(f"there is no track with index {idx} (Cubase reports {len(live)} tracks)")
    pre = b.track_prefix(idx)  # moves the bank if needed (validated after the move)
    if live is not None:
        if not _bank_matches(b, live):
            raise CubaseError("the MIDI Remote bank does not match the tracks Cubase reports; nothing was changed. "
                              "Call reconnect")
        if _norm_title(b.channel_title(pre)) != _norm_title(live[idx]):
            raise CubaseError(f"track {idx} is '{live[idx]}' in Cubase but the MIDI Remote bank shows "
                              f"'{b.channel_title(pre)}' there; nothing was changed. Call reconnect")
    return pre


def _track_control(b: CubaseBridge, track: Any) -> str:
    """Resolve a track reference to its verified bank prefix (see _checked_prefix)."""
    return _checked_prefix(b, _resolve_track(b, track))


def _select_index(b: CubaseBridge, idx: int, wait: float = 1.5) -> str:
    """Select track ``idx`` and confirm it really is the selected track before anything writes to sel.* or
    to DirectAccess root="selected". The bank slot must be the track DirectAccess lists at ``idx`` (the
    intended target keeps its identity through bank movement), and DirectAccess must then confirm the
    selection; only when DirectAccess is unavailable does the MIDI Remote selection mirror decide. Refuses
    tracks whose name is not unique (a name cannot prove which of them is selected). Raises CubaseError,
    with nothing written, when the selection cannot be confirmed."""
    pre = _checked_prefix(b, idx)
    slot_name = b.channel_title(pre)
    live = _live_titles(b)
    names = live if live is not None else [c["name"] for c in b.bank_channels()]
    dup = sum(1 for n in names if _norm_title(n) == _norm_title(slot_name))
    if dup > 1:
        raise CubaseError(f"{dup} tracks are named '{slot_name}': NeoCP cannot confirm which one is selected. "
                          "Rename them; nothing was changed")
    name = b.select_track(idx, require_echo=False)
    if not name or _norm_title(name) != _norm_title(slot_name):
        raise CubaseError(f"there is no track with index {idx}")
    deadline = time.monotonic() + wait
    state = _da_selected(b, name)
    while state is Check.REJECTED and time.monotonic() < deadline:
        time.sleep(0.15)
        state = _da_selected(b, name)
        if state is Check.UNAVAILABLE:  # an answer that turned into "unavailable" proves nothing: still rejected
            state = Check.REJECTED
    if state is Check.UNAVAILABLE:  # DirectAccess cannot list channels: the MIDI Remote mirror must confirm
        b.wait_for(lambda: _norm_title(b.channel_title("sel")) == _norm_title(name), max(0.0, deadline - time.monotonic()))
        if _norm_title(b.channel_title("sel")) == _norm_title(name):
            state = Check.CONFIRMED
    if state is not Check.CONFIRMED:
        raise CubaseError(f"could not confirm that track '{name}' is selected in Cubase; nothing was changed")
    return name


def _select(b: CubaseBridge, track: Any) -> Dict[str, Any]:
    idx = _resolve_track(b, track)
    name = _select_index(b, idx)
    return {"index": idx, "name": name}


def _require_exclusive(b: CubaseBridge, name: str, idx: int) -> None:
    """For commands that act on ALL selected tracks: make ``name`` the only selected track and confirm it
    through DirectAccess. Raises CubaseError (nothing done) when Cubase cannot list the selection or another
    selection remains."""
    if _live_titles(b) is None:
        raise CubaseError("Cubase does not report the track selection (DirectAccess), so NeoCP cannot make sure "
                          f"that only '{name}' is selected; nothing was changed")
    sel = _select_exclusive(b, name, idx)
    if [_norm_title(x) for x in sel] != [_norm_title(name)]:
        raise CubaseError(f"could not make '{name}' the only selected track (Cubase reports {sel}); nothing was changed")


def _select_exclusive(b: CubaseBridge, title: str, idx: int) -> List[str]:
    """Make `title` the only selected track, using Cubase's exclusive Select Track: Prev/Next commands rather
    than the MIDI Remote selection: those commands move from the Project window's focus track, which can
    differ from the track the MIDI Remote API selected (Remove Selected Tracks then removed both, and Render in
    Place rendered both). Steps towards the target by bank index (bank order = Project order), checking the
    real selection (DirectAccess) after every step. Returns the selection it ended on."""
    pos = {_norm_title(c["name"]): c["index"] for c in b.bank_channels()}
    direction, last, sel = "Select Track: Prev", None, []
    for _ in range(2 * len(_mixer_tracks(b)) + 10):
        sel = _selected_channels(b)
        if [_norm_title(x) for x in sel] == [_norm_title(title)]:
            break
        cur = pos.get(_norm_title(sel[0])) if len(sel) == 1 else None
        if cur is not None:
            direction = "Select Track: Next" if cur < idx else "Select Track: Prev"
        elif last is not None and sel == last:
            # A folder or another non-mixer track is selected and the last step did not move: we hit the end
            # of the list, so turn around.
            direction = "Select Track: Next" if direction.endswith("Prev") else "Select Track: Prev"
        last = sel
        b.command("Project", direction)
        time.sleep(0.4)
    return sel


def _wait_vanished(b: CubaseBridge, before: List[str], timeout: float = 4.0) -> List[str]:
    """Titles from before that are gone from the mixer, once the change has settled (empty on timeout)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.3)
        now = {_norm_title(c["title"]) for c in _mixer_tracks(b)}
        if any(_norm_title(t) not in now for t in before):
            time.sleep(0.5)
            now = {_norm_title(c["title"]) for c in _mixer_tracks(b)}
            return [t for t in before if _norm_title(t) not in now]
    return []


def _wait_restored(b: CubaseBridge, before: List[str], timeout: float = 4.0) -> bool:
    """True once every title from before is in the mixer again."""
    want = {_norm_title(t) for t in before}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.3)
        if want <= {_norm_title(c["title"]) for c in _mixer_tracks(b)}:
            return True
    return False


def _export_dir() -> Path:
    d = Path(os.environ.get("NEOCP_EXPORT_DIR", Path.home() / "Documents" / "NeoCP"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _bpm_or_none() -> Optional[float]:
    try:
        if current_bridge() is not None and current_bridge().connected:
            return float(current_bridge().transport.get("tempo") or 0) or None
    except Exception:  # noqa: BLE001
        pass
    return None


def _save_json(prefix: str, name: str, data: Any) -> str:
    """Save data as a new JSON file in the export folder: a unique name (never another save's file) written
    atomically."""
    from ..files import atomic_write_text, safe_part, unique_path
    path = unique_path(_export_dir(), f"{prefix}_{safe_part(name)}", ".json")
    atomic_write_text(path, json.dumps(_finite(data), ensure_ascii=False, indent=1, allow_nan=False))
    return str(path)


def _require_bars_format(b: CubaseBridge) -> None:
    """Edits and renders place the cursor and locators in bars: with another primary time format (Timecode,
    Seconds, Samples...) Cubase reads those positions wrongly and the tool waited for a timeout. Fail at once."""
    from ..clients.transport import _is_musical
    fmt = b.transport.get("cursor_format")
    if fmt and not _is_musical(fmt):
        raise CubaseError(f"Cubase's primary time format is '{fmt}', not Bars+Beats: NeoCP places cuts, the "
                          "cursor and the locators in bars. Switch the primary time display to Bars+Beats "
                          "(Transport panel or Project > Project Setup > Display Format) and call again; "
                          "nothing was changed")
