"""Spoken-voice report on a synthetic recording whose defects are placed at known times."""
import numpy as np
import pytest

from neocp import voice as V

from voice_synth import make  # tests/ is on sys.path (rootdir conftest)


@pytest.fixture(scope="module")
def synth(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("voice") / "voice.wav")
    truth = make(path)
    return path, truth, V.voice_report(path, bpm=120, file_offset_s=-1)


def _near(found, expected, tol):
    return all(any(abs(f - e) <= tol for f in found) for e in expected)


def test_events_found_at_their_times(synth):
    _path, truth, r = synth
    ev = r["all_events"]
    assert r["speech"]["phrases"] == len(truth["phrases"])
    assert _near([e["t_s"] for e in ev["sibilance"]], truth["sib"], 0.15)
    assert len(ev["sibilance"]) == len(truth["sib"])
    assert _near([e["t_s"] for e in ev["plosives"]], truth["plo"], 0.1)
    assert len(ev["plosives"]) == len(truth["plo"])
    assert _near([e["t_s"] for e in ev["breaths"]], truth["breath"], 0.1)
    assert len(ev["breaths"]) == len(truth["breath"])
    clicks = [e["t_s"] for e in ev["clicks"] if e["where"] == "pause"]
    assert _near(clicks, truth["click"], 0.01) and len(clicks) == len(truth["click"])
    assert not [e for e in ev["clicks"] if e["where"] == "speech"]
    assert _near([e["t_s"] for e in ev["clipping"]], [truth["clip"]], 0.01)
    assert _near([j["t_s"] for j in ev["jumps"]], [truth["loud"]], 0.1)
    assert r["noise"]["hum"]["mains_hz"] == 50.0
    assert r["sibilance"]["dominant_hz"] in (6300, 8000)


def test_time_codes_and_checks(synth):
    _path, _truth, r = synth
    e = r["sibilance"]["worst"][0]
    assert e["tc"].startswith("00:00:") and "project_tc" in e
    assert e["bar"] == pytest.approx(1 + (e["t_s"] - 1) * 120 / 60 / 4, abs=1e-3)
    checks = {c["check"]: c["ok"] for c in r["delivery_checks"]}
    assert checks["clipping"] is False and checks["true peak"] is False
    assert r["format"]["dual_mono"] is True
    assert any("Sibilance" in x for x in r["recommendations"])


def test_loudness_matches_full_analysis(synth):
    from neocp import audio as A
    path, _truth, r = synth
    d, sr = A.load_file(path)
    assert r["loudness"]["integrated_lufs"] == pytest.approx(A.loudness(d, sr)["integrated_lufs"], abs=0.2)


def test_range_and_levelling(synth):
    path, truth, _r = synth
    part = V.voice_report(path, start_s=20.0, end_s=30.0, hum_check=False)
    assert all(20.0 <= e["t_s"] <= 30.0 for e in part["all_events"]["sibilance"])
    full = synth[2]
    plan = V.leveling_plan(full)
    loud = [p for p in plan["points"] if p["gain_db"] < 0]
    assert loud and abs(loud[0]["t_s"] - truth["loud"]) < 0.3
    assert plan["spread_after_db_estimate"] <= plan["spread_before_db"]


def test_summary_compare(synth):
    r = synth[2]
    s = V.report_summary(r)
    c = V.compare_summaries(s, {**s, "breaths": s["breaths"] - 2})
    assert c["breaths"]["change"] == -2


def test_timecode():
    assert V.timecode(3725.5) == "01:02:05.500"
    assert np.isclose(V._Timeline(10, -1, 120, 4).mark(1.0)["bar"], 1 + 10 * 2 / 4)


def test_event_gain_spans(synth):
    path, truth, rep = synth
    phrases = rep["all_events"]["phrases"]
    tgt, gains = V.phrase_gains(phrases, None, 6.0, 1.0, step_db=1.0)
    assert all(g == int(g) for g in gains)
    spans = V.event_gain_spots(phrases, gains)
    loud = [s for s in spans if s["gain_db"] < 0]
    assert loud and loud[0]["start_s"] < truth["loud"] < loud[0]["end_s"]
    # cuts fall in pauses: never inside a phrase
    for s in spans:
        for p in phrases:
            assert not (p["t_s"] < s["start_s"] < p["end_s"]) and not (p["t_s"] < s["end_s"] < p["end_s"])


def test_room_decay_tracks_reverb(tmp_path):
    import soundfile as sf
    dry = str(tmp_path / "dry.wav")
    make(dry)
    x, sr = sf.read(dry, dtype="float32")
    m = x[:, 0]
    rng = np.random.default_rng(3)
    got = {}
    for rt in (0.3, 0.8):
        n = int(sr * rt * 1.5)
        t = np.arange(n) / sr
        ir = rng.standard_normal(n) * 10 ** (-3 * t / rt)
        ir[0] = 1
        N = len(m) + n
        y = np.fft.irfft(np.fft.rfft(m, N) * np.fft.rfft(ir, N), N)[:len(m)]
        y = 0.7 * m + 0.3 * y / np.max(np.abs(y)) * np.max(np.abs(m))
        p = str(tmp_path / f"rev{rt}.wav")
        sf.write(p, y.astype(np.float32), sr)
        got[rt] = V.voice_report(p, hum_check=False)["room"]["rt60_estimate_s"]
    assert got[0.3] == pytest.approx(0.3, rel=0.35) and got[0.8] == pytest.approx(0.8, rel=0.35)
    dry_room = V.voice_report(dry, hum_check=False)["room"]
    assert dry_room["rt60_estimate_s"] is None and dry_room["endings_too_fast"] > 0


def _phr(levels):
    return [{"t_s": 2.0 * i, "end_s": 2.0 * i + 1.5, "lufs": lv} for i, lv in enumerate(levels)]


def test_max_boost_skips_quiet_phrases():
    # median -20: phrase 1 needs +3.04 (skipped although it rounds to 3), phrase 2 needs +8, phrase 4 is cut
    ph = _phr([-20.0, -23.04, -28.0, -20.0, -13.0, -20.0, -22.0])
    _, base = V.phrase_gains(ph, None, 6.0, 1.0, step_db=1.0)
    _, same = V.phrase_gains(ph, None, 6.0, 1.0, step_db=1.0, max_boost_db=None)
    assert same == base and base[2] == 6.0  # without max_boost_db: the old plan
    skipped = []
    _, g = V.phrase_gains(ph, None, 6.0, 1.0, step_db=1.0, max_boost_db=3, skipped=skipped)
    assert skipped == [1, 2] and g[1] == 0 and g[2] == 0
    assert g[4] == -6.0 and g[6] == 2.0  # cuts still up to max_gain_db, small boosts kept
    assert all(x <= 3 for x in g)
    q = V.quiet_pieces(ph, skipped, -20.0)
    assert len(q) == 1 and q[0]["phrases"] == 2 and q[0]["boost_needed_db"] == 8.0
    assert q[0]["start_s"] == 1.75 and q[0]["end_s"] == 5.75 and q[0]["duration_s"] == 4.0
    # skipped phrases do not drag a neighbour into a piece: no spot covers them
    spans = V.event_gain_spots(ph, g)
    assert all(not (s["start_s"] < 4.0 < s["end_s"]) for s in spans)
    plan = V.leveling_plan({"all_events": {"phrases": ph}}, max_boost_db=3)
    assert plan["skipped_quiet_count"] == 1 and all(p["gain_db"] <= 3 for p in plan["points"])
    assert "skipped_quiet" not in V.leveling_plan({"all_events": {"phrases": ph}})
