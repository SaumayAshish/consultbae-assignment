"""
Audio extraction tests.

Test fixtures are synthesised with ffmpeg at import time so the repo carries no
binary blobs and the tests run anywhere ffmpeg is installed.
"""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.audio import extract  # noqa: E402


def ff(args, out):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args, str(out)], check=True)
    return out


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("audio")
    return {
        # 6 s, 44.1 kHz, 128 kbps, amplitude-modulated tone: loud passages with
        # quiet gaps, i.e. the shape of speech.
        "speechlike": ff(["-f", "lavfi", "-i", "sine=f=180:d=6",
                          "-af", "tremolo=f=1.2:d=0.95,volume=0.35",
                          "-ar", "44100", "-b:a", "128k"], d / "speechlike.mp3"),
        # 3 s, 16 kHz WAV -- different container, different rate, no bitrate tag
        "wav16k": ff(["-f", "lavfi", "-i", "sine=f=440:d=3", "-ar", "16000"],
                     d / "tone.wav"),
        # near-silent Opus in WebM: what a muted microphone produces
        "silent": ff(["-f", "lavfi", "-i", "sine=f=440:d=3", "-af", "volume=0.002",
                      "-ar", "48000", "-c:a", "libopus"], d / "silent.webm"),
        # deliberately clipped: 20x gain into 16-bit PCM pins samples at full scale
        "clipped": ff(["-f", "lavfi", "-i", "sine=f=300:d=3", "-af", "volume=20",
                       "-ar", "44100", "-c:a", "pcm_s16le"], d / "clipped.wav"),
        "notaudio": _write(d / "notaudio.mp3", b"this is not audio"),
    }


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


# ------------------------------------------------- the four required properties
def test_all_four_required_properties_are_extracted(clips):
    p = extract(clips["speechlike"])
    assert p.error is None
    assert p.duration_seconds == pytest.approx(6.0, abs=0.2)
    assert p.sample_rate_khz == 44.1
    assert p.bitrate_kbps == pytest.approx(128, abs=2)
    assert p.loudness_dbfs is not None and p.loudness_lufs is not None
    assert -60 < p.loudness_dbfs < 0


def test_sample_rate_and_container_are_read_per_file_not_assumed(clips):
    assert extract(clips["wav16k"]).sample_rate_khz == 16.0
    assert extract(clips["speechlike"]).sample_rate_khz == 44.1


def test_bitrate_is_derived_when_the_container_does_not_carry_one(clips):
    p = extract(clips["wav16k"])
    assert p.bitrate_kbps and p.bitrate_kbps > 0
    assert p.bitrate_source in ("container header", "file size / duration")


def test_lufs_comes_from_the_summary_block_not_the_first_progress_frame(clips):
    """
    ebur128 prints 'I: -70.0 LUFS' on its very first progress line for every
    clip. Parsing that instead of the Summary block makes every recording look
    identical -- which is exactly the bug this test exists to prevent.
    """
    a = extract(clips["speechlike"]).loudness_lufs
    b = extract(clips["clipped"]).loudness_lufs
    assert a != b
    assert a != -70.0


# ------------------------------------------------------------ quality estimate
def test_a_clip_with_quiet_gaps_scores_a_usable_snr(clips):
    p = extract(clips["speechlike"])
    assert p.est_snr_db is not None and p.est_snr_db > 8
    assert p.quality_label in ("good", "usable")


def test_a_near_silent_recording_is_caught(clips):
    p = extract(clips["silent"])
    assert p.quality_label == "poor"
    assert p.silence_pct is not None and p.silence_pct > 80
    assert any("silen" in f or "quiet" in f for f in p.quality_flags)


def test_a_clipped_recording_is_flagged(clips):
    p = extract(clips["clipped"])
    assert p.clipping_pct is not None and p.clipping_pct > 0.05
    assert any("clipping" in f for f in p.quality_flags)


def test_quality_score_stays_inside_its_range(clips):
    for key in ("speechlike", "wav16k", "silent", "clipped"):
        p = extract(clips[key])
        assert 0 <= p.quality_score <= 100, key


# ------------------------------------------------------------------- failures
def test_a_file_that_is_not_audio_fails_softly(clips):
    p = extract(clips["notaudio"])
    assert p.error, "a non-audio file must be reported, not crash the request"
    assert p.quality_label == "poor"


def test_a_missing_file_fails_softly(tmp_path):
    p = extract(tmp_path / "does-not-exist.wav")
    assert p.error
