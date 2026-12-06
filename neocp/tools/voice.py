"""Spoken-voice tools: report, before/after of the chain, levelling and delivery check."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..bridge import CubaseBridge, CubaseError, _parse_number
from ..app import TrackRef, bridge, tool
from ..clients.mixer import _flag
from .automation import write_automation
from .common import _bpm_or_none, _resolve_track, _save_json, _select
from .editing import MAX_EVENT_GAIN_DB, UNDO_NOTE, _apply_spots, _source_track, _spot_plan
from .render import render_range


def _render_for_analysis(track: Optional[TrackRef], start: float, end: float, unit: str, file_offset_s: float,
                         timeout: float) -> Dict[str, Any]:
    r = render_range.__wrapped__(start, end, unit=unit, track=track, file_offset_s=file_offset_s, analyze=False,
                                 timeout=timeout)
    if not r.get("file"):
        raise CubaseError(f"the render failed: {r}")
    return r


def _remove_render(r: Dict[str, Any], res: Dict[str, Any]) -> None:
    """remove_render=True: delete the '(R)' track this call's Render in Place just added (exactly one, never
    the source), through remove_tracks' checked path."""
    made = r.get("render_track")
    if not isinstance(made, str) or not made.strip().endswith("(R)") or made.strip() == str(r.get("track", "")).strip():
        res["render_removed"] = False
        res["render_note"] = f"not removed: the render track is unclear ({made!r})"
        return
    from .tracks import remove_tracks
    out = remove_tracks.__wrapped__([made], confirm=True)
    res["render_removed"] = made in (out.get("removed") or [])
    if not res["render_removed"]:
        res["render_note"] = f"could not remove '{made}': {out}"


def _voice_report(path: str, start_s: float, end_s: Optional[float], file_offset_s: float, max_events: int,
                  target_lufs: Optional[float]) -> Dict[str, Any]:
    from .. import voice as V
    return V.voice_report(path, start_s=start_s, end_s=end_s, file_offset_s=file_offset_s, bpm=_bpm_or_none(),
                          max_events=max_events, target_lufs=target_lufs)


@tool
def voice_report(path: Optional[str] = None, start: Optional[float] = None, end: Optional[float] = None,
                 track: Optional[TrackRef] = None, file_offset_s: float = 0.0, unit: str = "seconds",
                 max_events: int = 12, target_lufs: Optional[float] = None,
                 remove_render: bool = False) -> Dict[str, Any]:
    """Detailed spoken-voice report with time codes, for podcast / voice-over mixing.
    Source: an audio file (path; start/end in seconds of that file, whole file if omitted; hours-long files
    are fine, ~1 min per hour) or, without path, a Render in Place of `track` between start and end (like
    render_range: it adds a '(R)' track that is not deleted automatically).
    Covers: speech/pauses and long pauses, loudness (integrated, LRA, true peak) with podcast delivery checks
    (-16 LUFS stereo / -19 mono, <= -1 dBTP), sibilance (count, harsh ones, de-esser frequency), plosives,
    breaths (count, loudness against the voice), mouth/edit clicks in pauses and in speech, bumps and other
    noises between phrases, phrase loudness spread, jumps and short spikes, loudness per minute, timbre changes
    (mic distance/angle), noise floor, SNR, hum, rumble, hiss and noisier minutes, room reverberation (RT60
    estimate from phrase endings), clipping, DC offset,
    then recommendations. file_offset_s = project time minus file time (adds project time codes and bars).
    The full event list is saved as JSON (saved_to); the answer keeps the worst max_events of each kind.
    remove_render=True deletes the '(R)' track the render added once the file is analysed."""
    if path:
        src = os.path.expanduser(path)
        rep = _voice_report(src, float(start or 0.0), end, file_offset_s, max_events, target_lufs)
        name = Path(src).stem
    else:
        if start is None or end is None:
            raise ValueError("give path, or track with start and end")
        r = _render_for_analysis(track, start, end, unit, file_offset_s, timeout=max(120.0, (end - start) / 5))
        rep = _voice_report(r["file"], 0.0, None, 0.0, max_events, target_lufs)
        rep["rendered"] = {k: r.get(k) for k in ("track", "bars", "render_track", "note")}
        if remove_render:
            _remove_render(r, rep["rendered"])
        name = f"{r.get('track') or 'track'}_{start:g}-{end:g}"
    rep["saved_to"] = _save_json("voice_report", name, rep)
    rep.pop("all_events", None)
    return rep


def _insert_slots_with_plugins(b: CubaseBridge) -> List[int]:
    out = []
    for i in range(int(b.info.get("insert_slots", 16))):
        pre = f"sel.ins{i}"
        if (b.objects.get(pre) or {}).get("plugin", {}).get("name") and b.has(f"{pre}.bypass"):
            out.append(i)
    return out


@tool
def compare_chain(start: float, end: float, track: Optional[TrackRef] = None, file_offset_s: float = 0.0,
                  unit: str = "seconds", mode: str = "bypass", source_file: Optional[str] = None,
                  slots: Optional[List[int]] = None) -> Dict[str, Any]:
    """Before/after of the track's processing on one fragment: what the plug-in chain changes in loudness,
    sibilance, breaths, clicks, noise floor, dynamics and spectrum.
    mode='bypass': renders the fragment twice, with the insert plug-ins bypassed and with them active
      (slots = insert indexes 0-15 to bypass only some of them, e.g. one plug-in for an A/B). Bypass states are
      restored afterwards. Adds two '(R)' tracks (not deleted automatically).
    mode='file': 'before' is the raw recording (source_file, same times; file_offset_s as in render_range),
      'after' is one render. Adds one '(R)' track.
    Keep fragments short (10-60 s)."""
    from .. import voice as V
    b = bridge()
    if mode not in ("bypass", "file"):
        raise ValueError("mode must be bypass or file")
    if mode == "file" and not source_file:
        raise ValueError("mode='file' needs source_file (the raw recording)")
    res: Dict[str, Any] = {"mode": mode}
    if mode == "bypass":
        if track is not None:
            _select(b, track)
        name = b.channel_title("sel")
        targets = [int(s) for s in slots] if slots else _insert_slots_with_plugins(b)
        if not targets:
            raise CubaseError("no insert plug-ins on this track")
        before_state = {i: _flag(b, f"sel.ins{i}.bypass") for i in targets}
        res["bypassed_slots"] = [{"slot": i, "plugin": (b.objects.get(f"sel.ins{i}") or {}).get("plugin", {}).get("name")}
                                 for i in targets]
        try:
            for i in targets:
                b.set_and_wait(f"sel.ins{i}.bypass", 1.0)
            r0 = _render_for_analysis(name, start, end, unit, file_offset_s, timeout=120.0)
        finally:
            _select(b, name)
            for i, was in before_state.items():
                try:
                    b.set_and_wait(f"sel.ins{i}.bypass", 1.0 if was else 0.0)
                except CubaseError:
                    res.setdefault("warning", []).append(f"could not restore bypass of insert {i}")
        before_path = r0["file"]
        rb = V.voice_report(before_path, max_events=5)
        res["before_render_track"] = r0.get("render_track")
    else:
        name = None
        s0, e0 = (start, end) if unit == "seconds" else (None, None)
        if s0 is None:
            raise ValueError("mode='file' needs unit='seconds'")
        rb = V.voice_report(os.path.expanduser(source_file), start_s=s0, end_s=e0, max_events=5)
        before_path = source_file
    r1 = _render_for_analysis(name if name else track, start, end, unit, file_offset_s, timeout=120.0)
    ra = V.voice_report(r1["file"], max_events=5)
    res["after_render_track"] = r1.get("render_track")
    res["files"] = {"before": before_path, "after": r1["file"]}
    res["changes"] = V.compare_summaries(V.report_summary(rb), V.report_summary(ra))
    from .. import audio as A
    res["spectrum_after_minus_before_db"] = A.compare({"spectrum": A.spectrum(*A.load_file(r1["file"], 600))},
                                                      {"spectrum": A.spectrum(*A.load_file(before_path, 600)
                                                                              if mode == "bypass" else
                                                                              _slice(source_file, start, end))})
    res["remaining_recommendations"] = ra["recommendations"]
    res["note"] = ("Render in Place added " + ", ".join(x for x in (res.get("before_render_track"),
                                                                     res.get("after_render_track")) if x) +
                   "; remove them with remove_tracks after the user agrees")
    return res


def _slice(path: str, start_s: float, end_s: float):
    import soundfile as sf
    with sf.SoundFile(os.path.expanduser(path)) as f:
        sr = f.samplerate
        f.seek(int(max(0.0, start_s) * sr))
        return f.read(int((end_s - start_s) * sr), dtype="float32", always_2d=True), sr


@tool
def level_voice(track: TrackRef, start: float, end: float, source_file: Optional[str] = None,
                file_offset_s: float = 0.0, target_lufs: Optional[float] = None, max_gain_db: float = 6.0,
                min_change_db: float = 1.0, dry_run: bool = True, max_minutes: float = 15.0,
                beats_per_bar: int = 4, method: str = "automation", fade_ms: float = 10.0,
                max_spots: int = 150, ignore_stale: bool = False, remove_render: bool = False,
                fade_mode: str = "track", max_boost_db: Optional[float] = None) -> Dict[str, Any]:
    """Even out phrase loudness: every phrase is moved toward the median phrase loudness (or target_lufs), at
    most max_gain_db, changes under min_change_db are ignored.
    max_boost_db (default None = max_gain_db both ways): a phrase that needs a larger boost (judged per phrase on
    the exact need, before rounding and before neighbours are joined into one piece) is skipped: no cut, its
    level stays as it is. Such runs are listed in skipped_quiet (bars, start_s, end_s, duration_s,
    boost_needed_db, phrases) with skipped_quiet_count, also in a dry run; they are not written to the
    journal. A skipped run between two lowered pieces stays its own event at 0 dB, its joins crossfaded.
    Quiet phrases are often rustle, "uh" and mumbling, and a boost lifts the room noise with them.
    method='automation' (default): volume automation ("vocal riding"), written in real time (see below).
    method='event_gain': offline, no playback: each run of phrases that needs the same change is split out of
    the event (cuts in the middle of the pauses around it) and its event volume is changed in whole dB
    (Cubase's 1 dB steps, at most +6), joins crossfaded as in fix_spot (fade_mode='track', default: every join of
    the track gets Cubase's default crossfade in one command; 'exact': fade_ms crossfades per cut, slower).
    At most max_spots pieces; about 0.3 s each in Cubase ('exact': about 1 s). With source_file it is refused once time was moved on the track (Delete Time,
    shortened pauses: see edit_journal), since the file's times no longer match, unless ignore_stale; measure a
    render instead (no source_file). remove_render=True deletes the '(R)' track the render added.
    Phrases are measured in source_file (the raw recording; start/end in its seconds, file_offset_s = project
    minus file time) or, without it, in a Render in Place of the track (adds a '(R)' track).
    dry_run=True (default) only returns the plan. dry_run=False writes the automation in real time (Cubase
    plays the range in Auto-Latch, so it takes as long as the range: limited to max_minutes) relative to the
    current fader level; undo with Edit > Undo or by deleting the volume automation."""
    from .. import voice as V
    b = bridge()
    if end <= start:
        raise ValueError("end must be after start")
    if method not in ("automation", "event_gain"):
        raise ValueError("method must be automation or event_gain")
    if max_boost_db is not None and max_boost_db < 0:
        raise ValueError("max_boost_db must be 0 or more (None = max_gain_db)")
    from . import journal as J
    if source_file and not ignore_stale and isinstance(track, str):
        sh = [e for e in J.entries(track) if e.get("shifts_time")]
        if sh:
            raise ValueError(J.stale_error("the raw recording (source_file)", sh).replace(
                "make a new voice_report first", "measure a render of the track instead (leave source_file out)"))
    rendered = None
    if source_file:
        rep = V.voice_report(os.path.expanduser(source_file), start_s=start, end_s=end, hum_check=False)
        base_s = 0.0  # report times are file times
        origin = "source_file"
    else:
        r = _render_for_analysis(track, start, end, "seconds", file_offset_s, timeout=max(120.0, (end - start) / 5))
        rep = V.voice_report(r["file"], hum_check=False)
        base_s = start  # report times are seconds from the start of the render
        origin = f"render ({r.get('render_track')})"
        rendered = r
    plan = V.leveling_plan(rep, target_lufs=target_lufs, max_gain_db=max_gain_db, min_change_db=min_change_db,
                           max_boost_db=max_boost_db)
    bpm = float(b.transport.get("tempo") or 120.0)
    to_bar = lambda fs: 1 + (fs + file_offset_s) * bpm / 60.0 / beats_per_bar  # noqa: E731
    if "skipped_quiet" in plan:
        plan["skipped_quiet"] = _quiet_in_project(plan["skipped_quiet"], base_s, to_bar)
    cleanup: Dict[str, Any] = {}
    if rendered is not None and remove_render:
        _remove_render(rendered, cleanup)
    if method == "event_gain":
        out = _level_by_event_gain(b, track, rep, plan, origin, base_s, to_bar, target_lufs,
                                   min(max_gain_db, MAX_EVENT_GAIN_DB), min_change_db, dry_run, fade_ms,
                                   max_spots, beats_per_bar, fade_mode, max_boost_db)
        out.update(cleanup)
        return out
    idx = _resolve_track(b, track)
    pre = b.track_prefix(idx)
    fader = _parse_number(b.display(f"{pre}.volume") or "0")
    fader = 0.0 if fader is None else float(fader)
    pts = [{"bar": round(to_bar(base_s + p["t_s"]), 4), "value": round(fader + p["gain_db"], 2),
            "gain_db": p["gain_db"]} for p in plan["points"]]
    res: Dict[str, Any] = {"measured_in": origin, "fader_db": fader, **{k: v for k, v in plan.items() if k != "points"},
                           "points": pts[:400], "dry_run": dry_run, **cleanup}
    if dry_run or not pts:
        res["note"] = "plan only; call again with dry_run=False to write it" if pts else "nothing to level"
        return res
    if (end - start) / 60.0 > max_minutes:
        raise ValueError(f"the range is {(end - start) / 60:.1f} min; writing happens in real time, so it is limited "
                         f"to max_minutes={max_minutes:g} (raise it if that is intended)")
    start_bar = to_bar(start)
    bars = to_bar(end) - start_bar
    w = write_automation.__wrapped__(track, target="volume", start_bar=start_bar, bars=bars,
                                     points=[{"bar": p["bar"], "value": p["value"]} for p in pts],
                                     beats_per_bar=beats_per_bar)
    res["written"] = {k: w.get(k) for k in ("track", "target", "start_bar", "bars", "values_sent", "max_late_ms",
                                            "error") if k in w}
    return res


def _quiet_in_project(pieces: List[Dict[str, Any]], base_s: float, to_bar) -> List[Dict[str, Any]]:
    """Skipped quiet runs (report seconds) with bars and start/end in the same seconds as the spots."""
    return [{"bars": [round(to_bar(base_s + q["start_s"]), 4), round(to_bar(base_s + q["end_s"]), 4)],
             "start_s": round(base_s + q["start_s"], 3), "end_s": round(base_s + q["end_s"], 3),
             "duration_s": q["duration_s"], "boost_needed_db": q["boost_needed_db"], "phrases": q["phrases"]}
            for q in pieces]


def _level_by_event_gain(b: CubaseBridge, track: TrackRef, rep: Dict[str, Any], plan: Dict[str, Any], origin: str,
                         base_s: float, to_bar, target_lufs: Optional[float], max_gain_db: float,
                         min_change_db: float, dry_run: bool, fade_ms: float, max_spots: int,
                         beats_per_bar: int, fade_mode: str = "track",
                         max_boost_db: Optional[float] = None) -> Dict[str, Any]:
    from .. import voice as V
    phrases = rep["all_events"]["phrases"]
    skipped: List[int] = []
    tgt, gains = V.phrase_gains(phrases, target_lufs, max_gain_db, max(1.0, min_change_db), step_db=1.0,
                                max_boost_db=max_boost_db, skipped=skipped)
    spans = V.event_gain_spots(phrases, gains)
    spots = []
    for sp in spans:
        d = _spot_plan(to_bar(base_s + sp["start_s"]), to_bar(base_s + sp["end_s"]), "gain", sp["gain_db"])
        d["start_s"] = round(base_s + sp["start_s"], 3)
        d["phrases"] = sp["phrases"]
        spots.append(d)
    res: Dict[str, Any] = {"measured_in": origin, "method": "event_gain", "target_phrase_lufs": round(tgt, 1),
                           "phrases": len(phrases), "phrases_changed": sum(1 for g in gains if g),
                           "spread_before_db": plan.get("spread_before_db"), "spots": spots[:400],
                           "count": len(spots), "fade_ms": fade_ms, "fade_mode": fade_mode,
                           "dry_run": dry_run}
    if max_boost_db is not None:
        res["max_boost_db"] = max_boost_db
        res["skipped_quiet"] = _quiet_in_project(V.quiet_pieces(phrases, skipped, tgt), base_s, to_bar)
        res["skipped_quiet_count"] = len(res["skipped_quiet"])
    if dry_run or not spots:
        res["note"] = "plan only; call again with dry_run=False to apply" if spots else "nothing to level"
        return res
    if len(spots) > max_spots:
        raise ValueError(f"{len(spots)} pieces to change, more than max_spots={max_spots}: use a shorter range, "
                         "a larger min_change_db or raise max_spots")
    name, idx = _source_track(b, track)
    res["track"] = name
    res.update(_apply_spots(b, name, idx, spots, fade_ms, beats_per_bar, "level_voice", fade_mode))
    res["undo"] = UNDO_NOTE
    return res


@tool
def master_check(path: Optional[str] = None, track: Optional[TrackRef] = None, start: Optional[float] = None,
                 end: Optional[float] = None, file_offset_s: float = 0.0, target_lufs: Optional[float] = None,
                 timeout: Optional[float] = None, remove_render: bool = False) -> Dict[str, Any]:
    """Final delivery check of a whole episode against podcast targets (-16 LUFS stereo / -19 LUFS mono +-1,
    true peak <= -1 dBTP, LRA, noise floor, SNR, clipping, DC) plus the main voice problems still audible.
    Source: an exported file (path, preferred: what will be published) or a Render in Place of the processed
    track between start and end (seconds; a 1.5 h episode renders in a few minutes and adds a '(R)' track
    that is not deleted automatically; remove_render=True deletes it after the analysis)."""
    if path:
        src = os.path.expanduser(path)
        rep = _voice_report(src, 0.0, None, file_offset_s, 8, target_lufs)
    else:
        if start is None or end is None:
            raise ValueError("give path, or track with start and end")
        r = _render_for_analysis(track, start, end, "seconds", file_offset_s,
                                 timeout=timeout or max(180.0, (end - start) / 3))
        rep = _voice_report(r["file"], 0.0, None, 0.0, 8, target_lufs)
        rep["rendered"] = {k: r.get(k) for k in ("track", "render_track", "file", "note")}
        if remove_render:
            _remove_render(r, rep["rendered"])
    saved = _save_json("master_check", Path(rep["file"]).stem, rep)
    failed = [c for c in rep["delivery_checks"] if c["ok"] is False]
    return {"file": rep["file"], "duration": rep["range"]["duration"], "format": rep["format"],
            "ready": not failed, "failed_checks": failed, "delivery_checks": rep["delivery_checks"],
            "loudness": rep["loudness"], "noise": {k: rep["noise"].get(k) for k in ("floor_dbfs", "snr_db", "hum")},
            "clipping": rep["clipping"],
            "remaining_issues": {"harsh_sibilants": rep["sibilance"]["harsh_count"],
                                 "plosives": rep["plosives"]["count"], "loud_breaths": rep["breaths"]["loud_count"],
                                 "clicks": rep["clicks"]["in_pauses"] + rep["clicks"]["in_speech"],
                                 "level_jumps": rep["dynamics"]["jump_count"], "spikes": rep["dynamics"]["spike_count"]},
            "recommendations": rep["recommendations"], "rendered": rep.get("rendered"), "saved_to": saved}
