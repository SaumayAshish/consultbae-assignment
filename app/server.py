"""
Task 3 -- mini audio collection app, plus the small JSON API that the n8n
workflow in Task 2 talks to.

Run:  python -m app.server           (or: gunicorn 'app.server:app')

Routes
------
  GET  /                      submission form (record in browser OR upload a file)
  POST /submit                store audio, extract properties, write to the DB
  GET  /submissions           list view: player + every extracted property
  GET  /people                browse the merged database from Task 1
  GET  /audio/<name>          serve a stored recording
  GET  /api/health
  GET  /api/people/untagged   -> n8n reads from here
  POST /api/people/tags       <- n8n writes the LLM's categories back here
  GET  /api/submissions       JSON mirror of /submissions
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import (Flask, abort, g, jsonify, redirect, render_template,
                   request, send_from_directory, url_for)

from src import normalize as N
from src.pipeline import DB_PATH

from .audio import extract, probe_json

ROOT = Path(__file__).resolve().parent.parent
UPLOAD_DIR = Path(os.environ.get("AUDIO_DIR", ROOT / "data" / "audio"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Shared secret for the n8n <-> app calls. Defaults to a dev value so the repo
# runs out of the box; override in the environment for anything real.
API_KEY = os.environ.get("CB_API_KEY", "dev-key-change-me")
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "25"))

ALLOWED_EXT = {".webm", ".ogg", ".oga", ".opus", ".mp3", ".wav", ".m4a", ".mp4", ".aac", ".flac"}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024


# --------------------------------------------------------------------------
# db
# --------------------------------------------------------------------------

def db() -> sqlite3.Connection:
    if "db" not in g:
        path = Path(os.environ.get("CB_DB", DB_PATH))
        if not path.exists():
            raise RuntimeError(
                f"{path} not found -- run `python -m src.pipeline build` first.")
        g.db = sqlite3.connect(path)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        # The app and the n8n webhook can both be writing; WAL + a busy timeout
        # is the cheap fix. See SCALE.md for why this stops working at ~5k users.
        g.db.execute("PRAGMA journal_mode = WAL")
        g.db.execute("PRAGMA busy_timeout = 5000")
    return g.db


@app.teardown_appcontext
def _close(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def require_key():
    supplied = request.headers.get("X-API-Key") or request.args.get("api_key")
    if supplied != API_KEY:
        abort(401, description="bad or missing X-API-Key")


# --------------------------------------------------------------------------
# identity resolution for an incoming submission
# --------------------------------------------------------------------------

def find_or_create_person(conn, name: str, phone: str) -> tuple[int, str]:
    """
    Reuse the SAME matching logic as the pipeline so an audio submission from a
    worker who is already in the database attaches to their merged record
    instead of creating a fourth silo. Phone is the strongest key the form
    collects, so it leads; name is corroboration only.
    """
    row = conn.execute("SELECT person_id, full_name FROM person WHERE phone = ?",
                       (phone,)).fetchone()
    if row:
        same = N.name_key(row["full_name"]) == N.name_key(name) or \
            N.initial_compatible(row["full_name"], name)
        return row["person_id"], "phone" if same else "phone (name differs)"

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO person (full_name,phone,source_count,match_confidence,"
        "needs_review,review_reason,created_at) VALUES (?,?,0,?,1,?,?)",
        (N.clean_name(name)[0] or name, phone, "audio-app",
         "created by an audio submission; not present in any of the 3 source files", now))
    return cur.lastrowid, "new-person"


# --------------------------------------------------------------------------
# pages
# --------------------------------------------------------------------------

@app.get("/")
def index():
    return render_template("index.html", max_mb=MAX_UPLOAD_MB)


@app.post("/submit")
def submit():
    name = N.squash(request.form.get("name"))
    phone_raw = N.squash(request.form.get("phone"))
    capture = request.form.get("capture_method") or "file-upload"

    if len(name) < 2:
        return jsonify(ok=False, error="Please enter your full name."), 400
    phone, note = N.clean_phone(phone_raw)
    if not phone:
        return jsonify(ok=False, error="Enter a valid 10-digit Indian mobile number."), 400

    blob = request.files.get("audio")
    if blob is None or not blob.filename:
        return jsonify(ok=False, error="No audio received."), 400

    ext = Path(blob.filename).suffix.lower() or ".webm"
    if ext not in ALLOWED_EXT:
        return jsonify(ok=False, error=f"Unsupported audio type '{ext}'."), 400

    stored = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}{ext}"
    dest = UPLOAD_DIR / stored
    blob.save(dest)

    size = dest.stat().st_size
    if size == 0:
        dest.unlink(missing_ok=True)
        return jsonify(ok=False, error="The recording was empty."), 400

    sha = hashlib.sha256(dest.read_bytes()).hexdigest()

    conn = db()
    dup = conn.execute("SELECT submission_id FROM audio_submission WHERE sha256 = ?",
                       (sha,)).fetchone()
    if dup:
        dest.unlink(missing_ok=True)
        return jsonify(ok=False, error="This exact recording has already been "
                                       f"submitted (#{dup['submission_id']}).",
                       duplicate_of=dup["submission_id"]), 409

    props = extract(dest)
    person_id, matched_by = find_or_create_person(conn, name, phone)

    cur = conn.execute(
        "INSERT INTO audio_submission (person_id,matched_by,submitted_name,"
        "submitted_phone,submitted_phone_raw,stored_filename,original_filename,"
        "mime_type,file_size_bytes,sha256,capture_method,duration_seconds,"
        "sample_rate_hz,sample_rate_khz,bitrate_kbps,loudness_dbfs,loudness_lufs,"
        "peak_dbfs,noise_floor_dbfs,est_snr_db,clipping_pct,silence_pct,"
        "quality_score,quality_label,quality_flags_json,codec,channels,probe_json,"
        "extraction_error,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
        "?,?,?,?,?,?,?,?,?,?,?,?)",
        (person_id, matched_by, N.clean_name(name)[0] or name, phone, phone_raw,
         stored, blob.filename, blob.mimetype, size, sha, capture,
         props.duration_seconds, props.sample_rate_hz, props.sample_rate_khz,
         props.bitrate_kbps, props.loudness_dbfs, props.loudness_lufs,
         props.peak_dbfs, props.noise_floor_dbfs, props.est_snr_db,
         props.clipping_pct, props.silence_pct, props.quality_score,
         props.quality_label, json.dumps(props.quality_flags), props.codec,
         props.channels, probe_json(dest), props.error,
         datetime.now(timezone.utc).isoformat(timespec="seconds")))
    conn.commit()

    return jsonify(ok=True, submission_id=cur.lastrowid, person_id=person_id,
                   matched_by=matched_by, properties=props.as_dict(),
                   phone_note=note,
                   redirect=url_for("submissions", highlight=cur.lastrowid))


@app.get("/submissions")
def submissions():
    rows = db().execute(
        "SELECT a.*, p.full_name AS person_name, p.city, p.match_confidence "
        "FROM audio_submission a LEFT JOIN person p USING(person_id) "
        "ORDER BY a.submission_id DESC").fetchall()
    subs = []
    for r in rows:
        d = dict(r)
        d["quality_flags"] = json.loads(d.get("quality_flags_json") or "[]")
        subs.append(d)
    return render_template("submissions.html", subs=subs,
                           highlight=request.args.get("highlight", type=int))


@app.get("/people")
def people():
    q = N.squash(request.args.get("q", ""))
    sql = ("SELECT * FROM v_person_full "
           "WHERE (? = '' OR full_name LIKE ? OR city LIKE ? OR skills LIKE ?) "
           "ORDER BY source_count DESC, full_name")
    like = f"%{q}%"
    rows = db().execute(sql, (q, like, like, like)).fetchall()
    stats = db().execute(
        "SELECT count(*) total, sum(source_count=3) three, "
        "sum(skill_category IS NOT NULL) tagged, "
        "sum(match_confidence='audio-app') from_app FROM person").fetchone()
    stats = dict(stats)
    stats["source_rows"] = db().execute(
        "SELECT count(*) c FROM source_record").fetchone()["c"]
    stats["from_sources"] = stats["total"] - (stats["from_app"] or 0)
    return render_template("people.html", people=[dict(r) for r in rows], q=q,
                           stats=stats)


@app.get("/audio/<path:name>")
def audio_file(name):
    if "/" in name or ".." in name:
        abort(400)
    return send_from_directory(UPLOAD_DIR, name, conditional=True)


# --------------------------------------------------------------------------
# API consumed by n8n (Task 2)
# --------------------------------------------------------------------------

@app.get("/api/health")
def health():
    conn = db()
    return jsonify(ok=True,
                   people=conn.execute("SELECT count(*) c FROM person").fetchone()["c"],
                   untagged=conn.execute("SELECT count(*) c FROM person WHERE "
                                         "skill_category IS NULL").fetchone()["c"],
                   submissions=conn.execute("SELECT count(*) c FROM "
                                            "audio_submission").fetchone()["c"])


@app.get("/api/people/untagged")
def api_untagged():
    require_key()
    limit = min(request.args.get("limit", default=100, type=int), 500)
    force = request.args.get("force", "").lower() in ("1", "true", "yes")
    where = "" if force else "WHERE p.skill_category IS NULL"
    rows = db().execute(
        f"SELECT p.person_id, p.full_name, p.city, p.experience_years, "
        f"(SELECT group_concat(s.name, ', ') FROM person_skill ps "
        f" JOIN skill s ON s.skill_id = ps.skill_id WHERE ps.person_id = p.person_id) "
        f"AS skills FROM person p {where} ORDER BY p.person_id LIMIT ?",
        (limit,)).fetchall()
    data = [{**dict(r), "skills": (r["skills"] or "").split(", ") if r["skills"] else []}
            for r in rows]
    # Wrapped in an object rather than returned as a bare array on purpose:
    # n8n's HTTP Request node auto-explodes a top-level array into items, which
    # makes the downstream Split Out node's behaviour depend on the payload
    # shape. An object keeps the flow deterministic.
    return jsonify(count=len(data), data=data)


@app.post("/api/people/tags")
def api_write_tags():
    require_key()
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify(ok=False, error="expected a JSON body"), 400
    items = payload if isinstance(payload, list) else payload.get("results", [payload])

    valid = {"automation-heavy", "web-dev", "data", "hybrid", "unclear"}
    conn, updated, rejected = db(), 0, []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for item in items:
        try:
            pid = int(item["person_id"])
        except (KeyError, TypeError, ValueError):
            rejected.append({"item": item, "why": "missing/invalid person_id"})
            continue
        cat = str(item.get("category", "")).strip().lower()
        if cat not in valid:
            rejected.append({"person_id": pid, "why": f"category {cat!r} not in {sorted(valid)}"})
            continue
        try:
            conf = float(item.get("confidence", 0.0))
        except (TypeError, ValueError):
            conf = 0.0
        cur = conn.execute(
            "UPDATE person SET skill_category=?, skill_category_confidence=?, "
            "skill_category_rationale=?, skill_category_source=?, tagged_at=? "
            "WHERE person_id=?",
            (cat, max(0.0, min(1.0, conf)), str(item.get("rationale", ""))[:500],
             str(item.get("source", "n8n-llm"))[:40], now, pid))
        updated += cur.rowcount
    conn.commit()
    return jsonify(ok=True, updated=updated, rejected=rejected,
                   remaining_untagged=conn.execute(
                       "SELECT count(*) c FROM person WHERE skill_category IS NULL"
                   ).fetchone()["c"])


@app.get("/api/submissions")
def api_submissions():
    rows = db().execute("SELECT * FROM audio_submission ORDER BY submission_id DESC").fetchall()
    return jsonify([{k: v for k, v in dict(r).items() if k != "probe_json"} for r in rows])


@app.errorhandler(413)
def too_big(_e):
    return jsonify(ok=False, error=f"File larger than {MAX_UPLOAD_MB} MB."), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)),
            debug=os.environ.get("FLASK_DEBUG") == "1")
