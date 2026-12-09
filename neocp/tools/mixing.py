"""Spectrograms, structure analysis and automatic mix passes."""
from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional

try:  # mcp 2.x
    from mcp.server.mcpserver import Image
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import Image

from ..bridge import CubaseBridge, CubaseError
from ..outcome import OperationError
from .. import validate as V
from ..app import TrackRef, _ok, bridge, current_bridge, tool
from ..clients.mixer import _fader_db, _set_level
from ..clients.transport import _locate
from .common import _checked_prefix, _resolve_track
from .listening import _check_span, _last_listen, _span_in_bars, listen_to_cubase
from .strip import set_eq_band


def _source_audio(path: Optional[str]):
    """Audio of a file, or of the last listen."""
    from .. import audio as A
    if path:
        d, sr = A.load_file(os.path.expanduser(path), 900)
        return d, sr, None, 1.0, path
    if "audio" not in _last_listen:
        raise ValueError("no usable capture: nothing heard yet, or the last capture failed or was silent "
                         "(an older one is never reused): give a path or call listen_to_cubase")
    L = _last_listen
    return L["audio"], L["sr"], L.get("bpm"), L.get("start_bar", 1.0), f"{L['report'].get('source')} [{L.get('id')}]"


def _trust_problems(rep: Dict[str, Any]) -> List[str]:
    """Why a capture may not be acted on (empty: it may). Every condition must have been established by
    Cubase; one that could not be established counts as a problem."""
    cap = rep.get("capture") or {}
    why = []
    if not cap:
        why.append("the capture has no device record")
    elif not cap.get("reliable", True):
        why.append(f"the audio device dropped samples ({cap.get('overflows')} blocks; close other audio programs "
                   "or raise the buffer size)")
    elif not cap.get("verified", False):
        why.append("the capture did not come from a verified Cubase output")
    ch = rep.get("capture_checks") or {}
    if not ch.get("positioned"):
        why.append("the cursor position was not confirmed")
    if not ch.get("playing"):
        why.append("playback was not confirmed")
    if ch.get("cycle_off") is not True:
        why.append("cycle was on or its state is unknown (playback could repeat another section)")
    if ch.get("played_through") is not True:
        why.append("playback through the whole section was not confirmed"
                   + (f" ({ch['playback_problem']})" if ch.get("playback_problem") else ""))
    if not ch.get("section_bounds"):
        why.append("the requested section could not be placed in the recording with enough certainty"
                   + (f" ({ch['section_problem']})" if ch.get("section_problem") else ""))
    if ch.get("solo_confirmed") is False:
        why.append("the solo of the measured track was not confirmed")
    if ch.get("solo_confirmed") is not None and ch.get("solo_identity") is not True:
        why.append("Cubase did not report the measured track's own channel as soloed (its identity is not confirmed)")
    if ch.get("other_solos") is None:
        why.append("the solo state of the project's tracks could not be read for every track")
    elif ch.get("other_solos"):
        why.append(f"other tracks are soloed ({', '.join(ch['other_solos'])})")
    if ch.get("cleanup_problems"):
        why.append("restoring after the capture reported problems")
    return why


def _trusted(rep: Dict[str, Any]) -> Dict[str, Any]:
    """A capture a mix change may act on (see _trust_problems); raises otherwise, before anything changes."""
    why = _trust_problems(rep)
    if why:
        raise CubaseError("the capture is not a confirmed recording of the intended section: " + "; ".join(why)
                          + "; nothing was changed",
                          {"capture_checks": rep.get("capture_checks"), "capture": rep.get("capture")})
    return rep


@tool
def show_spectrogram(path: Optional[str] = None, fmin: float = 30.0, fmax: float = 16000.0,
                     dynamic_range_db: float = 80.0) -> list:
    """SEE the sound: returns a spectrogram image (log frequency, bar grid) of an audio file or of the last
    listen_to_cubase / listen capture, plus a legend. Great for spotting masking, resonances, muddy lows,
    missing highs, clipping bursts, arrangement density and section changes."""
    from .. import audio as A
    audio, sr, bpm, start_bar, src = _source_audio(path)
    png, legend = A.spectrogram_png(audio, sr, fmin=fmin, fmax=fmax, dyn_db=dynamic_range_db, bpm=bpm,
                                    start_bar=start_bar)
    legend["source"] = src
    return [Image(data=png, format="png"), _ok(legend)]


@tool
def analyze_song_structure(path: Optional[str] = None, start_bar: float = 1.0, bars: Optional[float] = None,
                           bpm: Optional[float] = None, mark_in_project: bool = False,
                           beats_per_bar: int = 4) -> Dict[str, Any]:
    """Detect the song form (intro / verse / chorus / bridge / outro, repeats labelled A, B, C...) with bar
    numbers. Source: an audio file, the last capture, or (bars given) LISTEN to that many bars of the project.
    mark_in_project inserts a Cubase marker at the start of every section."""
    from .. import audio as A
    if bars:
        listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness"])
        audio, sr, bpm_l, start_bar, src = _source_audio(None)
    else:
        audio, sr, bpm_l, sb, src = _source_audio(path)
        if not path:
            start_bar = sb
    bpm = bpm or bpm_l
    if bpm is None and current_bridge() and current_bridge().connected and not path:
        bpm = current_bridge().transport.get("tempo")
    res = A.song_structure(audio, sr, bpm, beats_per_bar, start_bar)
    res["source"] = src
    res.pop("novelty", None)
    if mark_in_project:
        b = bridge()
        for sec in res["sections"]:
            _locate(b, "cursor", sec["start_bar"], beats_per_bar=beats_per_bar)
            time.sleep(0.08)
            b.command("Marker", "Insert Marker")
            time.sleep(0.08)
        res["markers_inserted"] = len(res["sections"])
        res["note"] = "The MIDI Remote API cannot name markers; names are listed here (rename them in the Marker window)."
    return res


def _nudge_fader(b: CubaseBridge, key: str, delta_db: float, max_db: float = 6.0) -> Dict[str, Any]:
    cur = _fader_db(b, key)
    if cur is None or cur == float("-inf"):
        return {"skipped": "fader at -inf or unreadable"}
    target = max(-60.0, min(max_db, cur + delta_db))
    r = _set_level(b, key, target, None)
    return {"from_db": cur, "to_db": _fader_db(b, key), "requested_db": round(target, 2), "display": r.get("display")}


@tool
def gain_stage_tracks(target_lufs: float = -20.0, tracks: Optional[List[TrackRef]] = None, start_bar: float = 1.0,
                      bars: float = 4.0, tolerance_lu: float = 1.0, apply: bool = True) -> Dict[str, Any]:
    """Listen to each track SOLO over a section, measure its loudness (LUFS) and move its fader so every track
    sits near target_lufs (classic gain staging; then balance by ear). apply=False only reports. A failure
    stops the pass; the faders already moved are listed in the error (tracks_done)."""
    V.finite("target_lufs", target_lufs, -70.0, 0.0)
    V.non_negative("tolerance_lu", tolerance_lu, 20.0)
    _check_span(start_bar, bars, None, None, 4)
    b = bridge()
    idxs = [_resolve_track(b, t) for t in tracks] if tracks else [c["index"] for c in b.bank_channels()]
    out = []
    for idx in idxs:
        try:
            pre = _checked_prefix(b, idx)
            name = b.channel_title(pre)
            rep = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness"], solo_track=idx)
            why = _trust_problems(rep)
            row: Dict[str, Any] = {"track": name}
            if rep.get("error") and not (rep.get("silence") and not why):
                # a failed capture, or silence that a confirmed solo playback does not explain, is not a result
                raise CubaseError(rep["error"] + (f" (capture not confirmed: {'; '.join(why)})" if why else ""),
                                  {"capture_checks": rep.get("capture_checks")})
            if apply:
                _trusted(rep)
            elif why:
                row["capture_not_confirmed"] = why  # a report only: no fader is moved from it
            lufs = (rep.get("loudness") or {}).get("integrated_lufs")
            row["measured_lufs"] = lufs
            if rep.get("silence") or lufs is None or lufs <= -69:
                row["skipped"] = "silent in this section (confirmed solo playback)" if not why else \
                    "silent in this section"
            else:
                delta = target_lufs - lufs
                row["delta_db"] = round(delta, 2)
                if apply and abs(delta) > tolerance_lu:
                    row["fader"] = _nudge_fader(b, f"{pre}.volume", delta)
        except Exception as e:
            raise OperationError(f"gain staging stopped at track index {idx}: {e}",
                                 {"tracks_done": out, **(getattr(e, "details", None) or {})}) from e
        out.append(row)
    return {"target_lufs": target_lufs, "section": [start_bar, start_bar + bars], "tracks": out}


@tool
def fix_resonances(track: TrackRef, start_bar: float = 1.0, bars: float = 4.0, max_cuts: int = 2,
                   threshold_db: float = 8.0, max_cut_db: float = 6.0, q: float = 6.0, apply: bool = True,
                   verify: bool = True, start_s: Optional[float] = None,
                   seconds: Optional[float] = None) -> Dict[str, Any]:
    """Listen to a track solo, find narrow resonances, cut them with the channel EQ (bands 2 and 3, peak
    filters), then listen again to verify. Cut depth = min(max_cut_db, excess/2). The section is start_bar/bars
    or start_s/seconds (project seconds)."""
    max_cuts = V.integer("max_cuts", max_cuts, 1, 2)
    V.positive("q", q, 100.0)
    V.non_negative("max_cut_db", max_cut_db, 24.0)
    V.non_negative("threshold_db", threshold_db, 60.0)
    _check_span(start_bar, bars, start_s, seconds, 4)
    b = bridge()
    start_bar, bars = _span_in_bars(b, start_bar, bars, start_s, seconds)
    idx = _resolve_track(b, track)
    before = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["spectrum", "loudness"], solo_track=idx)
    if "error" in before:
        return before
    if apply:
        _trusted(before)
    res = [r for r in before["spectrum"]["resonances"] if r["excess_db"] >= threshold_db][:max_cuts]
    applied: List[Dict[str, Any]] = []
    if apply:
        for band, r in zip((2, 3), res):
            cut = -min(max_cut_db, r["excess_db"] / 2)
            try:
                eq = set_eq_band.__wrapped__(band, track=idx, on=True, gain_db=round(cut, 1), freq_hz=r["freq_hz"], q=q)
            except Exception as e:
                # the cuts made before this one stay in the project: the error lists them
                raise OperationError(f"fix_resonances stopped at EQ band {band}: {e}",
                                     {"eq_cuts_applied": applied, "failed_band": band,
                                      **(getattr(e, "details", None) or {})}) from e
            if isinstance(eq, dict) and eq.get("error"):
                raise OperationError(f"fix_resonances stopped at EQ band {band}: {eq['error']}",
                                     {"eq_cuts_applied": applied, "failed_band": band, "eq": eq})
            applied.append({"band": band, "freq_hz": r["freq_hz"], "note": r["note"], "gain_db": round(cut, 1), "eq": eq})
    result: Dict[str, Any] = {"track": b.channel_title(_checked_prefix(b, idx)), "resonances_found": res,
                              "eq_cuts": applied}
    if verify and applied:
        # optional: the cuts are made whatever happens here, so a failed check is reported, never raised. Two
        # separate outcomes: the measurement (verify: done | unreliable | unavailable) and whether Cubase was
        # put back afterwards (cubase_restored, with the solo/cycle/stop steps that failed)
        try:
            after = listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["spectrum", "loudness"],
                                                 solo_track=idx)
        except Exception as e:  # noqa: BLE001 - see above
            after = {"error": str(e), "error_type": type(e).__name__, **(getattr(e, "details", None) or {})}
        restore = after.get("cleanup_problems") or (after.get("capture_checks") or {}).get("cleanup_problems") or []
        result["cubase_restored"] = not restore
        if restore:
            result["restore_problems"] = restore
        problems = [] if after.get("error") else _trust_problems(after)
        if after.get("error"):
            result["verify"] = "unavailable"
            result["warning"] = f"the EQ cuts were made but the check after them failed: {after['error']}"
            result["verify_details"] = {k: v for k, v in after.items() if k != "error"}
        elif problems:
            # the same criteria as for acting on a capture: an unconfirmed one measures nothing
            result["verify"] = "unreliable"
            result["warning"] = ("the EQ cuts were made but the check after them is not a confirmed capture: "
                                 + "; ".join(problems))
            result["verify_details"] = {"problems": problems, "capture_checks": after.get("capture_checks"),
                                        "capture": after.get("capture")}
        else:
            result["verify"] = "done"
            result["resonances_after"] = (after.get("spectrum") or {}).get("resonances")
            result["loudness_before_after"] = [(before.get("loudness") or {}).get("integrated_lufs"),
                                               (after.get("loudness") or {}).get("integrated_lufs")]
        if restore:
            result["warning"] = ((result.get("warning") + ". ") if result.get("warning") else "") + (
                "Cubase was not fully put back after the check: " + "; ".join(map(str, restore))
                + " (check solo and cycle)")
    if not res:
        result["note"] = f"no resonance above {threshold_db} dB"
    return result


def _output_bus_prefix(b: CubaseBridge, bus: Optional[str]) -> str:
    cands = [(f"io{i}", (b.objects.get(f"io{i}") or {}).get("title")) for i in range(8)]
    cands = [(p, n) for p, n in cands if n]
    if bus:
        for p, n in cands:
            if bus.lower() in n.lower():
                return p
        raise CubaseError(f"no bus named '{bus}' (busses: {[n for _, n in cands]})")
    for p, n in cands:
        if "stereo out" in n.lower() or "main" in n.lower() or "out" in n.lower():
            return p
    if cands:
        return cands[-1][0]
    raise CubaseError("no output bus visible")


@tool
def match_loudness(target_lufs: float = -14.0, start_bar: float = 1.0, bars: float = 8.0, bus: Optional[str] = None,
                   max_passes: int = 3, tolerance_lu: float = 0.5, max_gain_db: float = 6.0,
                   start_s: Optional[float] = None, seconds: Optional[float] = None) -> Dict[str, Any]:
    """Listen to the mix and move the output bus fader until the integrated loudness reaches target_lufs
    (e.g. -14 streaming, -16 podcasts/Apple, -9 club). Warns when true peak exceeds -1 dBTP (add a limiter).
    The section is start_bar/bars or start_s/seconds (project seconds)."""
    max_passes = V.count("max_passes", max_passes, 10)
    V.non_negative("tolerance_lu", tolerance_lu, 10.0)
    V.non_negative("max_gain_db", max_gain_db, 24.0)
    V.finite("target_lufs", target_lufs, -70.0, 0.0)
    _check_span(start_bar, bars, start_s, seconds, 4)
    b = bridge()
    start_bar, bars = _span_in_bars(b, start_bar, bars, start_s, seconds)
    pre = _output_bus_prefix(b, bus)
    passes: List[Dict[str, Any]] = []
    for _ in range(max_passes):
        try:
            rep = _trusted(listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars, analyses=["loudness"]))
            if rep.get("error"):  # e.g. silence captured: not a measurement
                raise CubaseError(rep["error"])
            L = rep.get("loudness") or {}
            lufs = L.get("integrated_lufs")
            if lufs is None:
                raise CubaseError("the mix loudness could not be measured (silence or below the gate)")
            row = {"lufs": lufs, "true_peak_dbtp": L.get("true_peak_dbtp"), "fader_db": _fader_db(b, f"{pre}.volume")}
            passes.append(row)
            if abs(target_lufs - lufs) <= tolerance_lu:
                break
            row["adjust"] = _nudge_fader(b, f"{pre}.volume", target_lufs - lufs, max_db=max_gain_db)
        except Exception as e:
            raise OperationError(f"match_loudness stopped: {e}", {"passes_done": passes,
                                                                   **(getattr(e, "details", None) or {})}) from e
    last = passes[-1]
    out = {"bus": (b.objects.get(pre) or {}).get("title"), "target_lufs": target_lufs, "passes": passes}
    if last.get("true_peak_dbtp") is not None and last["true_peak_dbtp"] > -1:
        out["warning"] = "true peak above -1 dBTP: insert a limiter (ceiling -1 dB) on the output bus before raising loudness"
    return out


@tool
def auto_mix_pass(start_bar: float = 1.0, bars: float = 8.0, track_target_lufs: float = -20.0,
                  master_target_lufs: float = -14.0, fix_resonances_on: Optional[List[TrackRef]] = None,
                  do_gain_staging: bool = True, do_master: bool = True) -> Dict[str, Any]:
    """Closed-loop mix assistant: (1) listen to the mix; (2) gain-stage every track solo; (3) notch resonances
    on chosen tracks; (4) bring the master to target loudness; (5) listen again and report before/after with
    remaining suggestions. Every change is a normal Cubase edit (undo with project_action('undo') per step).
    A stage that fails stops the pass: the error names it and lists the stages already done (their changes stay)."""
    V.finite("track_target_lufs", track_target_lufs, -70.0, 0.0)
    V.finite("master_target_lufs", master_target_lufs, -70.0, 0.0)
    _check_span(start_bar, bars, None, None, 4)
    steps: Dict[str, Any] = {}

    def stage(name: str, fn: Any) -> Any:
        try:
            r = fn()
        except Exception as e:
            raise OperationError(f"auto_mix_pass stopped at '{name}': {e}",
                                 {"stages_done": steps, **(getattr(e, "details", None) or {})}) from e
        for x in (r if isinstance(r, list) else [r]):
            if isinstance(x, dict) and x.get("error"):
                raise OperationError(f"auto_mix_pass stopped at '{name}': {x['error']}",
                                     {"stages_done": steps, "failed_stage": x})
        return r
    before = stage("before", lambda: listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars))
    steps["before"] = {k: before.get(k) for k in ("loudness", "stereo", "suggestions")}
    if do_gain_staging:
        steps["gain_staging"] = stage("gain_staging", lambda: gain_stage_tracks.__wrapped__(
            track_target_lufs, None, start_bar, min(bars, 4.0)))
    if fix_resonances_on:
        done: List[Any] = []
        steps["resonances"] = done  # filled one track at a time: a failure keeps the earlier tracks' results
        for t in fix_resonances_on:
            done.append(stage(f"resonances ({t})", lambda t=t: fix_resonances.__wrapped__(
                t, start_bar, min(bars, 4.0), verify=False)))
    if do_master:
        steps["master"] = stage("master", lambda: match_loudness.__wrapped__(master_target_lufs, start_bar, bars))
    after = stage("after", lambda: listen_to_cubase.__wrapped__(start_bar=start_bar, bars=bars))
    steps["after"] = {k: after.get(k) for k in ("loudness", "stereo", "spectrum", "suggestions")}
    return steps
