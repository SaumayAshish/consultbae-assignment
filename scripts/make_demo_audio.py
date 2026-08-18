#!/usr/bin/env python3
"""
Generate sample audio clips for demoing the upload path (and for anyone running
this without a working microphone).

    python scripts/make_demo_audio.py                 # writes to data/demo_audio/
    python scripts/make_demo_audio.py --submit        # ...and posts them to the app

Each clip is deliberately a different shape so the quality estimator has
something to say about it.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "demo_audio"

CLIPS = {
    # loud passages with quiet gaps at a sensible level -> should score "good"
    "good_quality.mp3": (
        ["-f", "lavfi", "-i", "sine=f=200:d=8",
         "-af", "tremolo=f=1.1:d=0.94,volume=0.6", "-ar", "44100", "-b:a", "128k"],
        ("Ritu Sharma", "9000000146"),
    ),
    # same shape, 20 dB down -> should be flagged "too quiet"
    "too_quiet.mp3": (
        ["-f", "lavfi", "-i", "sine=f=200:d=6",
         "-af", "tremolo=f=1.1:d=0.94,volume=0.05", "-ar", "22050", "-b:a", "64k"],
        ("Varun Jain", "+91 90000 00263"),
    ),
    # hard-clipped 16-bit -> should be flagged for clipping
    "clipped.wav": (
        ["-f", "lavfi", "-i", "sine=f=280:d=5", "-af", "volume=20",
         "-ar", "44100", "-c:a", "pcm_s16le"],
        ("Isha Chopra", "09000000138"),
    ),
    # near-silence in the format Chrome produces -> should score "poor"
    "silent_webm.webm": (
        ["-f", "lavfi", "-i", "sine=f=440:d=4", "-af", "volume=0.002",
         "-ar", "48000", "-c:a", "libopus"],
        ("Someone New", "9812345678"),
    ),
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--submit", action="store_true",
                    help="POST each clip to a running app")
    ap.add_argument("--base", default="http://localhost:5000")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    for name, (ffargs, _) in CLIPS.items():
        dest = OUT / name
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *ffargs, str(dest)],
                       check=True)
        print(f"  wrote {dest.relative_to(ROOT)}  ({dest.stat().st_size // 1024} KB)")

    if not args.submit:
        print(f"\nUpload them at {args.base}/ , or re-run with --submit.")
        return 0

    import json
    import urllib.request
    for name, (_, (person, phone)) in CLIPS.items():
        path = OUT / name
        boundary = "----consultbaedemo"
        parts = []
        for field, value in (("name", person), ("phone", phone),
                             ("capture_method", "file-upload")):
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                         f'name="{field}"\r\n\r\n{value}\r\n'.encode())
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="audio"; filename="{name}"\r\n'
                     f"Content-Type: application/octet-stream\r\n\r\n".encode())
        parts.append(path.read_bytes())
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(parts)

        req = urllib.request.Request(
            f"{args.base}/submit", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            res = json.load(urllib.request.urlopen(req))
            p = res["properties"]
            print(f"  {name:20s} -> #{res['submission_id']} {person} "
                  f"({res['matched_by']}) · {p['duration_seconds']}s · "
                  f"{p['sample_rate_khz']} kHz · {p['bitrate_kbps']} kbps · "
                  f"{p['quality_label']} {p['quality_score']}/100 "
                  f"{p['quality_flags']}")
        except Exception as exc:                       # noqa: BLE001
            print(f"  {name:20s} -> FAILED: {exc}")
    print(f"\nOpen {args.base}/submissions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
