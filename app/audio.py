"""
Audio property extraction for Task 3.

Everything here is done with ffmpeg/ffprobe and nothing else. That was a
deliberate choice: librosa/pydub would have meant numpy + a decoder wheel and
~120 MB of dependencies on a free Render instance, to compute numbers ffmpeg
already computes in one pass. See the stuck log in the README for how I got
from "load it into numpy" to this.

One subprocess call gets everything:

    ffmpeg -i FILE -af "astats,ebur128=peak=true,silencedetect=..." -f null -

  * astats        -> RMS level, peak level, RMS trough, clipping count, samples
  * ebur128       -> EBU R128 integrated loudness (LUFS) and true peak
  * silencedetect -> how much of the clip is silence

ffprobe supplies the container/codec facts (sample rate, bitrate, channels).

Two traps worth knowing about, both hit during this assignment:

  1. Chrome's MediaRecorder writes WebM/Opus with **no duration in the container
     header** -- it is a live stream, so ffprobe reports N/A. The fix is to
     derive duration from astats' sample count / sample rate, which requires
     actually decoding. `duration_source` records which path was used.

  2. Opus is *always* internally 48 kHz, so ffprobe reports 48000 no matter what
     the microphone did. The reported sample rate is the decoder's, not the
     microphone's, and the code says so rather than pretending otherwise.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"

SILENCE_THRESHOLD_DB = -35
SILENCE_MIN_DURATION = 0.35

# EBU R128 broadcast target. Speech well below this is too quiet to transcribe
# reliably; well above it is usually clipped.
TARGET_LUFS = -23.0


@dataclass
class AudioProperties:
    duration_seconds: float | None = None
    sample_rate_hz: int | None = None
    sample_rate_khz: float | None = None
    bitrate_kbps: float | None = None
    loudness_dbfs: float | None = None      # mean RMS, dBFS
    loudness_lufs: float | None = None      # EBU R128 integrated

    peak_dbfs: float | None = None
    true_peak_dbfs: float | None = None
    noise_floor_dbfs: float | None = None
    est_snr_db: float | None = None
    clipping_pct: float | None = None
    silence_pct: float | None = None
    loudness_range_lu: float | None = None

    codec: str | None = None
    channels: int | None = None
    container: str | None = None
    duration_source: str | None = None
    bitrate_source: str | None = None

    quality_score: int | None = None
    quality_label: str | None = None
    quality_flags: list[str] = field(default_factory=list)
    error: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _probe(path: Path) -> dict:
    cp = _run([FFPROBE, "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", str(path)])
    if cp.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {cp.stderr.strip()[:300]}")
    return json.loads(cp.stdout or "{}")


_NUM = r"(-?\d+(?:\.\d+)?|-?inf|nan)"


def _grab(text: str, label: str) -> float | None:
    m = re.search(rf"{re.escape(label)}:\s*{_NUM}", text)
    if not m:
        return None
    raw = m.group(1)
    if raw in ("-inf", "inf", "nan"):
        return None
    return float(raw)


def _analyse(path: Path) -> tuple[dict, str]:
    """Single decode pass; returns (parsed metrics, raw stderr for the audit trail)."""
    af = (f"astats=measure_perchannel=none,"
          f"ebur128=peak=true,"
          f"silencedetect=noise={SILENCE_THRESHOLD_DB}dB:d={SILENCE_MIN_DURATION}")
    cp = _run([FFMPEG, "-hide_banner", "-nostats", "-i", str(path),
               "-af", af, "-f", "null", "-"])
    err = cp.stderr or ""
    if cp.returncode != 0 and "Overall" not in err:
        raise RuntimeError(f"ffmpeg analysis failed: {err.strip()[-300:]}")

    overall = err.split("Overall", 1)[-1]
    # ebur128 prints a per-frame progress line every 100 ms that also contains
    # "I: ... LUFS". Only the block after "Summary:" holds the final integrated
    # value, so parse strictly from there -- otherwise every clip comes back as
    # the -70 LUFS the first frame always reports. (This cost me 20 minutes.)
    summary = err.split("Summary:", 1)[-1] if "Summary:" in err else ""
    peak_block = summary.split("True peak", 1)[-1] if "True peak" in summary else ""
    metrics = {
        "rms_db": _grab(overall, "RMS level dB"),
        "peak_db": _grab(overall, "Peak level dB"),
        "rms_trough_db": _grab(overall, "RMS trough dB"),
        "ff_noise_floor_db": _grab(overall, "Noise floor dB"),
        "flat_factor": _grab(overall, "Flat factor"),
        "abs_peak_count": _grab(overall, "Abs Peak count"),
        "n_samples": _grab(overall, "Number of samples"),
        "lufs": _grab(summary, "I"),
        "lra": _grab(summary, "LRA"),
        "true_peak": _grab(peak_block, "Peak"),
        "silence_total": sum(float(x) for x in
                             re.findall(r"silence_duration:\s*([\d.]+)", err)),
    }
    return metrics, err


def _quality(p: AudioProperties) -> tuple[int, str, list[str]]:
    """
    Rough, explainable quality heuristic. Deliberately not a model -- every point
    deducted is traceable to a measured number, which is what makes it useful for
    triaging thousands of gig submissions.
    """
    score, flags = 100, []

    if p.duration_seconds is not None and p.duration_seconds < 1.0:
        score -= 40
        flags.append("too_short (<1s)")

    if p.est_snr_db is not None:
        if p.est_snr_db < 6:
            score -= 35
            flags.append(f"very_noisy (SNR≈{p.est_snr_db:.1f} dB)")
        elif p.est_snr_db < 12:
            score -= 18
            flags.append(f"noisy (SNR≈{p.est_snr_db:.1f} dB)")

    level = p.loudness_lufs if p.loudness_lufs is not None else p.loudness_dbfs
    if level is not None:
        if level < TARGET_LUFS - 18:
            score -= 25
            flags.append(f"too_quiet ({level:.1f})")
        elif level < TARGET_LUFS - 9:
            score -= 10
            flags.append(f"quiet ({level:.1f})")
        elif level > TARGET_LUFS + 12:
            score -= 10
            flags.append(f"hot ({level:.1f})")

    if p.clipping_pct is not None and p.clipping_pct > 0.05:
        score -= 20
        flags.append(f"clipping ({p.clipping_pct:.2f}% of samples at full scale)")

    if p.silence_pct is not None and p.silence_pct > 60:
        score -= 20
        flags.append(f"mostly_silence ({p.silence_pct:.0f}%)")

    if p.peak_dbfs is not None and p.peak_dbfs < -45:
        score -= 20
        flags.append("near_silent_recording")

    score = max(0, min(100, score))
    label = "good" if score >= 75 else "usable" if score >= 45 else "poor"
    return score, label, flags


def extract(path: str | Path) -> AudioProperties:
    """Extract every required property. Never raises -- errors land in `.error`."""
    path = Path(path)
    p = AudioProperties()
    try:
        probe = _probe(path)
    except Exception as exc:                       # noqa: BLE001
        p.error = str(exc)[:500]
        p.quality_score, p.quality_label, p.quality_flags = 0, "poor", ["unreadable"]
        return p

    fmt = probe.get("format", {}) or {}
    astream = next((s for s in probe.get("streams", [])
                    if s.get("codec_type") == "audio"), {})

    p.container = fmt.get("format_name")
    p.codec = astream.get("codec_name")
    p.channels = int(astream["channels"]) if astream.get("channels") else None
    if astream.get("sample_rate"):
        p.sample_rate_hz = int(astream["sample_rate"])
        p.sample_rate_khz = round(p.sample_rate_hz / 1000, 3)

    if fmt.get("duration") not in (None, "N/A"):
        p.duration_seconds = round(float(fmt["duration"]), 3)
        p.duration_source = "container header"

    try:
        m, raw = _analyse(path)
    except Exception as exc:                       # noqa: BLE001
        p.error = str(exc)[:500]
        p.quality_score, p.quality_label, p.quality_flags = 0, "poor", ["undecodable"]
        return p

    # Trap 1: MediaRecorder WebM has no duration in the header -> derive it.
    if p.duration_seconds is None and m["n_samples"] and p.sample_rate_hz:
        p.duration_seconds = round(m["n_samples"] / p.sample_rate_hz, 3)
        p.duration_source = "decoded sample count"

    # bitrate: container value if present, else measured from file size
    br = astream.get("bit_rate") or fmt.get("bit_rate")
    if br not in (None, "N/A", "0"):
        p.bitrate_kbps = round(int(br) / 1000, 2)
        p.bitrate_source = "container header"
    elif p.duration_seconds:
        size_bits = path.stat().st_size * 8
        p.bitrate_kbps = round(size_bits / p.duration_seconds / 1000, 2)
        p.bitrate_source = "file size / duration"

    p.loudness_dbfs = m["rms_db"]
    p.loudness_lufs = m["lufs"]
    p.loudness_range_lu = m["lra"]
    p.peak_dbfs = m["peak_db"]
    p.true_peak_dbfs = m["true_peak"]

    # Noise floor: the quietest analysis window. For speech that window is a
    # pause between words, so it approximates the room tone. ffmpeg's own
    # "Noise floor dB" estimator is kept in probe_json but is unreliable on
    # continuous tones, so it is not the headline number.
    p.noise_floor_dbfs = m["rms_trough_db"]
    if p.loudness_dbfs is not None and p.noise_floor_dbfs is not None:
        p.est_snr_db = round(p.loudness_dbfs - p.noise_floor_dbfs, 2)

    if m["abs_peak_count"] is not None and m["n_samples"]:
        p.clipping_pct = round(100 * m["abs_peak_count"] / m["n_samples"], 4)
    if p.duration_seconds:
        p.silence_pct = round(min(100.0, 100 * m["silence_total"] / p.duration_seconds), 2)

    p.quality_score, p.quality_label, p.quality_flags = _quality(p)
    return p


def probe_json(path: str | Path) -> str:
    try:
        return json.dumps(_probe(Path(path)), separators=(",", ":"))[:20000]
    except Exception as exc:                       # noqa: BLE001
        return json.dumps({"error": str(exc)[:300]})


if __name__ == "__main__":                          # pragma: no cover
    import sys
    for arg in sys.argv[1:]:
        print(arg)
        print(json.dumps(extract(arg).as_dict(), indent=2))
