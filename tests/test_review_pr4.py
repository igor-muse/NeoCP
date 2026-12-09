"""Review PR 4 (validation): bounded generators, argument checks with zero side effects, audio capture
selection and integrity, the shared loudness meter against EBU reference cases, settings, ports, release."""
import json
import math
import time

import numpy as np
import pytest

from neocp import server as S

SR = 48000


def call(fn, *a, **kw):
    return json.loads(fn(*a, **kw))


def _sent(link, monkeypatch):
    """Record every write the bridge sends to Cubase from now on."""
    out = []
    for name in ("send_sysex", "send_cc"):
        orig = getattr(link, name)
        monkeypatch.setattr(link, name, lambda *a, _o=orig, _n=name: (out.append(_n), _o(*a))[1])
    return out


# ----------------------------------------------------------------------------- M-23: bounded generators

@pytest.mark.parametrize("rate", [0, -0.25, 1e-9, float("nan"), float("inf"), "x"])
def test_arpeggio_bad_rate_fails_fast(rate):
    from neocp import music as M
    t = time.monotonic()
    with pytest.raises(ValueError):
        M.arpeggio(["Am"], rate=rate)
    assert time.monotonic() - t < 0.5


def test_arpeggio_tool_rejects_rate_without_running():
    for rate in (0, -1):
        out = call(S.generate_arpeggio, ["Am", "F"], rate=rate)
        assert "rate" in out["error"]


@pytest.mark.parametrize("kw", [dict(chords=[]), dict(chords="Am"), dict(chords=["Am"] * 2000),
                                dict(chords=["Am"], beats_per_chord=0), dict(chords=["Am"], octaves=0),
                                dict(chords=["Am"], octaves=50), dict(chords=["Am"], gate=0),
                                dict(chords=["Am"], pattern="sideways"), dict(chords=["Am"], velocity=0)])
def test_arpeggio_limits(kw):
    from neocp import music as M
    with pytest.raises(ValueError):
        M.arpeggio(**kw)


def test_frange_is_finite_and_exact():
    from neocp.music import _frange
    assert _frange(0, 1, 0.25) == [0, 0.25, 0.5, 0.75]
    assert _frange(0, 0, 0.25) == []
    for step in (0, -1, float("nan")):
        with pytest.raises(ValueError):
            _frange(0, 4, step)
    with pytest.raises(ValueError):
        _frange(0, 1e9, 0.25)  # too many points: refused before any is produced


@pytest.mark.parametrize("fn,kw", [("drum_pattern", dict(bars=0)), ("drum_pattern", dict(bars=10**6)),
                                   ("drum_pattern", dict(swing=2)), ("melody", dict(bars=0)),
                                   ("melody", dict(density=float("nan"))), ("bassline", dict(chords=[])),
                                   ("chord_progression", dict(chords=["C"], beats_per_chord=-4))])
def test_other_generators_reject_bad_sizes(fn, kw):
    from neocp import music as M
    with pytest.raises(ValueError):
        getattr(M, fn)(**kw)


@pytest.mark.parametrize("note", [{"pitch": 200}, {"pitch": 60.5}, {"pitch": 60, "start": -1},
                                  {"pitch": 60, "duration": 0}, {"pitch": 60, "velocity": 0},
                                  {"pitch": 60, "channel": 16}, {"pitch": 60, "start": float("inf")}])
def test_note_lists_are_validated(note):
    from neocp import music as M
    with pytest.raises(ValueError):
        M.normalize_notes([note])


def test_transforms_validate():
    from neocp import music as M
    n = M.normalize_notes([{"pitch": 60, "start": 1}])
    for f, a in ((M.quantize, (0,)), (M.stretch, (0,)), (M.shift, (-2,)), (M.strum, (0.1, "sideways"))):
        with pytest.raises(ValueError):
            f(n, *a)


# ----------------------------------------------------------------------------- m-08 / m-15: zero side effects

def test_command_count_rejected_without_running(mock_bridge, monkeypatch):
    sent = _sent(mock_bridge.link, monkeypatch)
    for times in (0, -1, 1000, 1.5):
        out = call(S.execute_command, "Edit", "Undo", times=times)
        assert "times" in out["error"], out
    assert sent == []


def test_track_count_rejected_without_running(mock_bridge, monkeypatch):
    sent = _sent(mock_bridge.link, monkeypatch)
    for count in (0, -3, 100):
        assert "count" in call(S.create_track, "audio_mono", count=count)["error"]
    assert sent == []


@pytest.mark.parametrize("kw", [dict(start=-5, end=2), dict(start=3, end=2), dict(start=1, end=2, fade_ms=-1),
                                dict(start=1, end=2, beats_per_bar=0), dict(start=0, end=1, unit="bars")])
def test_edit_range_rejects_bad_ranges_before_cubase(mock_bridge, monkeypatch, kw):
    sent = _sent(mock_bridge.link, monkeypatch)
    out = call(S.edit_range, operation="split", track="Bass", dry_run=False, **kw)
    assert out.get("error"), out
    assert sent == []


def test_negative_keep_cannot_extend_a_cut_into_speech():
    from neocp.tools.editing import plan_pause_cuts
    ph = [{"t_s": 0.0, "end_s": 1.0}, {"t_s": 4.0, "end_s": 5.0}]
    assert plan_pause_cuts(ph, 2.0, 0.8)[0]["cut_from_s"] == 1.4
    for keep, mn in ((-1.0, 2.0), (3.0, 2.0)):
        with pytest.raises(ValueError):
            plan_pause_cuts(ph, mn, keep)


def test_shorten_pauses_checks_arguments_first(tmp_path):
    out = call(S.shorten_pauses, report=str(tmp_path / "missing.json"), keep_s=-0.5)
    assert "keep_s" in out["error"]


def test_notes_tools_check_channel_and_tempo(mock_bridge, monkeypatch):
    sent = _sent(mock_bridge.link, monkeypatch)
    notes = [{"pitch": 60, "start": 0, "duration": 1}]
    assert "channel" in call(S.record_notes_to_track, "Keys", notes, channel=16)["error"]
    assert "speed" in call(S.record_notes_to_track, "Keys", notes, speed=0)["error"]
    assert "start_bar" in call(S.record_notes_to_track, "Keys", notes, start_bar=-2)["error"]
    assert "bpm" in call(S.play_notes, notes, bpm=0)["error"]
    assert sent == []


def test_invalid_setting_stops_recording_before_any_change(mock_bridge, monkeypatch):
    sent = _sent(mock_bridge.link, monkeypatch)
    monkeypatch.setenv("NEOCP_RECORD_LATENCY_MS", "soon")
    out = call(S.record_notes_to_track, "Keys", [{"pitch": 60, "start": 0, "duration": 1}])
    assert "NEOCP_RECORD_LATENCY_MS" in out["error"]
    assert sent == []


# ----------------------------------------------------------------------------- m-06: non-finite values

def test_protocol_refuses_non_finite_numbers():
    from neocp import protocol as P
    with pytest.raises(ValueError, match="non-finite"):
        P.encode(P.TYPE_REQUEST, 1, {"value": float("nan")})
    assert P.encode(P.TYPE_REQUEST, 1, {"value": 0.5})


def test_saved_reports_are_strict_json():
    from pathlib import Path
    from neocp.tools.common import _save_json
    p = Path(_save_json("report", "t", {"x": float("nan"), "y": [1.0, float("-inf")]}))
    txt = p.read_text(encoding="utf-8")
    assert "NaN" not in txt and "Infinity" not in txt and json.loads(txt) == {"x": None, "y": [1.0, None]}


# ----------------------------------------------------------------------------- M-30 / m-14 / m-16: capture

DEVS = [{"id": 0, "name": "Microphone (USB Audio)", "channels": 1, "api": "MME", "default_samplerate": 48000,
         "looks_like_loopback": False},
        {"id": 1, "name": "CABLE Output (VB-Audio Virtual Cable)", "channels": 2, "api": "MME",
         "default_samplerate": 48000, "looks_like_loopback": True},
        {"id": 2, "name": "CABLE Output (VB-Audio Virtual Cable)", "channels": 2, "api": "WASAPI",
         "default_samplerate": 48000, "looks_like_loopback": True}]


def test_cubase_capture_never_falls_back_to_the_microphone(monkeypatch):
    from neocp import capture
    monkeypatch.delenv("NEOCP_LISTEN_DEVICE", raising=False)
    monkeypatch.setattr(capture, "list_input_devices", lambda: DEVS[:1])
    with pytest.raises(RuntimeError, match="no loopback"):
        capture.resolve_device(purpose="cubase")
    assert capture.resolve_device(purpose="input")["source"] == "system_default"  # humming: fine


def test_loopback_choice_must_be_unambiguous(monkeypatch):
    from neocp import capture
    monkeypatch.delenv("NEOCP_LISTEN_DEVICE", raising=False)
    other = {"id": 3, "name": "Voicemeeter Out B1 (VB-Audio Voicemeeter VAIO)", "channels": 2, "api": "MME",
             "default_samplerate": 48000, "looks_like_loopback": True}
    monkeypatch.setattr(capture, "list_input_devices", lambda: DEVS + [other])
    with pytest.raises(RuntimeError, match="several loopback"):
        capture.resolve_device(purpose="cubase")
    with pytest.raises(RuntimeError, match="matches 3"):
        capture.resolve_device("Out")  # VB-Cable and Voicemeeter are different inputs
    monkeypatch.setattr(capture, "list_input_devices", lambda: DEVS)
    d = capture.resolve_device("2")
    assert d["id"] == 2 and d["source"] == "argument" and d["verified"]
    monkeypatch.setattr(capture, "list_input_devices", lambda: DEVS[:2])
    d = capture.resolve_device(purpose="cubase")
    assert d["id"] == 1 and d["source"] == "loopback_name"


def test_one_input_under_several_host_apis_is_one_device(monkeypatch):
    """Windows lists each input once per host API (MME truncating the name); the same sound reaches all of
    them, so a name matching only those is not ambiguous: the WASAPI entry (best timestamps) is opened."""
    from neocp import capture
    vm = [{"id": 15, "name": "Voicemeeter Out B1 (VB-Audio Vo", "api": "MME"},
          {"id": 46, "name": "Voicemeeter Out B1 (VB-Audio Voicemeeter VAIO)", "api": "Windows DirectSound"},
          {"id": 89, "name": "Voicemeeter Out B1 (VB-Audio Voicemeeter VAIO)", "api": "Windows WASAPI"},
          {"id": 90, "name": "Voicemeeter Out B2 (VB-Audio Voicemeeter VAIO)", "api": "Windows WASAPI"}]
    vm = [{"channels": 2, "default_samplerate": 48000, "looks_like_loopback": True, **d} for d in vm]
    monkeypatch.setattr(capture, "list_input_devices", lambda: vm)
    monkeypatch.setenv("NEOCP_LISTEN_DEVICE", "Voicemeeter Out B1")
    d = capture.resolve_device(purpose="cubase")
    assert d["id"] == 89 and d["api"] == "Windows WASAPI" and d["source"] == "NEOCP_LISTEN_DEVICE"
    with pytest.raises(RuntimeError, match="matches 4"):
        capture.resolve_device("Voicemeeter Out B")  # B1 and B2 are different inputs
    monkeypatch.delenv("NEOCP_LISTEN_DEVICE")
    with pytest.raises(RuntimeError, match="several loopback"):
        capture.resolve_device(purpose="cubase")
    monkeypatch.setattr(capture, "list_input_devices", lambda: DEVS)  # one VB-Cable under two APIs
    d = capture.resolve_device(purpose="cubase")
    assert d["id"] == 1 and d["source"] == "loopback_name"  # MME ranks before an unlisted API name


def test_configured_device_unplugged_is_an_error(monkeypatch):
    from neocp import capture
    monkeypatch.setattr(capture, "list_input_devices", lambda: DEVS[:1])
    monkeypatch.setenv("NEOCP_LISTEN_DEVICE", "CABLE Output")
    with pytest.raises(RuntimeError, match="no input device matching"):
        capture.resolve_device(purpose="cubase")


def test_recorder_counts_overflows():
    from neocp import capture

    class St:
        input_overflow = True

        def __bool__(self):
            return True
    r = capture.Recorder.__new__(capture.Recorder)
    import threading
    r._lock, r._chunks, r.overflows, r.status_flags = threading.Lock(), [], 0, []
    r._first, r._started_at = None, None
    r.device = {"id": 1, "name": "x", "api": "MME", "source": "argument", "verified": True}
    r._cb(np.zeros((4, 2), np.float32), 4, None, None)
    assert r.describe()["reliable"]
    r._cb(np.zeros((4, 2), np.float32), 4, None, St())
    d = r.describe()
    assert d["overflows"] == 1 and d["status_flags"] == ["input_overflow"] and not d["reliable"]


class _Rec:
    signal = None
    reliable = True

    def __init__(self, *a, **k):
        pass

    def start(self):
        return self

    def close(self):
        pass

    @property
    def device_name(self):
        return "BlackHole 2ch"

    def describe(self):
        return {"id": 3, "name": "BlackHole 2ch", "api": "Core Audio", "source": "loopback_name", "verified": True,
                "overflows": 0 if _Rec.reliable else 2, "status_flags": [] if _Rec.reliable else ["input_overflow"],
                "reliable": _Rec.reliable}

    def stop(self):
        x = _Rec.signal
        return np.stack([x, x], 1).astype(np.float32), SR


def _tone(secs, amp=0.2, f=440):
    t = np.arange(int(SR * secs)) / SR
    return amp * np.sin(2 * np.pi * f * t)


def test_mix_change_refused_on_a_capture_with_dropped_samples(mock_bridge, monkeypatch):
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal, _Rec.reliable = _tone(2), False
    before = mock_bridge.value("ch1.volume")
    try:
        out = call(S.gain_stage_tracks, target_lufs=-30, tracks=["Bass"], bars=1)
        assert "dropped samples" in out["error"] and out["capture"]["overflows"] == 2
        assert mock_bridge.value("ch1.volume") == before
        # an analysis only reports it
        rep = call(S.listen_to_cubase, bars=1)
        assert "dropped samples" in rep["warning"] and rep["capture"]["reliable"] is False
    finally:
        _Rec.reliable = True


def test_failed_capture_never_leaves_an_older_one_in_place(mock_bridge, monkeypatch, tmp_path):
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    first = call(S.listen_to_cubase, bars=1)
    assert first["capture_id"]
    assert "source" in call(S.analyze_song_structure, bpm=120)
    _Rec.signal = np.zeros(SR * 2)  # the next capture is silent
    assert "silence" in call(S.listen_to_cubase, bars=1)["error"]
    out = call(S.analyze_song_structure, bpm=120)
    assert "no usable capture" in out["error"]
    ref = tmp_path / "ref.wav"
    from neocp import audio as A
    A.save_wav(str(ref), np.stack([_tone(3), _tone(3)], 1), SR)
    assert "listen to Cubase first" in call(S.compare_to_reference, str(ref))["error"]


def test_compare_names_the_capture_it_used(mock_bridge, monkeypatch, tmp_path):
    from neocp import capture, audio as A
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    cid = call(S.listen_to_cubase, bars=1)["capture_id"]
    ref = tmp_path / "ref.wav"
    A.save_wav(str(ref), np.stack([_tone(3), _tone(3)], 1), SR)
    assert call(S.compare_to_reference, str(ref))["mix_source"] == cid


# ----------------------------------------------------------------------------- M-31: loudness meter

def _sine(dbfs, secs, sr=SR, f=1000.0, ch=2, phase=0.0):
    t = np.arange(int(round(secs * sr))) / sr
    x = 10 ** (dbfs / 20) * np.sin(2 * np.pi * f * t + phase)
    return np.stack([x] * ch, 1)


@pytest.mark.parametrize("sr", [44100, 48000, 96000])
def test_ebu_3341_cases_1_and_2(sr):
    """EBU Tech 3341 cases 1, 2: stereo 1 kHz sine at -23 / -33 dBFS reads -23 / -33 LUFS (+-0.1)."""
    from neocp.loudness import measure_array
    assert abs(measure_array(_sine(-23, 20, sr), sr)["integrated_lufs"] + 23) <= 0.1
    assert abs(measure_array(_sine(-33, 20, sr), sr)["integrated_lufs"] + 33) <= 0.1


def test_ebu_3341_gating_cases():
    """Cases 3-5: the gates keep the -23 dBFS part (results -23 +-0.1 LUFS)."""
    from neocp.loudness import measure_array
    c3 = np.concatenate([_sine(-36, 10), _sine(-23, 60), _sine(-36, 10)])
    c4 = np.concatenate([_sine(-72, 10), _sine(-36, 10), _sine(-23, 60), _sine(-36, 10), _sine(-72, 10)])
    c5 = np.concatenate([_sine(-26, 20.1), _sine(-20, 20.1), _sine(-26, 20)])
    for x in (c3, c4, c5):
        assert abs(measure_array(x, SR)["integrated_lufs"] + 23) <= 0.1


def test_ebu_3342_loudness_range():
    """EBU Tech 3342 cases 1, 2: -20 then -30 dBFS -> LRA 10 (+-1); -20 then -15 -> 5 (+-1)."""
    from neocp.loudness import measure_array
    assert abs(measure_array(np.concatenate([_sine(-20, 20), _sine(-30, 20)]), SR)["loudness_range_lu"] - 10) <= 1
    assert abs(measure_array(np.concatenate([_sine(-20, 20), _sine(-15, 20)]), SR)["loudness_range_lu"] - 5) <= 1


@pytest.mark.parametrize("f,phase", [(SR / 4, math.pi / 4), (SR / 6, math.pi / 3), (997.0, 0.3), (19000.0, 0.7)])
def test_true_peak_between_samples(f, phase):
    """A -6.02 dBFS sine whose crest falls between samples (sample peak down to -9 dB) reads -6.02 dBTP."""
    from neocp.loudness import measure_array
    t = np.arange(SR * 3) / SR
    fade = np.minimum(1.0, np.minimum(t, t[-1] - t) / 0.5)  # no edge transients
    x = (0.5 * np.sin(2 * np.pi * f * t + phase) * fade)[:, None]
    r = measure_array(x, SR)
    assert abs(r["true_peak_dbtp"] + 6.02) <= 0.1, r


def test_late_isolated_peak_is_found_in_long_files(tmp_path):
    """The old meter stopped after 48000*300 samples: a peak after that was missed."""
    from neocp import audio as A, export as E
    sr = 8000
    x = np.full((sr * 400, 1), 0.01, np.float32)
    x[sr * 390] = 0.9
    assert abs(A.loudness(x, sr)["true_peak_dbtp"] - 20 * math.log10(0.9)) < 0.3
    p = tmp_path / "long.wav"
    A.save_wav(str(p), x, sr)
    assert E.measure(str(p))["true_peak_dbtp"] >= 20 * math.log10(0.9) - 0.01


def test_streaming_equals_whole_array_and_block_boundaries_do_not_matter():
    from neocp.loudness import LoudnessMeter, measure_array
    rng = np.random.default_rng(0)
    y = rng.standard_normal((SR * 7, 2)) * 0.1
    y[SR * 3 - 1] = 0.95  # an impulse right at a block edge
    whole = measure_array(y, SR)
    for sizes in ([SR * 3 - 1, 1, SR * 4], list(rng.integers(1, 30000, 400))):
        m, i = LoudnessMeter(SR, 2), 0
        for n in sizes:
            m.feed(y[i:i + n])
            i += n
        m.feed(y[i:])
        assert m.result() == whole


def test_silence_and_short_input_have_no_integrated_loudness():
    from neocp.loudness import measure_array
    r = measure_array(np.zeros((SR * 2, 2)), SR)
    assert r["integrated_lufs"] is None and "silence" in r["note"] and r["true_peak_dbtp"] is None
    r = measure_array(_sine(-20, 0.3), SR)
    assert r["integrated_lufs"] is None and "400 ms" in r["note"]


def test_channel_layouts():
    from neocp.loudness import measure_array, UnsupportedLayout
    mono = measure_array(_sine(-23, 10, ch=1), SR)["integrated_lufs"]
    stereo = measure_array(_sine(-23, 10, ch=2), SR)["integrated_lufs"]
    assert abs(stereo - mono - 3.01) < 0.05  # BS.1770: channels add in power
    x = np.zeros((SR * 10, 6))
    x[:, 3] = _sine(-10, 10, ch=1)[:, 0]   # 5.1: only the LFE has signal: not counted
    assert measure_array(x, SR)["integrated_lufs"] is None
    with pytest.raises(UnsupportedLayout):
        measure_array(np.zeros((SR, 3)), SR)
    from neocp import audio as A
    with pytest.raises(UnsupportedLayout, match="3 channels"):
        A.loudness(np.zeros((SR, 3)), SR)


def test_export_and_analysis_agree(tmp_path):
    from neocp import audio as A, export as E
    rng = np.random.default_rng(3)
    x = (rng.standard_normal((SR * 70, 2)) * np.linspace(0.02, 0.2, SR * 70)[:, None]).astype(np.float32)
    p = tmp_path / "a.wav"
    A.save_wav(str(p), x, SR)
    d, sr = A.load_file(str(p))
    whole, streamed = A.loudness(d, sr), E.measure(str(p))  # export reads 30 s blocks
    for k in ("integrated_lufs", "loudness_range_lu", "true_peak_dbtp", "sample_peak_dbfs"):
        assert whole[k] == streamed[k], k


# ----------------------------------------------------------------------------- m-10: settings

def test_import_does_not_configure_logging():
    import subprocess
    import sys
    code = ("import logging, neocp.server as s; L = logging.getLogger('neocp'); print(len(L.handlers), L.level); "
            "s.configure_logging(); print(len(L.handlers), logging.getLevelName(L.level))")
    env = {**__import__("os").environ, "NEOCP_LOG": "debug"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env).stdout.split("\n")
    assert out[0] == "0 0" and out[1] == "1 DEBUG"  # nothing on import; the entry point sets it up


def test_invalid_settings_are_named(monkeypatch):
    from neocp import config
    monkeypatch.setenv("NEOCP_SEQ_PER_IDLE", "lots")
    monkeypatch.setenv("NEOCP_WRITE_MODE", "carrier pigeon")
    with pytest.raises(ValueError, match="NEOCP_SEQ_PER_IDLE"):
        config.seq_per_idle()
    bad = config.check()
    assert len(bad) == 2 and any("NEOCP_WRITE_MODE" in b for b in bad)
    monkeypatch.setenv("NEOCP_SEQ_PER_IDLE", "")
    assert config.seq_per_idle() == 6  # empty = default


# ----------------------------------------------------------------------------- m-13: MIDI ports

def test_port_names_must_be_unambiguous():
    from neocp.link import _find
    names = ["NeoCP to Cubase 1", "NeoCP from Cubase 2", "NeoCP Notes 3"]
    assert _find(names, "NeoCP to Cubase") == "NeoCP to Cubase 1"
    assert _find(names + ["Other"], "missing") is None
    with pytest.raises(RuntimeError, match="ambiguous"):
        _find(names + ["NeoCP to Cubase 4"], "NeoCP to Cubase")
    assert _find(names + ["NeoCP to Cubase"], "neocp to cubase") == "NeoCP to Cubase"  # exact wins


def test_port_open_failure_closes_the_first_port(monkeypatch):
    import sys
    import types
    opened = []

    class Port:
        def __init__(self, name):
            self.name, self.closed = name, False
            opened.append(self)

        def close(self):
            self.closed = True

    def open_input(name, callback=None, virtual=False):
        raise OSError("input busy")
    fake = types.SimpleNamespace(get_output_names=lambda: ["NeoCP to Cubase", "NeoCP Notes"],
                                 get_input_names=lambda: ["NeoCP from Cubase"],
                                 open_output=lambda name, virtual=False: Port(name), open_input=open_input)
    monkeypatch.setitem(sys.modules, "mido", fake)
    from neocp.link import MidoLink
    with pytest.raises(OSError):
        MidoLink()
    assert opened and all(p.closed for p in opened)


# ----------------------------------------------------------------------------- m-09: release version

def test_release_version_check(tmp_path):
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("crv", root / "scripts" / "check_release_version.py")
    crv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(crv)
    import neocp
    (tmp_path / "neocp" / "midi_remote" / "NeoCP" / "Bridge").mkdir(parents=True)
    (tmp_path / "neocp" / "__init__.py").write_text('__version__ = "2.0.1"\n')
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "neocp"\ndynamic = ["version"]\n')
    script = tmp_path / "neocp" / "midi_remote" / "NeoCP" / "Bridge" / "NeoCP_Bridge.js"
    script.write_text('var SCRIPT_VERSION = "2.0.1"\n')
    assert crv.problems("v2.0.1", tmp_path) == []
    assert any("tag says 2.0.2" in p for p in crv.problems("v2.0.2", tmp_path))
    script.write_text('var SCRIPT_VERSION = "2.0.0"\n')
    assert any("script" in p for p in crv.problems("v2.0.1", tmp_path))
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "neocp"\nversion = "2.0.1"\n')
    assert any("pyproject" in p for p in crv.problems("v2.0.1", tmp_path))
    assert crv.problems("latest", tmp_path)
    assert neocp.__version__  # the real tree: one source
    assert crv.problems(f"v{neocp.__version__}") == [] or not crv.SCRIPT.exists()


# ----------------------------------------------------------------------------- m-11: wire shapes

def test_plugin_slot_wire_shape_matches_its_declaration():
    from neocp.models import PluginSlot
    from neocp.tools.plugins import _wire_slot
    w = _wire_slot({"id": 7, "title": "Insert 1", "type": "InsertSlot", "section": "Inserts", "plugin": "EQ",
                    "entry_kinds": ["Fx"], "kind": "effect"})
    assert set(w) == set(PluginSlot.__annotations__) and w["object_id"] == 7


# ============================================================================= review round 1 of PR 26

# --- B-01: the K-weighting is a causal filter (checked against the biquad recursion itself)

def _k_reference_subblocks(x, sr):
    """100 ms mean squares of the K-weighted signal by the plain BS.1770 biquad recursion (independent of the
    FFT/IR path of the meter)."""
    from neocp.loudness import _biquads, _iir
    y = np.zeros_like(x, dtype=float)
    for c in range(x.shape[1]):
        v = x[:, c].tolist()
        for b, a in _biquads(sr):
            v = _iir(b, a, v)
        y[:, c] = v
    sq = (y ** 2).sum(axis=1)
    step = sr // 10
    k = len(sq) // step
    return sq[:k * step].reshape(k, step).mean(axis=1)


@pytest.mark.parametrize("where", ["start", "end", "edges"])
def test_k_weighting_matches_the_recursion_at_range_edges(where):
    from neocp.loudness import LoudnessMeter
    sr = 8000
    rng = np.random.default_rng(5)
    x = np.zeros((sr * 2, 2))
    if where in ("start", "edges"):
        x[0] = [0.7, -0.4]
    if where in ("end", "edges"):
        x[-1] = [0.5, 0.5]
    x[sr // 2: sr // 2 + 200] += rng.standard_normal((200, 2)) * 0.3   # a transient burst
    ref = _k_reference_subblocks(x, sr)
    for sizes in ([len(x)], list(rng.integers(1, 3000, 50))):
        m, i = LoudnessMeter(sr, 2), 0
        for n in sizes:
            m.feed(x[i:i + n])
            i += n
        m.feed(x[i:])
        got = np.array(m.sub)
        assert len(got) == len(ref)
        assert np.allclose(got, ref, rtol=1e-6, atol=1e-15), np.max(np.abs(got - ref))


def test_final_impulse_of_a_400ms_block_is_measured():
    """The reviewer's case: a 400 ms mono buffer whose last sample is 0.5 reads about -45.82 LUFS."""
    from neocp.loudness import measure_array
    x = np.zeros((int(0.4 * SR), 1))
    x[-1] = 0.5
    r = measure_array(x, SR)
    assert r["momentary_max_lufs"] == pytest.approx(-45.82, abs=0.02)


# --- B-02: a recording whose loudness cannot be measured is never ready

@pytest.mark.parametrize("kind", ["silence", "below_gate", "short"])
def test_master_check_unmeasurable_is_not_ready(tmp_path, kind):
    from neocp import audio as A
    rng = np.random.default_rng(2)
    if kind == "silence":
        x = np.zeros((SR * 5, 1))
    elif kind == "below_gate":
        x = rng.standard_normal((SR * 5, 1)) * 10 ** (-85 / 20)
    else:
        x = _sine(-20, 0.3, ch=1)
    p = tmp_path / f"{kind}.wav"
    A.save_wav(str(p), x.astype(np.float32), SR)
    out = call(S.master_check, path=str(p))
    assert out["ready"] is False, out
    names = {c["check"] for c in out["unavailable_checks"]}
    assert "integrated loudness" in names
    loud = [c for c in out["delivery_checks"] if c["check"] == "integrated loudness"][0]
    assert loud["status"] == "unavailable" and loud["required"] is True


# --- M-01 / M-02 / M-03: nothing reaches Cubase before arguments, settings and the capture device are checked

def _no_bridge(monkeypatch):
    """Make every bridge() call (in any NeoCP module) fail loudly and record it."""
    import sys
    from neocp import app
    calls = []
    real = app.bridge

    def refused(*a, **k):
        calls.append(1)
        raise AssertionError("bridge() was called before the arguments were checked")
    for name, mod in list(sys.modules.items()):
        if name.startswith("neocp") and getattr(mod, "bridge", None) is real:
            monkeypatch.setattr(mod, "bridge", refused)
    return calls


PREFLIGHT = [
    ("listen_to_cubase", dict(bars=-1)), ("listen_to_cubase", dict(start_bar=0)),
    ("listen_to_cubase", dict(seconds=301)), ("listen_to_cubase", dict(bars=2000)),
    ("listen_to_meters", dict(interval=-1)), ("listen_to_meters", dict(seconds=0)),
    ("create_track", dict(track_type="bogus")),
    ("fix_spot", dict(start=1, end=2, action="explode")), ("fix_spot", dict(start=1, end=2, gain_db=20)),
    ("fix_spot", dict(start=1, end=2, fade_mode="slow")),
    ("gain_stage_tracks", dict(bars=0)), ("match_loudness", dict(target_lufs=5)),
    ("fix_resonances", dict(track="Bass", bars=-2)), ("auto_mix_pass", dict(bars=0)),
    ("write_automation", dict(track="Bass", bars=0)), ("write_automation", dict(track="Bass", rate_beats=0)),
    ("render_range", dict(start=5, end=2)), ("render_range", dict(start=1, end=2, unit="beats")),
    ("render_range", dict(start=0, end=2, unit="bars")),
    ("mark_report_events", dict(dry_run=False, start_at=0)), ("mark_report_events", dict(min_gap_s=-1)),
    ("project_action", dict(action="explode")), ("set_quantize_grid", dict(grid="1/3")),
    ("control_room_source", dict(channel="side")), ("control_room_source", dict(source="radio")),
    ("bank", dict(action="sideways")), ("load_plugin", dict(slot_object_id=1)),
    ("load_effect", dict(name="Compressor", slot=-1)), ("insert_viewer", dict(view="focus", move="next")),
    ("set_strip_module", dict(module="fuzz")), ("track_operation", dict(operation="explode")),
    ("remove_tracks", dict(tracks=[])), ("transport", dict(action="moonwalk")), ("set_tempo", dict(bpm=1000)),
    ("set_loop_range", dict(start_bar=5, end_bar=2)), ("set_position", dict(locator="middle", bar=2)),
    ("set_position", dict(bar=0)), ("compare_chain", dict(start=1, end=2, mode="file")),
    ("compare_chain", dict(start=1, end=2, mode="weird")), ("compare_chain", dict(start=3, end=2)),
    ("level_voice", dict(track="Bass", start=0, end=3600, dry_run=False, max_minutes=1)),
    ("set_eq_band", dict(band=5, track="Bass", on=True)), ("set_eq_band", dict(band=1, gain_db=30)),
    ("set_eq_band", dict(band=1, freq_hz=5)), ("set_eq_band", dict(band=1, filter_type=2)),
    ("track_operation", dict(operation="remove", track="Bass", confirm=False)),
    ("track_operation", dict(operation="remove_empty", confirm=False)),
    ("set_track_volume", dict(track="Bass", db=-6, normalized=0.5)), ("set_track_volume", dict(track="Bass")),
    ("set_track_pan", dict(track="Bass", pan=3)), ("set_send", dict(track="Bass", send_slot=9)),
    ("set_cue_send", dict(cue=7, track="Bass")), ("set_pre_filter", dict(track="Bass", low_cut_hz=-5)),
    ("set_insert_state", dict(slot=16, track="Bass", active=True)),
    ("set_instrument_parameter", dict(index=16, value=0.5, track="Bass")),
    ("set_instrument_parameter", dict(index=1, value=2, track="Bass")),
    ("instrument_parameter_bank", dict(direction="up")), ("set_quick_control", dict(index=8, value=0.5)),
    ("set_metronome", dict(on=True, click_level=2)), ("set_control", dict(key="ch0.volume", value=2)),
    ("control_room", dict(level=3)), ("control_room_channel", dict(kind="phones", index=-1)),
    ("set_object_parameter", dict(object_id=1, tag=1, value=2)),
    ("write_automation", dict(track="Bass", target="pan", start=2, end=3)),
    ("write_automation", dict(track="Bass", target="volume", start=-6, end=10)),
    ("write_automation", dict(track="Bass", target="send0", points=[{"bar": 1, "value": 0}, {"bar": 2, "value": 20}])),
    ("write_automation", dict(track="Bass", target="qc1", shape="lfo", center=0.8, depth=0.5)),
    ("write_automation", dict(track="Bass", target="mute", points=[{"bar": 1, "value": 2}])),
    ("write_automation", dict(track="Bass", target="qc1", shape="lfo", bars=1, rate_beats=1 / 64, center=0.5,
                              depth=1.0)),
    ("write_automation", dict(track="Bass", target="qc1", shape="steps", steps=[0.2, 1.4, 0.5])),
    ("write_automation", dict(track="Bass", target="pan", shape="duck", start=0.5, depth=2)),
    ("write_automation", dict(track="Bass", target="qc9")), ("write_automation", dict(track="Bass", target="plugin:Comp")),
]


@pytest.mark.parametrize("fn,kw", PREFLIGHT)
def test_public_tools_validate_before_contacting_cubase(monkeypatch, fn, kw):
    calls = _no_bridge(monkeypatch)
    out = call(getattr(S, fn), **kw)
    assert out.get("error"), out
    assert out.get("error_type") == "invalid_request", (fn, kw, out)
    assert calls == [], (fn, kw)


@pytest.mark.parametrize("var,val", [("NEOCP_SEQ_PER_IDLE", "lots"), ("NEOCP_RECORD_LATENCY_MS", "soon"),
                                     ("NEOCP_WRITE_MODE", "pigeon")])
def test_invalid_settings_stop_every_tool_before_anything(mock_bridge, monkeypatch, var, val):
    sent = _sent(mock_bridge.link, monkeypatch)
    monkeypatch.setenv(var, val)
    for fn, kw in (("write_automation", dict(track="Bass", bars=1)),
                   ("edit_range", dict(start=1, end=2, track="Bass", dry_run=False)),
                   ("set_track_volume", dict(track=0, normalized=0.5))):
        out = call(getattr(S, fn), **kw)
        assert var in out["error"], (fn, out)
    assert sent == []
    st = call(S.run_selftest, write_tests=False)  # diagnostics still run and name the setting
    assert any(var in str(r["detail"]) for r in st["results"])


def test_invalid_write_mode_opens_no_port(monkeypatch):
    from neocp import app, link
    opened = []
    monkeypatch.setattr(link, "MidoLink", lambda: opened.append(1))
    monkeypatch.setattr(app, "_bridge", None)
    monkeypatch.setenv("NEOCP_WRITE_MODE", "pigeon")
    with pytest.raises(ValueError, match="NEOCP_WRITE_MODE"):
        app.bridge()
    assert opened == []


def test_unusable_capture_device_changes_nothing(mock_bridge, monkeypatch):
    from neocp import capture
    sent = _sent(mock_bridge.link, monkeypatch)

    def gone(*a, **k):
        raise RuntimeError("no input device matching 'CABLE'")
    monkeypatch.setattr(capture, "Recorder", gone)
    out = call(S.listen_to_cubase, bars=1, solo_track="Bass")
    assert "no input device" in out["error"]
    assert sent == [] and mock_bridge.value("ch1.solo") == 0.0


def test_recorder_start_failure_closes_the_stream():
    from neocp import capture
    closed = []

    class St:
        def start(self):
            raise OSError("device busy")

        def stop(self):
            closed.append("stop")

        def close(self):
            closed.append("close")
    r = capture.Recorder.__new__(capture.Recorder)
    r._stream = St()
    with pytest.raises(OSError):
        r.start()
    assert "close" in closed
    r.close()  # idempotent


# --- M-04: mix changes only on a confirmed capture of the intended section

def test_trusted_requires_confirmed_capture_steps():
    from neocp.tools.mixing import _trusted
    from neocp.bridge import CubaseError
    good = {"capture": {"verified": True, "reliable": True},
            "capture_checks": {"positioned": True, "playing": True, "solo_confirmed": True, "other_solos": [],
                               "cleanup_problems": [], "cycle_off": True, "played_through": True,
                               "solo_identity": True,
                               "section_bounds": {"from_s": 0.1, "to_s": 1.9}}}
    assert _trusted(good) is good
    for change, why in ((("positioned", False), "cursor position"), (("playing", False), "playback"),
                        (("solo_confirmed", False), "solo of the measured"), (("other_solos", None), "every track"),
                        (("cycle_off", None), "cycle"), (("played_through", None), "whole section"),
                        (("played_through", False), "whole section"), (("solo_identity", None), "identity"),
                        (("solo_identity", False), "identity"),
                        (("section_bounds", None), "could not be placed"),
                        (("other_solos", ["Drums"]), "Drums"), (("cleanup_problems", ["stop: x"]), "restoring")):
        bad = {**good, "capture_checks": {**good["capture_checks"], change[0]: change[1]}}
        with pytest.raises(CubaseError, match=why):
            _trusted(bad)


def test_gain_staging_refuses_when_another_track_is_soloed(mock_bridge, monkeypatch):
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    mock_bridge.link.mixer("on")
    mock_bridge.set_flag("ch0.solo", True)
    try:
        before = mock_bridge.value("ch1.volume")
        out = call(S.gain_stage_tracks, target_lufs=-30, tracks=["Bass"], bars=1)
        assert "other tracks are soloed" in out["error"] and out["tracks_done"] == []
        assert mock_bridge.value("ch1.volume") == before
        assert mock_bridge.value("ch1.solo") == 0.0
    finally:
        mock_bridge.set_flag("ch0.solo", False)


# --- M-05: whole files

def test_file_analysis_measures_the_whole_file(tmp_path):
    from neocp import audio as A
    sr = 8000
    x = np.full((sr * 700, 1), 0.01, np.float32)
    x[sr * 690] = 0.9
    p = tmp_path / "long.wav"
    A.save_wav(str(p), x, sr)
    out = call(S.analyze_audio_file, str(p), analyses=["loudness", "dynamics"], max_seconds=60)
    assert out["loudness"]["true_peak_dbtp"] > -1.5  # the peak at 690 s is seen
    cov = out["coverage"]
    assert cov["loudness_and_peaks"] == [0.0, 700.0] and cov["other_analyses"] == [0.0, 60.0]
    assert cov["complete"] is False and "first 60 s" in cov["note"]
    ref = tmp_path / "ref.wav"
    A.save_wav(str(ref), _sine(-20, 5, sr=sr).astype(np.float32), sr)
    c = call(S.compare_to_reference, str(ref), mix_path=str(p))
    assert c["mix"]["loudness"]["true_peak_dbtp"] > -1.5 and c["coverage"]["mix"]["loudness_and_peaks"][1] == 700.0


# --- M-06: nested failures reach the outer result

def test_unsupported_layout_fails_the_analysis(tmp_path):
    from neocp import audio as A
    p = tmp_path / "three.wav"
    A.save_wav(str(p), np.zeros((SR, 3), np.float32) + 0.1, SR)
    out = call(S.analyze_audio_file, str(p), analyses=["loudness"])
    assert "3 channels" in out["error"]


def test_match_loudness_on_silence_is_a_failure(mock_bridge, monkeypatch):
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = np.zeros(SR * 2)
    mock_bridge.link.mixer("on")
    out = call(S.match_loudness, bars=1)
    assert "silence" in out["error"] and out["passes_done"] == []


def test_auto_mix_pass_stops_at_a_failed_stage(mock_bridge, monkeypatch):
    from neocp import capture
    from neocp.tools import mixing
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)

    def broken(*a, **k):
        return {"tracks": [], "error": "gain staging broke"}
    monkeypatch.setattr(mixing.gain_stage_tracks, "__wrapped__", broken)
    out = call(S.auto_mix_pass, bars=1, do_master=False)
    assert "'gain_staging'" in out["error"] and "before" in out["stages_done"]
    assert out["error_type"] == "OperationError"


# --- M-07: generator limits before allocation, every note valid, zero is not "omitted"

def test_generator_budgets_and_pitch_range():
    from neocp import music as M
    t = time.monotonic()
    with pytest.raises(ValueError):
        M.bassline(["C"] * 20001, beats_per_chord=0.1)
    with pytest.raises(ValueError, match="note count|notes|4096"):
        M.bassline(["C"] * 4000, beats_per_chord=1.0, style="eighths")
    assert time.monotonic() - t < 0.5
    with pytest.raises(ValueError, match="pitch"):
        M.arpeggio(["C"], octave=9, octaves=2)


@pytest.mark.parametrize("kw", [dict(stretch_factor=0), dict(stretch_factor=-1), dict(velocity_scale=-1),
                                dict(velocity_scale=0), dict(quantize_grid=0)])
def test_transform_zero_is_not_omitted(kw):
    out = call(S.transform_notes, [{"pitch": 60, "start": 1, "duration": 1}], **kw)
    assert out.get("error"), out


# --- m-01: strict JSON inside converted objects

def test_strict_json_inside_dataclasses_and_sets():
    import dataclasses
    from neocp.app import _ok

    @dataclasses.dataclass
    class D:
        x: float
    out = json.loads(_ok({"d": D(float("nan")), "s": {float("inf"), 1.0}}))
    assert out == {"d": {"x": None}, "s": [1.0, None]}


# ----------------------------------------------------------------------------- review round 2

# M-02: every track's solo state, cycle and playback through the whole section

def _gain_stage_refusal(mock_bridge, monkeypatch, signal=None):
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2) if signal is None else signal
    before = mock_bridge.value("ch1.volume")
    out = call(S.gain_stage_tracks, target_lufs=-30, tracks=["Bass"], bars=1)
    assert mock_bridge.value("ch1.volume") == before, "a fader moved on an unconfirmed capture"
    return out


def test_solo_outside_the_visible_bank_is_seen(mock_bridge, monkeypatch):
    mock_bridge.link.mixer("on")
    mock_bridge.link.mixer("solo 2")  # Keys soloed in Cubase: only DirectAccess reports it, the bank does not
    out = _gain_stage_refusal(mock_bridge, monkeypatch)
    assert "other tracks are soloed (Keys (#2))" in out["error"], out


@pytest.mark.parametrize("mx", ["off", "nosolo 1"])
def test_unknown_solo_state_refuses_mix_changes(mock_bridge, monkeypatch, mx):
    mock_bridge.link.mixer("on")
    mock_bridge.link.mixer(mx)
    out = _gain_stage_refusal(mock_bridge, monkeypatch)
    assert "solo state of the project's tracks could not be read" in out["error"], out


def test_listen_turns_cycle_off_and_restores_it(mock_bridge, monkeypatch):
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    mock_bridge.link.mixer("on")
    mock_bridge.set_flag("transport.cycle", True)
    seen = []
    orig = mock_bridge.set

    def spy(key, v, *a, **k):
        if key == "transport.play" and v:
            seen.append(mock_bridge.value("transport.cycle"))
        return orig(key, v, *a, **k)
    monkeypatch.setattr(mock_bridge, "set", spy)
    rep = call(S.listen_to_cubase, bars=1)
    ch = rep["capture_checks"]
    assert seen == [0.0], "cycle was still on when playback started"
    assert ch["cycle_off"] is True and ch["played_through"] is True, ch
    assert mock_bridge.value("transport.cycle") == 1.0  # restored


@pytest.mark.parametrize("pb,why", [("halt 400", "playback stopped"), ("loop 0.25", "jumped back")])
def test_playback_must_run_through_the_section(mock_bridge, monkeypatch, pb, why):
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    mock_bridge.link.mixer("on")
    mock_bridge.link._w("pb " + pb)
    try:
        out = call(S.listen_to_cubase, bars=1)
        assert why in out["error"] and out["capture_checks"]["played_through"] is False, out
        out = call(S.gain_stage_tracks, target_lufs=-30, tracks=["Bass"], bars=1)
        assert why in out["error"] and out["tracks_done"] == []
    finally:
        mock_bridge.link._w("pb off")


def test_a_played_through_capture_records_where_the_cursor_ended(mock_bridge, monkeypatch):
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    mock_bridge.link.mixer("on")
    rep = call(S.listen_to_cubase, start_bar=3, bars=1)
    ch = rep["capture_checks"]
    assert ch["played_through"] is True and 3.9 <= ch["cursor_end_bar"] <= 5.5, ch
    assert ch["other_solos"] == [] and ch["cycle_off"] is True


# M-03: failures inside composite operations, and what was already changed

def test_report_only_gain_staging_does_not_turn_a_failed_capture_into_a_skip(mock_bridge, monkeypatch):
    mock_bridge.link.mixer("off")  # solo coverage unknown, and the capture is silent
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = np.zeros(SR * 2)
    out = call(S.gain_stage_tracks, target_lufs=-30, tracks=["Bass"], bars=1, apply=False)
    assert "silence" in out["error"] and "not confirmed" in out["error"], out
    # silence on a confirmed solo playback is a real result: the track is silent there
    mock_bridge.link.mixer("on")
    ok = call(S.gain_stage_tracks, target_lufs=-30, tracks=["Bass"], bars=1, apply=False)
    assert ok["tracks"][0]["skipped"].startswith("silent"), ok
    # an unconfirmed but audible capture is reported as such, never acted on
    mock_bridge.link.mixer("off")
    _Rec.signal = _tone(2)
    rep = call(S.gain_stage_tracks, target_lufs=-30, tracks=["Bass"], bars=1, apply=False)
    assert rep["tracks"][0]["capture_not_confirmed"] and "fader" not in rep["tracks"][0]


def test_resonance_stage_stops_at_the_failed_track_and_keeps_earlier_results(mock_bridge, monkeypatch):
    from neocp import capture
    from neocp.tools import mixing
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    ran = []

    def fake(track, *a, **k):
        ran.append(track)
        if track == "Bass":
            return {"track": track, "error": "EQ unavailable"}
        return {"track": track, "eq_cuts": [{"band": 2, "freq_hz": 700.0, "gain_db": -3.0}]}
    monkeypatch.setattr(mixing.fix_resonances, "__wrapped__", fake)
    out = call(S.auto_mix_pass, bars=1, do_gain_staging=False, do_master=False,
               fix_resonances_on=["Drums", "Bass", "Keys"])
    assert ran == ["Drums", "Bass"], ran  # the third target never ran
    assert "resonances (Bass)" in out["error"]
    assert out["stages_done"]["resonances"][0]["eq_cuts"][0]["freq_hz"] == 700.0


def _trusted_rep(**extra):
    return {"capture": {"verified": True, "reliable": True},
            "capture_checks": {"positioned": True, "playing": True, "solo_confirmed": True, "other_solos": [],
                               "cleanup_problems": [], "cycle_off": True, "played_through": True,
                               "solo_identity": True,
                               "section_bounds": {"from_s": 0.1, "to_s": 1.9}}, **extra}


def test_failed_optional_verify_keeps_the_applied_cuts(mock_bridge, monkeypatch):
    from neocp.tools import mixing
    calls = []

    def listen(**k):
        calls.append(k)
        if len(calls) == 1:
            return _trusted_rep(spectrum={"resonances": [{"freq_hz": 700.0, "note": "F5", "excess_db": 12.0}]},
                                loudness={"integrated_lufs": -20.0})
        raise RuntimeError("loopback unplugged")
    monkeypatch.setattr(mixing.listen_to_cubase, "__wrapped__", listen)
    monkeypatch.setattr(mixing.set_eq_band, "__wrapped__", lambda *a, **k: {"band": a[0], "set": True})
    out = call(S.fix_resonances, "Bass", bars=1, verify=True)
    assert "error" not in out, out
    assert out["eq_cuts"][0]["freq_hz"] == 700.0 and out["verify"] == "unavailable"
    assert "loopback unplugged" in out["warning"]


def test_failed_eq_band_reports_the_cut_already_made(mock_bridge, monkeypatch):
    from neocp.tools import mixing
    res = [{"freq_hz": 700.0, "note": "F5", "excess_db": 12.0}, {"freq_hz": 1400.0, "note": "F6", "excess_db": 10.0}]
    monkeypatch.setattr(mixing.listen_to_cubase, "__wrapped__",
                        lambda **k: _trusted_rep(spectrum={"resonances": res}, loudness={"integrated_lufs": -20.0}))

    def eq(band, **k):
        if band == 3:
            raise RuntimeError("band 3 refused")
        return {"band": band}
    monkeypatch.setattr(mixing.set_eq_band, "__wrapped__", eq)
    out = call(S.fix_resonances, "Bass", bars=1, max_cuts=2, verify=False)
    assert "band 3" in out["error"] and out["eq_cuts_applied"][0]["band"] == 2 and out["failed_band"] == 3


# M-04: drum grids are bounded before any note is made

def test_drum_pattern_budget_before_generation():
    from neocp import music as M
    t = time.monotonic()
    with pytest.raises(ValueError, match="8388608 notes"):
        M.drum_pattern(bars=1024, custom={str(p): "x" * 64 for p in range(128)})
    with pytest.raises(ValueError, match="1..64 steps"):
        M.drum_pattern(custom={"kick": "x" * 65})
    with pytest.raises(ValueError, match="outside MIDI"):
        M.drum_pattern(custom={"200": "x"})
    assert time.monotonic() - t < 0.2
    assert len(M.drum_pattern("rock", 4, fill=True)) > 0


# m-01: the render silence warning uses the whole file

def test_render_silence_warning_uses_the_whole_file(tmp_path, monkeypatch):
    """A render silent for its first max_seconds but audible later is not reported silent."""
    from neocp import audio as A
    p = tmp_path / "late.wav"
    sr = 8000
    x = np.zeros((sr * 70, 1), np.float32)
    x[sr * 65:, 0] = 0.3 * np.sin(2 * np.pi * 440 * np.arange(sr * 5) / sr)
    A.save_wav(str(p), x, sr)
    rep = A.analyze_file(str(p), ["loudness", "dynamics"], -16.0, max_seconds=60)
    assert (rep.get("dynamics") or {}).get("peak_dbfs", -200) < -80  # the excerpt alone looks silent
    assert rep["loudness"]["sample_peak_dbfs"] > -20                  # the whole file does not


# ----------------------------------------------------------------------------- review round 3

def test_identically_named_soloed_tracks_are_two_channels(mock_bridge, monkeypatch):
    """Two tracks named "Bass", both soloed, the measured one given by index: the other is still another
    channel, so the capture is not the measured track alone."""
    mock_bridge.link.mixer("on")
    mock_bridge.link.mixer("name 2 Bass")    # tracks: Drums, Bass, Bass
    mock_bridge.link.mixer("solo 2")         # the second "Bass" is soloed in Cubase
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    try:
        before = mock_bridge.value("ch1.volume")
        out = call(S.gain_stage_tracks, target_lufs=-30, tracks=[1], bars=1)  # the first "Bass", by index
        assert "other tracks are soloed (Bass (#2))" in out["error"], out
        assert mock_bridge.value("ch1.volume") == before
    finally:
        mock_bridge.link.mixer("name 2 Keys")


def test_measured_channel_must_be_the_one_cubase_reports_soloed(mock_bridge, monkeypatch):
    """Solo written through the bank but not seen on that channel in Cubase's own list: identity unconfirmed."""
    from neocp import capture
    from neocp.tools import listening
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    mock_bridge.link.mixer("on")
    real = listening._solo_states
    monkeypatch.setattr(listening, "_solo_states", lambda b, idx: (real(b, idx)[0], False))
    out = _gain_stage_refusal(mock_bridge, monkeypatch)
    assert "identity is not confirmed" in out["error"], out


def test_forward_locate_during_playback_is_detected(mock_bridge, monkeypatch):
    """A one-bar forward jump at 120 BPM that leaves the final cursor within the end tolerance."""
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _Rec)
    _Rec.signal = _tone(2)
    mock_bridge.link.mixer("on")
    mock_bridge.link._w("pb skip 1 600")
    try:
        out = call(S.listen_to_cubase, bars=1)
        assert "jumped forward" in out["error"] and out["capture_checks"]["played_through"] is False, out
    finally:
        mock_bridge.link._w("pb off")


def test_verify_capture_must_meet_the_same_criteria(mock_bridge, monkeypatch):
    from neocp.tools import mixing
    calls = []

    def listen(**k):
        calls.append(k)
        if len(calls) == 1:
            return _trusted_rep(spectrum={"resonances": [{"freq_hz": 700.0, "note": "F5", "excess_db": 12.0}]},
                                loudness={"integrated_lufs": -20.0})
        bad = _trusted_rep(spectrum={"resonances": []}, loudness={"integrated_lufs": -21.0})
        bad["capture"] = {"verified": True, "reliable": False, "overflows": 3}
        return bad
    monkeypatch.setattr(mixing.listen_to_cubase, "__wrapped__", listen)
    monkeypatch.setattr(mixing.set_eq_band, "__wrapped__", lambda *a, **k: {"band": a[0], "set": True})
    out = call(S.fix_resonances, "Bass", bars=1, verify=True)
    assert out["verify"] == "unreliable" and out["eq_cuts"][0]["freq_hz"] == 700.0, out
    assert "dropped samples" in out["warning"] and out["verify_details"]["capture"]["overflows"] == 3
    assert "resonances_after" not in out


def test_event_gain_is_not_limited_by_the_realtime_duration(monkeypatch):
    """max_minutes limits real-time automation writing only: offline event_gain goes on to Cubase."""
    calls = _no_bridge(monkeypatch)
    out = call(S.level_voice, track="Bass", start=0, end=3600, dry_run=False, max_minutes=1, method="event_gain")
    assert calls == [1] and "max_minutes" not in out["error"], out
    calls.clear()
    out = call(S.level_voice, track="Bass", start=0, end=3600, dry_run=False, max_minutes=1)
    assert calls == [] and "max_minutes" in out["error"]


# ----------------------------------------------------------------------------- review round 4

class _TimedRec(_Rec):
    """A loopback that hears the project in real time: quiet inside the requested section, loud outside it
    (before: material the section must not include either). play_at is set when NeoCP starts playback;
    audio_delay is the output + loopback latency; the first sample is reported exactly (ADC timestamp)."""
    play_at = None
    section_s = 2.0
    audio_delay = 0.0

    def start(self):
        self.t0 = time.monotonic()
        return self

    def first_sample_bounds(self):
        return self.t0, self.t0

    def stop(self):
        n = int((time.monotonic() - self.t0) * SR)
        t = self.t0 + np.arange(n) / SR
        rel = t - (_TimedRec.play_at if _TimedRec.play_at is not None else 1e18) - _TimedRec.audio_delay
        tone = np.sin(2 * np.pi * 440 * np.arange(n) / SR)
        x = np.where((rel >= 0) & (rel < _TimedRec.section_s), 0.1, 0.9) * tone
        return np.stack([x, x], 1).astype(np.float32), SR


def test_late_playback_report_does_not_shift_the_section(mock_bridge, monkeypatch):
    """Cubase plays at once but reports playback 1.2 s later: the section is still cut from where playback
    really started, so the loud material after it is not measured."""
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _TimedRec)
    mock_bridge.link.mixer("on")
    orig = mock_bridge.set

    def spy(key, v, *a, **k):
        if key == "transport.play" and v:
            _TimedRec.play_at = time.monotonic()
        return orig(key, v, *a, **k)
    monkeypatch.setattr(mock_bridge, "set", spy)
    mock_bridge.link._w("pb late 1200")
    try:
        rep = call(S.listen_to_cubase, bars=1, analyses=["loudness"])
    finally:
        mock_bridge.link._w("pb off")
    sb = rep["capture_checks"]["section_bounds"]
    assert sb and sb["measured_s"] >= 1.5, rep["capture_checks"]
    peak = rep["loudness"]["sample_peak_dbfs"]
    assert peak < -15, f"material outside the section was measured (peak {peak} dBFS)"
    assert sb["from_s"] < 0.5, sb  # placed at the real start, not 1.2 s later


def test_section_bounds_count_every_uncertainty_against_the_window():
    from neocp.tools.listening import _section_bounds
    sr = 1000
    # no first-sample time: not placed
    assert not _section_bounds([], 1.0, 2.0, 0.5, 10.0, 10.1, None, 0.2, sr, 5000)["placed"]
    # start in [10.0 (Play sent), 10.1 (reported)], cursor implies 10.05: s_hi = 10.05; latency 0.2;
    # first sample exactly at 9.9 -> window [10.25, 12.0] -> samples 350..2100
    sb = _section_bounds([(10.55, 1.25)], 1.0, 2.0, 0.5, 10.0, 10.1, (9.9, 9.9), 0.2, sr, 5000)
    assert sb["placed"] and sb["k"][0] == 350 and abs(sb["k"][1] - 2100) <= 1 and sb["start_uncertainty_s"] == 0.05
    # an uncertain first sample narrows it at both ends
    sb = _section_bounds([(10.55, 1.25)], 1.0, 2.0, 0.5, 10.0, 10.1, (9.85, 9.95), 0.2, sr, 5000)
    assert abs(sb["k"][0] - 400) <= 1 and abs(sb["k"][1] - 2050) <= 1
    # too much uncertainty (a 1.2 s start window with no cursor help): refused, with the reason
    sb = _section_bounds([], 1.0, 2.0, 0.5, 10.0, 11.2, (9.9, 9.9), 0.2, sr, 5000)
    assert not sb["placed"] and "uncertainty" in sb["reason"]
    # recording too short
    assert not _section_bounds([(10.55, 1.25)], 1.0, 2.0, 0.5, 10.0, 10.1, (9.9, 9.9), 0.2, sr, 1500)["placed"]


@pytest.mark.parametrize("cursor_lag_ms,audio_delay_ms", [(250, 0), (0, 250), (250, 250), (400, 150)])
def test_display_and_capture_delays_beyond_the_old_margin(mock_bridge, monkeypatch, cursor_lag_ms, audio_delay_ms):
    """Independent cursor-display and audio delays larger than the former 100 ms margin: the measured
    window stays inside the section (quiet), never reaching the loud material around it."""
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _TimedRec)
    monkeypatch.setenv("NEOCP_LISTEN_LATENCY_MS", "300")  # set at least as high as the real delay
    mock_bridge.link.mixer("on")
    orig = mock_bridge.set

    def spy(key, v, *a, **k):
        if key == "transport.play" and v:
            _TimedRec.play_at = time.monotonic()
        return orig(key, v, *a, **k)
    monkeypatch.setattr(mock_bridge, "set", spy)
    _TimedRec.audio_delay = audio_delay_ms / 1000
    mock_bridge.link._w(f"pb lag {cursor_lag_ms}")
    try:
        rep = call(S.listen_to_cubase, bars=1, analyses=["loudness"])
    finally:
        mock_bridge.link._w("pb off")
        _TimedRec.audio_delay = 0.0
    sb = rep["capture_checks"]["section_bounds"]
    assert sb and sb["placed"], rep["capture_checks"]
    peak = rep["loudness"]["sample_peak_dbfs"]
    assert peak < -15, f"material outside the section was measured (peak {peak} dBFS, window {sb})"


# ----------------------------------------------------------------------------- review round 5

@pytest.mark.parametrize("shape,kw,lo,hi", [
    ("lfo", dict(center=0.5, depth=1.0, rate_beats=1 / 64), -0.5, 1.5),
    ("lfo", dict(center=0.2, depth=-0.3, waveform="square"), -0.1, 0.5),
    ("ramp", dict(start=0.9, end=0.1, curve="s"), 0.1, 0.9),
    ("duck", dict(start=1.0, depth=0.6), 0.4, 1.0),
    ("steps", dict(steps=[0.3, 0.9, 0.1]), 0.1, 0.9),
    ("swell", dict(start=0.2, end=0.7), 0.2, 0.7)])
def test_curve_bounds_are_analytical(shape, kw, lo, hi):
    from neocp import automation as AU
    c = AU.shape_curve(shape, 4.0, **kw)
    assert c.bounds == (pytest.approx(lo), pytest.approx(hi))


def test_recorder_first_sample_time_from_portaudio():
    """The first sample's time is always an interval: stream start .. first callback minus the audio's age
    (PortAudio's currentTime - inputBufferAdcTime, or the delivered frames when there is no ADC time)."""
    import threading
    from types import SimpleNamespace
    from neocp import capture

    def fresh():
        r = capture.Recorder.__new__(capture.Recorder)
        r._lock, r._chunks, r.overflows, r.status_flags, r.sr = threading.Lock(), [], 0, [], 1000
        r._first, r._started_at = None, time.monotonic() - 0.2
        return r
    r = fresh()
    r._cb(np.zeros((100, 2), np.float32), 100, SimpleNamespace(inputBufferAdcTime=50.0, currentTime=50.15), None)
    lo, hi = r.first_sample_bounds()
    # never a single point: from the stream start up to 150 ms before the callback (ADC age)
    assert lo == r._started_at and lo < hi and abs((time.monotonic() - hi) - 0.15) < 0.05
    r = fresh()
    r._cb(np.zeros((100, 2), np.float32), 100, SimpleNamespace(inputBufferAdcTime=0.0, currentTime=0.0), None)
    lo, hi = r.first_sample_bounds()
    assert lo == r._started_at and hi < time.monotonic() - 0.09     # callback time minus 100 frames
    assert fresh().first_sample_bounds() is None


# restored (lost in round 5 by an edit that replaced its neighbour)
def test_verify_exception_keeps_its_details_and_restore_failures(mock_bridge, monkeypatch):
    from neocp.tools import mixing
    from neocp.outcome import OperationError
    calls = []

    def listen(**k):
        calls.append(k)
        if len(calls) == 1:
            return _trusted_rep(spectrum={"resonances": [{"freq_hz": 700.0, "note": "F5", "excess_db": 12.0}]},
                                loudness={"integrated_lufs": -20.0})
        raise OperationError("listen_to_cubase failed: playback stopped",
                             {"capture_checks": {"played_through": False}, "cleanup_problems": ["solo: not restored"]})
    monkeypatch.setattr(mixing.listen_to_cubase, "__wrapped__", listen)
    monkeypatch.setattr(mixing.set_eq_band, "__wrapped__", lambda *a, **k: {"band": a[0], "set": True})
    out = call(S.fix_resonances, "Bass", bars=1, verify=True)
    assert out["eq_cuts"] and out["verify"] == "unavailable"
    d = out["verify_details"]
    assert d["error_type"] == "OperationError" and d["capture_checks"]["played_through"] is False
    assert out["cubase_restored"] is False and out["restore_problems"] == ["solo: not restored"]
    assert "not fully put back" in out["warning"]



# ----------------------------------------------------------------------------- review round 6

def test_late_callback_widens_the_first_sample_interval():
    """A callback that runs 250 ms after PortAudio's currentTime: the true first-sample time stays inside the
    reported interval (the old exact mapping put it 250 ms too late)."""
    import threading
    from types import SimpleNamespace
    from neocp import capture
    r = capture.Recorder.__new__(capture.Recorder)
    r._lock, r._chunks, r.overflows, r.status_flags, r.sr = threading.Lock(), [], 0, [], 1000
    r._started_at = time.monotonic()
    true_first = r._started_at + 0.03
    time.sleep(0.03 + 0.02 + 0.25)   # first block captured, 20 ms of input latency, then a 250 ms late callback
    r._first = None
    r._cb(np.zeros((20, 2), np.float32), 20, SimpleNamespace(inputBufferAdcTime=7.0, currentTime=7.02), None)
    lo, hi = r.first_sample_bounds()
    assert lo <= true_first <= hi, (lo - true_first, hi - true_first)


from neocp.capture import Recorder as _REAL_RECORDER  # noqa: E402 - the class, before any test patches it


class _LateCallbackRec(_TimedRec):
    """Like _TimedRec, but the first sample is taken 30 ms after start() and the first callback runs 250 ms
    late: its timing comes from the real Recorder logic with those numbers."""
    def start(self):
        from types import SimpleNamespace
        import threading
        self.t0 = time.monotonic() + 0.03            # when the first sample is really taken
        self._r = _REAL_RECORDER.__new__(_REAL_RECORDER)
        self._r._lock, self._r._chunks, self._r.overflows, self._r.status_flags = threading.Lock(), [], 0, []
        self._r.sr, self._r._first, self._r._started_at = SR, None, time.monotonic()
        info = SimpleNamespace(inputBufferAdcTime=3.0, currentTime=3.0 + 256 / SR)
        # the first callback: 256 frames after the first sample, plus 250 ms of scheduling delay
        self._timer = threading.Timer(0.03 + 256 / SR + 0.25,
                                      lambda: self._r._cb(np.zeros((256, 2), np.float32), 256, info, None))
        self._timer.start()
        return self

    def first_sample_bounds(self):
        self._timer.join()
        return self._r.first_sample_bounds()


def test_callback_delay_does_not_pull_in_audio_before_the_section(mock_bridge, monkeypatch):
    from neocp import capture
    monkeypatch.setattr(capture, "Recorder", _LateCallbackRec)
    monkeypatch.setenv("NEOCP_LISTEN_LATENCY_MS", "300")
    mock_bridge.link.mixer("on")
    orig = mock_bridge.set

    def spy(key, v, *a, **k):
        if key == "transport.play" and v:
            _TimedRec.play_at = time.monotonic()
        return orig(key, v, *a, **k)
    monkeypatch.setattr(mock_bridge, "set", spy)
    _TimedRec.audio_delay = 0.1
    mock_bridge.link._w("pb lag 150")
    try:
        rep = call(S.listen_to_cubase, bars=1, analyses=["loudness"])
    finally:
        mock_bridge.link._w("pb off")
        _TimedRec.audio_delay = 0.0
    sb = rep["capture_checks"]["section_bounds"]
    assert sb and sb["placed"] and sb["first_sample_uncertainty_s"] > 0, rep["capture_checks"].get("section_problem")
    peak = rep["loudness"]["sample_peak_dbfs"]
    assert peak < -15, f"material outside the section was measured (peak {peak} dBFS, window {sb})"
