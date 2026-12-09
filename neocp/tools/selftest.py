"""End-to-end self test of the link."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .. import __version__
from ..bridge import CubaseError
from ..app import bridge, tool
from ..clients.directaccess import da
from ..outcome import Cleanup


@tool(diagnostic=True)
def run_selftest(write_tests: bool = True) -> Dict[str, Any]:
    """Check every NeoCP feature against the running Cubase and report what works on THIS setup:
    handshake, live events, tracks, tempo, NRPN and SysEx value writes, display strings, commands,
    DirectAccess, plug-in manager, notes port and audio devices. Write tests are reversible (each value is
    restored). If NRPN writes fail but SysEx works, the session switches to SysEx automatically."""
    results: List[Dict[str, Any]] = []

    def rec(name: str, ok: Optional[bool], detail: Any = "", fix: str = "") -> None:
        results.append({"test": name, "status": "ok" if ok else ("skip" if ok is None else "FAIL"),
                        "detail": detail, **({"fix": fix} if fix and not ok else {})})
    try:
        b = bridge()
    except CubaseError as e:
        return {"summary": "cannot reach Cubase", "results": [{"test": "connection", "status": "FAIL", "detail": str(e)}]}
    info = b.info
    feats = info.get("features", {})
    rec("handshake", True, f"script {info.get('script_version')} / server {__version__}, {len(b.keys)} controls")
    if info.get("script_version") != __version__:
        rec("script version", False, f"script {info.get('script_version')} != server {__version__}",
            "run neocp-install and press Reload Scripts in Cubase")
    rec("host", True, f"{feats.get('app')} {feats.get('app_version')}, sends={feats.get('send_slots')}, "
                      f"inserts={feats.get('insert_slots')}")
    rec("idle callbacks", bool(feats.get("idle")), "API 1.1+ idle loop" if feats.get("idle") else "Cubase 12 fallback mode")
    try:
        b.request("ping", timeout=2)
        rec("round trip", True, "ping ok")
    except CubaseError as e:
        rec("round trip", False, str(e))
    b.refresh()
    tracks = b.bank_channels()
    if not tracks:
        vols = [b.get(f"ch{i}.volume") for i in range(b.bank_size) if b.has(f"ch{i}.volume")]
        with_value = sum(1 for v in vols if v["value"] is not None)
        detail = (f"no track names received ({with_value} bank channels report a volume value)"
                  if with_value else "no tracks: the mixer bank is empty")
    else:
        detail = f"{len(tracks)} tracks: " + ", ".join(t["name"] for t in tracks[:8])
    rec("tracks mirrored", bool(tracks), detail,
        "open a project with audio/instrument/MIDI tracks; if it has tracks and this still fails, send this "
        "report (title callbacks not delivered)")
    tempo = b.transport.get("tempo")
    rec("tempo read", tempo is not None, tempo)
    rec("cursor read", b.transport.get("cursor") is not None, b.transport.get("cursor"),
        "the transport position callback did not fire: move the cursor once in Cubase")
    sel = b.channel_title("sel")
    rec("selected track", bool(sel), sel or "none", "click a track in Cubase's project window to select it")
    if write_tests:
        if tempo:
            try:
                b.request("tempo", bpm=float(tempo) + 1)
                okt = b.wait_for(lambda: abs((b.transport.get("tempo") or 0) - (float(tempo) + 1)) < 0.01, 1.5)
                b.request("tempo", bpm=float(tempo))
                rec("tempo write", okt, "set +1 BPM and restored")
            except CubaseError as e:
                rec("tempo write", False, str(e))
        key = f"ch{tracks[0]['bank_slot']}.pan" if tracks else None
        if key:
            orig = b.value(key) if b.value(key) is not None else 0.5
            target = 0.3 if orig > 0.5 else 0.7
            results_mode = {}
            for mode in ("nrpn", "sysex"):
                b.write_mode = mode
                b.set(key, target)
                results_mode[mode] = b.wait_for(lambda: b.value(key) is not None and abs(b.value(key) - target) < 0.01, 1.2)
                b.set(key, orig)
                b.wait_for(lambda: b.value(key) is not None and abs(b.value(key) - orig) < 0.01, 1.2)
            rec("value write (NRPN)", results_mode["nrpn"], f"pan of '{tracks[0]['name']}' moved and restored",
                "NRPN not reaching Cubase: NEOCP_WRITE_MODE=sysex")
            rec("value write (SysEx)", results_mode["sysex"], "setProcessValue path")
            b.write_mode = "nrpn" if results_mode["nrpn"] or not results_mode["sysex"] else "sysex"
            if b.write_mode == "sysex":
                rec("write mode", True, "switched this session to SysEx writes (set NEOCP_WRITE_MODE=sysex to persist)")
            disp = b.display(f"ch{tracks[0]['bank_slot']}.volume")
            rec("display strings", disp is not None, disp, "Cubase did not send display values")
        met = b.value("transport.metronome")
        if met is None:  # the original state is needed to put it back: never toggle blind
            rec("transport toggle", False, "Cubase has not reported the metronome state; not toggled")
        else:
            was_on = met > 0.5
            okm = False
            cleanup = Cleanup()
            try:
                okm = bool(b.set_flag("transport.metronome", not was_on).get("confirmed"))
            except CubaseError:
                okm = False
            finally:
                cleanup.run("metronome", lambda: b.set_flag("transport.metronome", was_on))
            rec("transport toggle", okm and not cleanup.problems,
                "metronome toggled and restored" if not cleanup.problems else "; ".join(cleanup.problems),
                "check the metronome state in Cubase" if cleanup.problems else "")
    try:
        r = b.request("can_perform", category="Edit", command="Undo")
        rec("commands bound", r.get("bound"), f"{len(b.command_ids)} commands; canPerform={r.get('can_perform')}")
    except CubaseError as e:
        rec("commands bound", False, str(e))
    if feats.get("direct_access"):
        try:
            t = da(b).tree(root="selected", depth=1, max_nodes=50, timeout=5)
            rec("DirectAccess", True, f"'{t.get('title')}' with {t.get('children')} child objects")
        except CubaseError as e:
            rec("DirectAccess", False, str(e), "select a track; needs Cubase 13.0.50+")
        try:
            sl = da(b).plugin_slots(root="selected", depth=4, timeout=10)["slots"]
            rec("plug-in manager", bool(sl), f"{len(sl)} plug-in slots on the selected track",
                "needs Cubase 15.0.20+ (load_instrument / load_effect)")
        except CubaseError as e:
            rec("plug-in manager", None, f"not available: {e}")
    else:
        rec("DirectAccess", None, "not available (Cubase < 13.0.50): plug-in parameter tools disabled")
    d = b.link.describe()
    rec("notes port", bool(d.get("notes")), d.get("notes") or "missing",
        "create the 'NeoCP Notes' port (loopMIDI on Windows) for record_notes_to_track / play_notes")
    try:
        from .. import capture
        devs = capture.list_input_devices()
        rec("audio capture", bool(devs), f"{len(devs)} inputs")
        try:
            chosen = capture.resolve_device(purpose="cubase")
            rec("input for listening to Cubase", True, f"{chosen['name']} ({chosen['source']})")
        except Exception as e:
            rec("input for listening to Cubase", None, str(e),
                "install BlackHole (macOS) / VoiceMeeter or VB-Cable (Windows), see docs section 6; "
                "listen_to_meters works without it")
    except Exception as e:
        rec("audio capture", False, str(e), "install PortAudio / sounddevice")
    from .. import config
    bad = config.check()
    rec("settings (NEOCP_* variables)", not bad, "; ".join(bad) or "valid")
    fails = [r["test"] for r in results if r["status"] == "FAIL"]
    return {"summary": "all good" if not fails else f"{len(fails)} problem(s): {', '.join(fails)}",
            "write_mode": b.write_mode, "results": results}
