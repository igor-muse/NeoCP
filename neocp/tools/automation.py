"""Automation modes and writing automation."""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Tuple

from .. import config
from .. import validate as V
from ..bridge import CubaseBridge, CubaseError, _parse_number
from ..app import TrackRef, bridge, tool
from ..clients.directaccess import _resolve_plugin_param
from ..clients.mixer import _flag
from ..clients.transport import _locate_verified
from ..outcome import Cleanup, OperationError, forget_unconfirmed, unconfirmed_count
from .common import _checked_prefix, _require_exclusive, _resolve_track, _select, _select_index
from .transport import transport


_calib: Dict[tuple, List[tuple]] = {}


def _calibrate(b: CubaseBridge, key: str, kind: str, points: int = 36) -> List[tuple]:
    """Sweep a fader once to learn Cubase's normalized->dB curve. Cached per curve kind (volume / send) and
    Cubase version. Runs only when the transport is known to be stopped, the fader's value is known and the
    track's automation write is known (it is switched off for the sweep: a sweep with W on could be written as
    automation). Each point needs a display callback that came after its own write and settled
    (write_and_read_display with require_fresh; scripts without display counters cannot calibrate). The original
    value and the W state are put back and checked even when the sweep fails."""
    ck = (kind, (b.info.get("features") or {}).get("app_version") or b.info.get("app_version"))
    if ck in _calib:
        return _calib[ck]
    play, rec = _flag(b, "transport.play"), _flag(b, "transport.record")
    if play is None or rec is None or play or rec:
        raise CubaseError("calibration needs the transport known to be stopped; nothing was changed")
    pre = key.split(".", 1)[0]
    w_was = _flag(b, f"{pre}.awrite")
    orig = b.value(key)
    if w_was is None or orig is None:
        raise CubaseError(f"calibration needs the current value of {key} and the track's automation write state "
                          "(Cubase has not reported them yet); nothing was changed")
    if b.display_count(key) is None:
        raise CubaseError(f"calibration needs display counters for {key} (update the NeoCP MIDI Remote script); "
                          "nothing was changed")
    table = []
    rejected = 0
    failure: Optional[BaseException] = None
    since = unconfirmed_count()
    try:
        if w_was:
            b.set_flag(f"{pre}.awrite", False)
        for i in range(points + 1):
            try:  # the display read belongs to this write (fresh display callback after it)
                st = b.write_and_read_display(key, i / points, require_fresh=True)
            except CubaseError:
                rejected += 1
                continue
            v, x = _parse_number(st.get("display")), st.get("value")
            if v is not None and v != float("-inf") and x is not None:
                table.append((v, x))
            else:
                rejected += 1
    except BaseException as e:  # noqa: BLE001 - kept and reported after the restore
        failure = e
    finally:
        forget_unconfirmed(since)  # sweep points are judged below, not reported as unconfirmed writes
        cleanup = Cleanup()

        def put_back() -> None:
            st = b.set_and_wait(key, orig, timeout=1.0)
            if not st.get("confirmed"):
                st = b.set_and_wait(key, orig, timeout=1.5)
            if not st.get("confirmed"):
                raise CubaseError(f"could not put {key} back to {orig:.4f} (Cubase reports {st.get('value')}): "
                                  "check that fader")
        cleanup.run("fader", put_back)
        if w_was:
            cleanup.run("automation write", lambda: b.set_flag(f"{pre}.awrite", True))
    if failure is not None or cleanup.problems:
        msg = f"calibration of {key} failed" + (f": {failure}" if failure is not None else "")
        raise OperationError(msg, {"cleanup_problems": cleanup.problems} if cleanup.problems else {})
    table.sort()
    clean = []
    for v, x in table:  # keep strictly increasing
        if not clean or (v > clean[-1][0] and x > clean[-1][1]):
            clean.append((v, x))
    problem = _calibration_problem(clean, points)
    if problem:
        raise CubaseError(f"could not calibrate {key}: {problem} ({len(clean)} usable of {points + 1} points, "
                          f"{rejected} rejected); nothing was written")
    _calib[ck] = clean
    return clean


CALIB_MIN_SHARE = 0.85      # usable sweep points needed to trust the curve
CALIB_MAX_GAP = 3           # widest gap between usable points, in sweep steps
CALIB_MAX_ERR_DB = 1.0      # leave-one-out interpolation error allowed from -30 dB upwards


def _calibration_problem(clean: List[tuple], points: int) -> Optional[str]:
    """Why a sweep cannot be cached, or None: too few points, an end of the range missing, a gap, or a curve
    that linear interpolation does not follow (checked by predicting each point from its neighbours)."""
    if len(clean) < max(3, int(CALIB_MIN_SHARE * (points + 1))):
        return "too few readable points"
    step = 1.0 / points
    if clean[0][1] > CALIB_MAX_GAP * step or clean[-1][1] < 1.0 - CALIB_MAX_GAP * step:
        return "the ends of the fader range are not covered"
    if any(b[1] - a[1] > CALIB_MAX_GAP * step + 1e-9 for a, b in zip(clean, clean[1:])):
        return "a gap in the curve"
    for (v0, x0), (v1, x1), (v2, x2) in zip(clean, clean[1:], clean[2:]):
        if v1 < -30:
            continue
        guess = v0 + (v2 - v0) * (x1 - x0) / (x2 - x0)
        if abs(guess - v1) > CALIB_MAX_ERR_DB:
            return f"the curve is not smooth near {v1:.1f} dB"
    return None


def _db_to_norm(table: List[tuple], db: float) -> float:
    if db <= table[0][0]:
        return 0.0 if db < table[0][0] - 1 else table[0][1]
    for (d0, x0), (d1, x1) in zip(table, table[1:]):
        if d0 <= db <= d1:
            return x0 + (x1 - x0) * (db - d0) / (d1 - d0)
    return table[-1][1]


def _check_target_form(target: Any) -> None:
    """The parts of an automation target that need no Cubase: index ranges and the plug-in form (a raw
    control key can only be checked against Cubase)."""
    if not isinstance(target, str) or not target.strip():
        raise ValueError("target must be a non-empty string")
    t = target.strip().lower()
    for pat, hi, what in ((r"send\s*(\d+)", 7, "send slot"), (r"(?:qc|quick_control)\s*(\d+)", 7, "quick control index"),
                          (r"instrument[:\s]*(\d+)", 15, "instrument parameter index")):
        m = re.fullmatch(pat, t)
        if m and int(m.group(1)) > hi:
            raise ValueError(f"{what} must be 0..{hi}")
    if t.startswith("plugin:"):
        plug, _, param = target.split(":", 1)[1].partition("/")
        if not plug.strip() or not param.strip():
            raise ValueError("a plug-in target is plugin:<plug-in>/<parameter>")


# value domains of the targets (write_automation's docstring): Cubase's fader tops out at +6 dB and a send at
# +12 dB; dB values have no lower bound (anything at or below the bottom of the fader is -inf)
_DOMAINS = {"volume": (None, 6.0, "dB"), "send": (None, 12.0, "dB"), "pan": (-1.0, 1.0, ""),
            "mute": (0.0, 1.0, ""), "normalized": (0.0, 1.0, "")}


def _target_domain(target: str) -> Tuple[Optional[float], float, str]:
    t = target.strip().lower()
    if t == "volume":
        return _DOMAINS["volume"]
    if re.fullmatch(r"send\s*(\d+)", t):
        return _DOMAINS["send"]
    if t in ("pan", "mute"):
        return _DOMAINS[t]
    return _DOMAINS["normalized"]


def _check_values(target: str, crv: Any, length_beats: float, points: Optional[List[Dict[str, Any]]]) -> None:
    """Every value the automation would write lies in the target's domain: the explicit breakpoints and the
    generated curve, sampled 64 times per beat (finer than the real-time writer), before Cubase is contacted.
    Values are never clamped into range silently."""
    lo, hi, unit = _target_domain(target)
    rng = f"{'-inf' if lo is None else f'{lo:g}'}..{hi:g}{(' ' + unit) if unit else ''}"
    for p in points or []:
        v = V.finite("point value", (p or {}).get("value"))
        if (lo is not None and v < lo) or v > hi:
            raise ValueError(f"point value {v:g} is outside {target}'s range {rng}")
    n = int(min(200000, max(2, length_beats * 64 + 1)))
    for i in range(n):
        x = length_beats * i / (n - 1)
        try:
            v = float(crv(x))
        except (TypeError, ValueError):
            v = float("nan")
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError(f"the curve has no finite value at beat {x:g}")
        if (lo is not None and v < lo - 1e-9) or v > hi + 1e-9:
            raise ValueError(f"the curve reaches {v:g} at beat {x:g}, outside {target}'s range {rng}: "
                             "adjust start/end/center/depth")


def _automation_target(b: CubaseBridge, idx: int, target: str) -> Dict[str, Any]:
    t = target.strip().lower()
    pre = _checked_prefix(b, idx)
    m = re.fullmatch(r"send\s*(\d+)", t)
    if t == "volume":
        return {"kind": "slot", "key": f"{pre}.volume", "unit": "db", "cal": "volume"}
    if t == "pan":
        return {"kind": "slot", "key": f"{pre}.pan", "unit": "pan"}
    if t == "mute":
        return {"kind": "slot", "key": f"{pre}.mute", "unit": "toggle"}
    if m:  # 0-based like set_send / get_track_info
        key = f"{pre}.send{int(m.group(1))}.level"
        if not b.has(key):
            raise ValueError(f"send slot {m.group(1)} does not exist (0..{int(b.info.get('send_slots', 8)) - 1})")
        return {"kind": "slot", "key": key, "unit": "db", "cal": "send"}
    m = re.fullmatch(r"(qc|quick_control)\s*(\d+)", t)
    if m:
        _select_index(b, idx)
        key = f"sel.qc{int(m.group(2))}"
        if not b.has(key):
            raise ValueError("quick control index must be 0..7")
        return {"kind": "slot", "key": key, "unit": "normalized"}
    m = re.fullmatch(r"instrument[:\s]*(\d+)", t)
    if m:
        _select_index(b, idx)
        key = f"sel.inst.p{int(m.group(1))}"
        if not b.has(key):
            raise ValueError("instrument parameter index must be 0..15")
        return {"kind": "slot", "key": key, "unit": "normalized"}
    if t.startswith("plugin:"):
        plug, _, param = target.split(":", 1)[1].partition("/")
        _select_index(b, idx)
        obj, prm = _resolve_plugin_param(b, plug.strip(), param.strip())
        return {"kind": "da", "object_id": obj["id"], "tag": prm["tag"], "unit": "normalized",
                "label": f"{obj.get('title')} / {prm.get('title')}"}
    if b.has(target):
        return {"kind": "slot", "key": target, "unit": "normalized"}
    raise ValueError("target must be volume | pan | mute | sendN | qcN | instrument:N | plugin:<name>/<param> | raw control key")


@tool
def write_automation(track: TrackRef, target: str = "volume", start_bar: float = 1.0, bars: float = 4.0,
                     shape: Optional[str] = "ramp", points: Optional[List[Dict[str, Any]]] = None,
                     start: Optional[float] = None, end: Optional[float] = None, center: Optional[float] = None,
                     depth: Optional[float] = None, rate_beats: float = 1.0, waveform: str = "sine",
                     curve: str = "linear", steps: Optional[List[float]] = None, attack: float = 0.6,
                     resolution_hz: float = 40.0, preroll_beats: float = 4.0, dry_run: bool = False,
                     restore_touch_mode: bool = True, beats_per_bar: int = 4) -> Dict[str, Any]:
    """Write automation by performing it in real time (Auto-Latch), like moving a fader while Cubase plays.

    target: volume (dB, up to +6) | pan (-1..1) | mute (0/1) | sendN (dB up to +12, N = 0-based send slot) |
            qcN (0..1, N = 0-7) | instrument:N (0..1, N = 0-15) |
            plugin:<plug-in>/<parameter> (0..1, e.g. "plugin:Compressor/Threshold") | raw control key.
    Either points=[{"bar": 9, "value": -20}, {"bar": 13, "value": 0}] (or "beat" relative to start) or a shape:
      ramp (start->end, curve linear|exp|log|s), fade_in, fade_out, lfo (center, depth, rate_beats, waveform
      sine|triangle|square|saw), duck (sidechain pump: depth, rate_beats, attack=recovery fraction),
      swell (per rate_beats), steps (trance gate: steps=[...] per rate_beats), hold.
    Every value must lie in the target's range (checked before Cubase is contacted, never clamped).
    dry_run=True only returns a preview. The track is left in Read mode so you hear the result."""
    from .. import automation as AU
    V.finite("start_bar", start_bar, 1.0)
    V.positive("bars", bars, 1000.0)
    V.beats_per_bar(beats_per_bar)
    V.finite("rate_beats", rate_beats, 1.0 / 64, 64.0)
    V.finite("resolution_hz", resolution_hz, 1.0, 200.0)
    V.non_negative("preroll_beats", preroll_beats, 64.0)
    V.finite("attack", attack, 0.0, 1.0)
    _check_target_form(target)
    if points:
        crv = AU.points_curve(points, beats_per_bar, start_bar, curve)
    else:
        unit_hint = "db" if target.lower() in ("volume",) or target.lower().startswith("send") else (
            "pan" if target.lower() == "pan" else "normalized")
        crv = AU.shape_curve(shape or "ramp", bars * beats_per_bar, start, end, center, depth, rate_beats,
                             waveform, curve, steps, attack, unit_hint)
    length = bars * beats_per_bar
    _check_values(target, crv, length, points)
    preview = AU.sample(crv, length, max(0.25, length / 32))
    if dry_run:
        return {"target": target, "start_bar": start_bar, "bars": bars, "preview": preview}
    b = bridge()
    idx = _resolve_track(b, track)
    # transport first, before anything is changed (a cached calibration skips its own stopped check)
    play, rec = _flag(b, "transport.play"), _flag(b, "transport.record")
    if play is None or rec is None:
        raise CubaseError("Cubase has not reported its transport state; nothing was changed")
    if rec:
        raise CubaseError("Cubase is recording: stop it first; nothing was changed")
    if play:  # stopped and verified before any target that needs a selection is resolved
        transport.__wrapped__("stop")
        if not b.wait_for(lambda: _flag(b, "transport.play") is False, 2.0):
            raise CubaseError("Cubase did not report the transport stopped; nothing was written")
    tgt = _automation_target(b, idx, target)
    if tgt["unit"] == "db":
        table = _calibrate(b, tgt["key"], tgt["cal"])
        to_norm = lambda v: _db_to_norm(table, v)  # noqa: E731
    elif tgt["unit"] == "pan":
        to_norm = lambda v: (max(-1.0, min(1.0, v)) + 1) / 2  # noqa: E731
    elif tgt["unit"] == "toggle":
        to_norm = lambda v: 1.0 if v >= 0.5 else 0.0  # noqa: E731
    else:
        to_norm = lambda v: max(0.0, min(1.0, v))  # noqa: E731
    pre = _checked_prefix(b, idx)
    name = b.channel_title(pre)
    tempo_now = b.transport.get("tempo")
    if not tempo_now:
        raise CubaseError("Cubase has not reported the tempo yet; nothing was written")
    bpm = float(tempo_now)
    pre_beats = min(preroll_beats, (start_bar - 1) * beats_per_bar)
    sent = 0
    max_late = 0.0
    failure: Optional[BaseException] = None
    play_sent = False
    latency = config.record_latency_s()  # read and checked before the first change below
    b.command("Automation", "Automation Mode - Auto-Latch")
    first = to_norm(crv(0.0))
    try:
        b.set_flag(f"{pre}.awrite", True)
        _locate_verified(b, "cursor", start_bar - pre_beats / beats_per_bar, beats_per_bar=beats_per_bar)
        time.sleep(0.15)
        t0 = time.perf_counter() + latency  # beat 0 of the pre-roll = when play is sent (+ latency)
        play_sent = True
        b.set("transport.play", 1.0)
        # no value is streamed before Cubase reports playback: without it the writes would only move the control
        if not b.wait_for(lambda: bool(_flag(b, "transport.play")), 1.5):
            raise CubaseError("Cubase did not report playback; no automation was written")
        frame = 1.0 / max(5.0, min(100.0, resolution_hz if tgt["kind"] == "slot" else min(resolution_hz, 25.0)))
        last = None
        next_t = t0
        endv = to_norm(crv(length))
        with b.stream() as st:  # plug-in writes are fire-and-forget: the script answers only failures
            while True:
                if st.errors:  # stop at the first write Cubase refused: the lane would hold a wrong curve
                    raise CubaseError(f"Cubase refused a value write while recording automation: {st.errors[0]}")
                now = time.perf_counter()
                beat = (now - t0) * bpm / 60.0 - pre_beats
                if beat > length:
                    break
                if beat >= 0:
                    v = first if beat == 0 else to_norm(crv(beat))
                    if last is None or abs(v - last) >= 1.0 / 4000:
                        if tgt["kind"] == "slot":
                            b.set(tgt["key"], v)
                        else:
                            st.send("da_set_fast", root="selected", object_id=tgt["object_id"], tag=tgt["tag"], value=v)
                        last = v
                        sent += 1
                    max_late = max(max_late, now - next_t)
                next_t += frame
                sl = next_t - time.perf_counter()
                if sl > 0:
                    time.sleep(sl)
            # land exactly on the final value with a confirmed write. For plug-in parameters that request is also
            # the barrier: the script handles requests in order, so its reply comes after every failure reply
            # of the streamed writes.
            if tgt["kind"] == "slot":
                final = b.set_and_wait(tgt["key"], endv, timeout=1.0)
                final_ok, final_got = final["confirmed"], final["value"]
            else:
                got = b.request("da_set", root="selected", object_id=tgt["object_id"], tag=tgt["tag"], value=endv)
                st.barrier_passed()  # answered after every streamed write
                final_got = (got or {}).get("value")
                final_ok = final_got is not None and abs(float(final_got) - endv) <= 0.01
                if st.errors:
                    raise CubaseError(f"Cubase refused {len(st.errors)} of {st.sent} value writes while recording "
                                      f"automation: {st.errors[0]}")
        if not final_ok:
            raise CubaseError(f"Cubase did not confirm the final automation value {endv:.4f} (reads {final_got})")
        b.command("Automation", "Punch Out of Latch Automation")
        time.sleep(0.05)
    except BaseException as e:  # noqa: BLE001 - reported with the cleanup below
        failure = e
    finally:
        cleanup = Cleanup()

        def stop() -> None:
            b.press("transport.stop")
            if not b.wait_for(lambda: _flag(b, "transport.play") is False, 2.0):
                raise CubaseError("Cubase still reports playback after stop")
        if play_sent:
            cleanup.run("stop", stop)
        cleanup.run("automation write off", lambda: b.set_flag(f"{pre}.awrite", False))
        cleanup.run("automation read on", lambda: b.set_flag(f"{pre}.aread", True))
        if restore_touch_mode:
            cleanup.run("touch mode", lambda: b.command("Automation", "Automation Mode - Touch"))
    out = {"track": name, "target": tgt.get("label", target), "start_bar": start_bar, "bars": bars,
           "values_sent": sent, "max_late_ms": round(max_late * 1000, 1), "tempo": bpm,
           "automation_read_now": _flag(b, f"{pre}.aread"), "automation_write_now": _flag(b, f"{pre}.awrite"),
           "playing_now": _flag(b, "transport.play")}
    if cleanup.problems:
        out["problems"] = cleanup.problems
    if failure is not None:
        if not isinstance(failure, Exception):
            raise failure
        # keep what the failure itself carried (batch state, stream reconciliation...) next to the result
        cause = {k: v for k, v in (getattr(failure, "details", None) or {}).items() if k not in out}
        raise OperationError(f"write_automation failed: {failure}", {**out, **cause}) from failure
    out["preview"] = preview[:: max(1, len(preview) // 12)]
    out["note"] = ("Read is on and Write is off, as Cubase reports above. Undo with project_action('undo') or "
                   "clear_automation." if out["automation_read_now"] and out["automation_write_now"] is False
                   else "Check the track's automation Read/Write buttons: Cubase did not confirm the final state.")
    return out


@tool
def clear_automation(track: TrackRef, confirm: bool = False) -> Dict[str, Any]:
    """Delete ALL automation of a track (destructive: needs confirm=True)."""
    if not confirm:
        return {"error": "destructive: call again with confirm=True"}
    b = bridge()
    sel = _select(b, track)
    # the command clears every selected track: make sure the target is the only one
    _require_exclusive(b, sel["name"], sel["index"])
    b.command("Automation", "Delete Automation of Selected Tracks")
    return {"cleared": sel["name"]}


@tool
def set_automation_mode(mode: str = "touch") -> Dict[str, Any]:
    """Global automation mode: touch | latch (Auto-Latch) | cross_over | trim."""
    cmds = {"touch": "Automation Mode - Touch", "latch": "Automation Mode - Auto-Latch",
            "auto_latch": "Automation Mode - Auto-Latch", "cross_over": "Automation Mode - Cross-Over",
            "trim": "Automation Mode - Trim"}
    if mode not in cmds:
        raise ValueError(f"mode must be one of {', '.join(cmds)}")
    bridge().command("Automation", cmds[mode])
    return {"mode": mode}
