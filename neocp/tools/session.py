"""Connection, script reload and session overview tools."""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional

from .. import __version__
from ..bridge import CubaseBridge, CubaseError
from ..app import TrackRef, bridge, tool
from ..clients.mixer import _fader_db, _flag, _val
from .common import _channel_summary, _checked_prefix, _plugin, _resolve_track, _sends, _sync_tracks


@tool(diagnostic=True)
def connection_status() -> Dict[str, Any]:
    """Check the link to Cubase: MIDI ports, script version and protocol, API features (DirectAccess etc.),
    whether writes are allowed, and what became of a batch of edits whose outcome was unknown (asked again
    here; nothing is replayed)."""
    b = bridge(handshake=False)
    out: Dict[str, Any] = {"server_version": __version__, "write_mode": b.write_mode, "ports": b.link.describe()}
    ensured = True
    try:
        b.ensure()
    except CubaseError as e:
        out["error"] = str(e)
        ensured = False
    expected = _expected_build()
    if ensured and b.connected and b.compatible and (b.unknown is not None or not b.host_checked):
        b._verify_host()
    # "allowed" only for a session that answered just now, through a compatible script, with no batch of
    # unknown outcome: the same conditions the write guard checks
    writes = ("refused: not connected" if not b.connected
              else "refused: Cubase did not answer the health check (" + out["error"] + ")" if not ensured
              else "refused: Cubase is not answering (an earlier request timed out)" if not b.healthy
              else "refused: " + str(b.incompatible_reason) if not b.compatible
              else "refused: an earlier batch of edits has no known outcome" if b.unknown is not None
              else "refused: the script's batch state could not be verified" if not b.host_checked
              else "allowed")
    out.update({"connected": b.connected, "writes": writes, "script": b.info, "controls": len(b.keys),
                "commands_bound": len(b.command_ids),
                "script_up_to_date": (b.info or {}).get("script_build") == expected if expected else None,
                "last_event_s_ago": round(time.monotonic() - b.last_event_time, 2) if b.last_event_time else None})
    if b.unknown is not None:
        out["unknown_batch"] = {k: v for k, v in b.unknown.items() if k != "since"}
    if b.resolved:
        out["settled_batches"] = b.resolved
    return out


def _expected_build() -> Optional[str]:
    """Build hash of the MIDI Remote script shipped with this server (None if unknown)."""
    try:
        from ..install import SCRIPT
        m = re.search(r'var SCRIPT_BUILD = "([0-9a-f]+)"', SCRIPT.read_text(encoding="utf-8"))
        return m.group(1) if m else None
    except Exception:  # noqa: BLE001
        return None


# Settings > External Devices > MIDI Remote Scripts: the Reload Scripts button (circular arrows) of the
# Details panel, measured from the window's bottom-right corner in 96-dpi units (Cubase 16.0.5).
_SETTINGS_RELOAD_FROM_BR = (57, 87)


def _wait_new_boot(b: CubaseBridge, old_boot: Optional[str], timeout: float) -> Optional[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1.0)
        try:
            info = b.request("hello", timeout=2.0)
        except CubaseError:
            continue
        boot = info.get("boot_id")
        if boot and boot != old_boot:
            return boot
    return None


def _reload_via_settings(b: CubaseBridge, old_boot: Optional[str], timeout: float) -> Dict[str, Any]:
    """Open Settings > MIDI Remote Scripts with the 'MIDI Remote Manager' key command, press its Reload Scripts
    button and close Settings again. Windows only."""
    from .. import winui
    if not winui.IS_WINDOWS:
        return {"error": "the Settings route is only implemented on Windows"}
    if winui.find_host_window("Settings") is not None:
        return {"error": "the Settings window is already open; close it (or press Reload Scripts in it)"}
    b.command("Devices", "MIDI Remote Manager")
    hwnd = winui.wait_host_window("Settings", present=True, timeout=5.0)
    if hwnd is None:
        return {"error": "the 'MIDI Remote Manager' key command did not open Settings"}
    time.sleep(1.5)
    try:
        winui.click_from_bottom_right(hwnd, *_SETTINGS_RELOAD_FROM_BR)
    except RuntimeError as e:
        boot = None
        err = f"could not press Reload Scripts in Settings: {e}"
    else:
        boot = _wait_new_boot(b, old_boot, timeout)
        err = None if boot else "Reload Scripts in Settings was pressed but the script did not restart"
    if boot:
        try:  # the reload ended the old session: the key command that closes Settings needs the new one
            b.connect()
        except CubaseError:
            pass
    closed = False
    if winui.find_host_window("Settings") == hwnd:
        try:
            b.command("Devices", "MIDI Remote Manager")
            closed = winui.wait_host_window("Settings", present=False, timeout=3.0) is None
        except CubaseError:
            pass
    out: Dict[str, Any] = {"boot_id": boot, "settings_closed": closed}
    if err:
        out["error"] = err
    return out


@tool
def reload_bridge_script(install: bool = True, timeout: float = 45.0) -> Dict[str, Any]:
    """Update and reload the NeoCP MIDI Remote script without touching Cubase by hand: optionally copy the
    script shipped with this server into Cubase's MIDI Remote folder (install=True), reload MIDI Remote scripts
    and wait until the script reports a new boot id, then redo the handshake. up_to_date tells whether the
    loaded script is the one shipped with this server. A reload takes 10-20 s.
    Cubase runs the 'Scripting Tools: Reload Scripts' key command only while the lower zone's MIDI Remote tab
    has the keyboard focus, so on Windows the script opens Settings > MIDI Remote Scripts ('MIDI Remote
    Manager' key command), clicks its Reload Scripts button (the mouse pointer jumps there for a moment and
    comes back) and closes Settings. Elsewhere, or if that fails, the key command is tried."""
    b = bridge(handshake=False)
    if not b.connected:
        try:
            b.connect()
        except CubaseError:
            pass
    old_boot = (b.info or {}).get("boot_id")
    res: Dict[str, Any] = {"old_boot_id": old_boot}
    if install:
        from .. import install as I
        res["installed"] = I.reinstall_everywhere()
    new_boot = None
    with b.allow_old_script():  # the key commands that replace a script this server cannot otherwise drive
        via = _reload_via_settings(b, old_boot, timeout)
        if via.get("boot_id"):
            new_boot, res["method"] = via["boot_id"], "settings"
            if not via.get("settings_closed"):
                res["warning"] = "the Settings window may still be open: close it in Cubase"
        else:
            res["settings_route"] = via.get("error")
            b.command("MIDI Remote", "Scripting Tools: Reload Scripts")
            new_boot = _wait_new_boot(b, old_boot, min(timeout, 25.0))
            res["method"] = "key command"
    if not new_boot:
        raise CubaseError("the script did not report a reload. Settings route: "
                          f"{via.get('error') or 'no restart'}. The 'Scripting Tools: Reload Scripts' key command "
                          "only works while the lower zone's MIDI Remote tab has keyboard focus (click that tab, "
                          "then retry). By hand: Settings > External Devices > MIDI Remote Scripts > Reload Scripts "
                          "(circular arrows in the Details panel), close Settings, then call reconnect. The script "
                          "file is already copied when install=True")
    b.connected = False
    b.connect()
    expected = _expected_build()
    loaded = (b.info or {}).get("script_build")
    res.update({"reloaded": True, "boot_id": new_boot, "script_build": loaded, "expected_build": expected,
                "up_to_date": bool(expected) and loaded == expected})
    return res


@tool
def clear_time_check_block(confirm: bool = False) -> Dict[str, Any]:
    """Lift the block on time checks. When Cubase did not follow a time typed into the Seconds display in time,
    that input may still move the cursor at any moment, so NeoCP blocks every later time check (seconds-based
    edits, markers, verified render origins) for the rest of the session. Without confirm: shows the block.
    Call with confirm=True only after the user has confirmed that Cubase's cursor is idle (stopped transport,
    no pending dialog) or has restarted Cubase."""
    from ..clients import timeline as T
    pending = T.pending_inputs()
    if pending.get("since") is None:
        return {"blocked": False}
    if not confirm:
        return {"blocked": True, "pending_inputs": pending.get("inputs"), "requests": pending.get("open"),
                "why": T.BLOCKED_WHY,
                "next": "ask the user to check that Cubase is idle (or restart it), then call again with "
                        "confirm=True"}
    was = T.clear_pending_inputs()
    return {"blocked": False, "cleared_inputs": was.get("inputs")}


@tool
def reconnect() -> Dict[str, Any]:
    """Re-run the handshake (use after reloading the MIDI Remote script or restarting Cubase)."""
    b = bridge()
    b.connected = False
    return b.connect()


@tool
def get_session_info() -> Dict[str, Any]:
    """Overview of the project: tempo, transport, locators, selected track and all tracks with mixer state."""
    b = bridge()
    tr = b.transport
    return {
        "tempo_bpm": tr.get("tempo"),
        "playing": _flag(b, "transport.play"), "recording": _flag(b, "transport.record"),
        "cycle": _flag(b, "transport.cycle"), "metronome": _flag(b, "transport.metronome"),
        "cursor": tr.get("cursor"), "cursor_format": tr.get("cursor_format"),
        "cursor_secondary": tr.get("cursor2"), "left_locator": tr.get("left"), "right_locator": tr.get("right"),
        "selected_track": b.channel_title("sel"),
        "tracks": [_channel_summary(b, f"ch{c['bank_slot']}", c["index"]) for c in b.bank_channels()],
        "bank_offset": b.bank_offset, "bank_size": b.bank_size,
        "busses": [{"name": (b.objects.get(f"io{i}") or {}).get("title"), "volume": _val(b, f"io{i}.volume")}
                   for i in range(8) if (b.objects.get(f"io{i}") or {}).get("title")],
    }


@tool
def list_tracks(page: int = 0) -> Dict[str, Any]:
    """List tracks (name, index, color). Projects with more tracks than the bank size are paged."""
    b = bridge()
    if page == 0:
        _sync_tracks(b)
    if page * b.bank_size != b.bank_offset:
        b.ensure_track_in_bank(page * b.bank_size)
    return {"page": page, "bank_size": b.bank_size, "tracks": b.bank_channels()}


@tool
def get_track_info(track: TrackRef) -> Dict[str, Any]:
    """Mixer info for a track (index or name): volume, pan, mute, solo, arm, monitor, automation, sends."""
    b = bridge()
    idx = _resolve_track(b, track)
    pre = _checked_prefix(b, idx)
    d = _channel_summary(b, pre, idx)
    d["sends"] = _sends(b, pre)
    d["editor_open"] = _flag(b, f"{pre}.editor")
    d["instrument_open"] = _flag(b, f"{pre}.instrument")
    return d


@tool
def get_selected_track_info(include_parameters: bool = True) -> Dict[str, Any]:
    """Full channel strip of the selected track: inserts (plug-in names), sends, EQ, pre-filter,
    strip modules, instrument + its parameter bank, quick controls."""
    b = bridge()
    d = _channel_summary(b, "sel")
    d["sends"] = _sends(b, "sel")
    d["inserts"] = []
    for i in range(int(b.info.get("insert_slots", 16))):
        p = _plugin(b, f"sel.ins{i}")
        if p.get("plugin") or p.get("title"):
            d["inserts"].append({"slot": i, **p})
    d["instrument"] = _plugin(b, "sel.inst")
    if include_parameters and d["instrument"].get("plugin"):
        d["instrument"]["parameters"] = [
            {"index": i, **_val(b, f"sel.inst.p{i}")} for i in range(int(b.info.get("instrument_params", 16)))
            if b.has(f"sel.inst.p{i}") and b.get(f"sel.inst.p{i}")["value_title"]]
    d["strip"] = {m: _plugin(b, f"sel.strip.{m}") for m in ("gate", "comp", "tools", "sat", "limit")}
    d["eq"] = [{"band": n, "on": _flag(b, f"sel.eq{n}.on"), "gain": _val(b, f"sel.eq{n}.gain"),
                "freq": _val(b, f"sel.eq{n}.freq"), "q": _val(b, f"sel.eq{n}.q"), "type": _val(b, f"sel.eq{n}.type")}
               for n in range(1, 5)]
    d["pre_filter"] = {k: _val(b, f"sel.pre.{k}") for k in
                       ("bypass", "gain", "phase", "lcon", "lcfreq", "lcslope", "hcon", "hcfreq", "hcslope")}
    d["quick_controls"] = [{"index": i, **_val(b, f"sel.qc{i}")} for i in range(8) if b.has(f"sel.qc{i}")]
    return d


@tool
def review_project() -> Dict[str, Any]:
    """Instant project review from the live mirror (no audio needed): forgotten solos/mutes, armed tracks,
    hot or untouched faders, everything panned centre, unused sends, tempo left at default, empty tracks.
    Returns prioritised findings with the tool to fix each one."""
    b = bridge()
    b.refresh()
    tr = b.bank_channels()
    find: List[Dict[str, Any]] = []

    def add(level: str, msg: str, fix: str) -> None:
        find.append({"level": level, "finding": msg, "fix": fix})
    solos = [c["name"] for c in tr if _flag(b, f"ch{c['bank_slot']}.solo")]
    mutes = [c["name"] for c in tr if _flag(b, f"ch{c['bank_slot']}.mute")]
    armed = [c["name"] for c in tr if _flag(b, f"ch{c['bank_slot']}.rec")]
    vols = {c["name"]: _fader_db(b, f"ch{c['bank_slot']}.volume") for c in tr}
    pans = {c["name"]: b.value(f"ch{c['bank_slot']}.pan") for c in tr}
    if solos:
        add("high", f"Solo active on {solos}: the rest of the mix is silent.", "project_action('unsolo_all')")
    if armed:
        add("medium", f"Record-armed tracks {armed}: pressing record will overwrite takes.", "set_track_state(track, record_arm=False)")
    if mutes:
        add("info", f"Muted tracks {mutes}.", "set_track_state(track, mute=False) if not intended")
    hot = [n for n, v in vols.items() if v is not None and v > 3]
    if hot:
        add("medium", f"Faders above +3 dB on {hot}: gain-stage at the source instead.", "gain_stage_tracks()")
    known = [v for v in vols.values() if v is not None and v != float("-inf")]
    if len(known) >= 3 and max(known) - min(known) < 0.5:
        add("medium", "All faders at the same level: the mix is not balanced yet.", "gain_stage_tracks() then set_track_volume")
    pv = [v for v in pans.values() if v is not None]
    if len(pv) >= 4 and all(abs(v - 0.5) < 0.01 for v in pv):
        add("low", "Every track is panned centre: no stereo width.", "set_track_pan on guitars/keys/percussion")
    sends_used = sum(1 for c in tr for i in range(int(b.info.get("send_slots", 8)))
                     if _flag(b, f"ch{c['bank_slot']}.send{i}.on"))
    if tr and not sends_used:
        add("low", "No sends active: no shared reverb/delay space.", "create_track('fx') + load_effect('REVerence') + set_send")
    tempo = b.transport.get("tempo")
    if tempo is not None and abs(tempo - 120) < 0.01:
        add("info", "Tempo is still the default 120 BPM.", "set_tempo(bpm)")
    if not tr:
        add("high", "No tracks found in the mirrored bank.", "create_track / produce_song")
    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    find.sort(key=lambda f: order[f["level"]])
    return {"tracks": len(tr), "tempo": tempo, "findings": find or [{"level": "info", "finding": "Nothing obvious to fix.",
                                                                       "fix": "listen_to_cubase for an audio check"}]}
