"""Shared helpers for tools: mirror values, toggles, levels, track resolution and selection."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..bridge import CubaseBridge, CubaseError
from ..app import current_bridge
from ..clients.directaccess import _da_channels, _mixer_tracks, _norm_title, _selected_channels
from ..clients.mixer import _flag, _val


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
    added or removed: slots keep old names). Compares names with DirectAccess and redoes the handshake on a
    mismatch, once per distinct channel list so a permanent difference cannot cause a reconnect every call.
    Returns True when it reconnected."""
    try:
        chans = _da_channels(b)
    except CubaseError:
        return False
    if not chans:  # no DirectAccess mixer (not even the input/output busses): nothing to compare with
        return False
    live = [_norm_title(c["title"]) for c in chans if c["type"] not in {"InputChannel", "OutputChannel"}]
    bank = [_norm_title(c["name"]) for c in b.bank_channels()]
    if b.bank_offset == 0 and len(live) <= b.bank_size:
        ok = sorted(bank) == sorted(live)
    else:
        ok = set(bank) <= set(live)
    sig = tuple(sorted(live))
    if ok or getattr(b, "_synced_sig", None) == sig:
        return False
    b._synced_sig = sig
    b.connected = False
    b.connect()
    return True


def _resolve_track(b: CubaseBridge, track: Any) -> int:
    """Accept an index or a (case-insensitive) track name."""
    _sync_tracks(b)
    if isinstance(track, int) or (isinstance(track, str) and track.strip().lstrip("-").isdigit()):
        return int(track)
    name = str(track).strip().lower()
    for ch in b.bank_channels():
        if ch["name"].lower() == name:
            return ch["index"]
    for ch in b.bank_channels():
        if name in ch["name"].lower():
            return ch["index"]
    raise CubaseError(f"no track named '{track}'")


def _select(b: CubaseBridge, track: Any) -> Dict[str, Any]:
    idx = _resolve_track(b, track)
    name = b.select_track(idx)
    return {"index": idx, "name": name}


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
    deadline = time.time() + timeout
    while time.time() < deadline:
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
    deadline = time.time() + timeout
    while time.time() < deadline:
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
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name.strip()) or "item"
    path = _export_dir() / f"{prefix}_{safe}_{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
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
