"""Episode export: loudness, channels, formats, tags and chapters."""
import json

import numpy as np
import pytest
import soundfile as sf

from neocp import audio as A
from neocp import export as E
from neocp import server as S


@pytest.fixture()
def src(tmp_path):
    sr = 48000
    t = np.arange(sr * 12) / sr
    x = (0.1 * np.sin(2 * np.pi * 440 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 0.5 * t))).astype(np.float32)
    p = str(tmp_path / "src.wav")
    sf.write(p, np.stack([x, x], axis=1), sr, subtype="FLOAT")
    return p, x, sr


def test_measure_matches_full_analysis(src):
    p, x, sr = src
    m = E.measure(p, channels=1)
    assert m["integrated_lufs"] == pytest.approx(A.loudness(x[:, None], sr)["integrated_lufs"], abs=0.2)
    assert m["duration_s"] == 12.0


def test_wav_to_target_with_tags(src, tmp_path):
    p, _x, _sr = src
    out = str(tmp_path / "ep.wav")
    r = E.export(p, out, channels=1, target_lufs=-19.0, bit_depth=16, tags={"title": "Episode 2"})
    info = sf.info(out)
    assert info.channels == 1 and info.subtype == "PCM_16"
    assert E.measure(out)["integrated_lufs"] == pytest.approx(-19.0, abs=0.2)
    assert r["result_estimate"]["integrated_lufs"] == -19.0 and "warnings" not in r
    with sf.SoundFile(out) as f:
        assert f.title == "Episode 2"


def test_true_peak_warning_and_range(src, tmp_path):
    p, _x, _sr = src
    with pytest.raises(ValueError, match="would clip"):  # M-32: clipping is refused unless asked for
        E.export(p, str(tmp_path / "hot.flac"), gain_db=24.0, start_s=2.0, end_s=7.0)
    r = E.export(p, str(tmp_path / "hot.flac"), gain_db=24.0, start_s=2.0, end_s=7.0, clip="clip")
    assert r["duration_s"] == 5.0 and r["channels"] == 2
    assert any("true peak" in w for w in r["warnings"]) and any("clipped" in w for w in r["warnings"])


def test_mp3_with_chapters(src, tmp_path):
    p, _x, _sr = src
    out = tmp_path / "ep.mp3"
    chapters = [{"start_s": 6, "title": "Second"}, {"start_s": 0, "title": "Intro"}]
    r = E.export(p, str(out), channels=1, mp3_kbps=96, tags={"title": "Ep", "artist": "Me"}, chapters=chapters)
    assert 80 <= r["mp3_kbps"] <= 112
    from mutagen.id3 import ID3
    id3 = ID3(str(out))
    chaps = sorted(id3.getall("CHAP"), key=lambda c: c.start_time)
    assert [c.start_time for c in chaps] == [0, 6000] and chaps[-1].end_time == 12000
    assert str(chaps[0].sub_frames["TIT2"]) == "Intro" and str(id3["TPE1"]) == "Me"
    assert (tmp_path / "ep.chapters.txt").read_text(encoding="utf-8") == "00:00:00 Intro\n00:00:06 Second\n"
    with pytest.raises(ValueError):
        E.export(p, str(tmp_path / "bad.mp3"), chapters=[{"start_s": 99, "title": "x"}])
    with pytest.raises(ValueError):
        E.export(p, str(tmp_path / "bad.ogg"))


def test_export_episode_tool_bare_name(src, tmp_path, monkeypatch):
    p, _x, _sr = src
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path / "exports"))
    r = json.loads(S.export_episode("ep.wav", path=p, target_lufs=-16.0, title="T"))
    assert r["file"].startswith(str(tmp_path / "exports")) and r["gain_db"] > 0
    assert "error" in json.loads(S.export_episode("ep.wav"))
