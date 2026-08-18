-- =========================================================================
--  ConsultBae unified people database
--
--  Design notes (the "why", since this is what gets defended on the call):
--
--  1. `source_record` is an immutable, append-only landing table. Every row of
--     every CSV lands here exactly once, with its raw text preserved alongside
--     the normalised value. Nothing is ever destroyed, so any merge decision
--     can be reversed or re-audited without re-reading the CSVs.
--
--  2. `person` is the golden record. It is DERIVED -- `pipeline.py` can drop
--     and rebuild it from `source_record` at any time and get a byte-identical
--     result. Deterministic, so re-running is safe.
--
--  3. `person_source` is the many-to-many bridge that records WHY a source row
--     was attached to a person (which rule fired, with what confidence). This
--     is the table an evaluator should look at first.
--
--  4. Skills are a proper junction table, not a comma string, because the n8n
--     tagger and any future search both need to filter on them.
--
--  5. `audio_submission` is written by the Flask app in Task 3 and points at
--     `person`, so an audio upload from a known worker attaches to the same
--     merged identity rather than creating a fourth silo.
-- =========================================================================

PRAGMA foreign_keys = ON;

-- ------------------------------------------------------------------ sources
CREATE TABLE IF NOT EXISTS source_file (
    source_id     TEXT PRIMARY KEY,          -- 'naukri' | 'gig' | 'cbnexus'
    filename      TEXT NOT NULL,
    system_name   TEXT NOT NULL,
    loaded_at     TEXT NOT NULL,
    row_count     INTEGER NOT NULL,
    sha256        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_record (
    record_id     INTEGER PRIMARY KEY,
    source_id     TEXT NOT NULL REFERENCES source_file(source_id),
    row_number    INTEGER NOT NULL,          -- 1-based line in the CSV, header excluded
    raw_json      TEXT NOT NULL,             -- the untouched row, for audit

    -- normalised identity fields
    full_name     TEXT,
    name_key      TEXT,
    email         TEXT,
    email_ident   TEXT,                      -- alias-collapsed email
    phone         TEXT,                      -- bare 10-digit
    city          TEXT,
    metro         TEXT,

    -- normalised payload fields (sparse: each source fills what it has)
    experience_years   REAL,
    ctc_annual_inr     REAL,
    ctc_unit_detected  TEXT,
    applied_date       TEXT,
    date_format_detected TEXT,
    rate_inr_per_hour  REAL,
    rate_unit_detected TEXT,
    status             TEXT,
    verified           INTEGER,
    projects_completed INTEGER,
    skills_json        TEXT,

    is_usable     INTEGER NOT NULL DEFAULT 1, -- 0 = quarantined (blank/corrupt/header)
    quarantine_reason TEXT,
    UNIQUE (source_id, row_number)
);

CREATE INDEX IF NOT EXISTS ix_sr_email ON source_record(email_ident);
CREATE INDEX IF NOT EXISTS ix_sr_phone ON source_record(phone);
CREATE INDEX IF NOT EXISTS ix_sr_name  ON source_record(name_key);

-- ------------------------------------------------------------- golden record
CREATE TABLE IF NOT EXISTS person (
    person_id     INTEGER PRIMARY KEY,
    full_name     TEXT NOT NULL,
    email         TEXT,
    phone         TEXT,
    city          TEXT,
    metro         TEXT,

    experience_years   REAL,
    ctc_annual_inr     REAL,
    rate_inr_per_hour  REAL,
    gig_status         TEXT,
    verified           INTEGER,
    projects_completed INTEGER,
    first_applied_date TEXT,

    skill_category     TEXT,   -- written back by the n8n LLM tagger (Task 2)
    skill_category_confidence REAL,
    skill_category_rationale  TEXT,
    skill_category_source     TEXT,  -- 'n8n-llm' | 'rule-fallback'
    tagged_at          TEXT,

    source_count       INTEGER NOT NULL DEFAULT 0,
    in_naukri          INTEGER NOT NULL DEFAULT 0,
    in_gig             INTEGER NOT NULL DEFAULT 0,
    in_cbnexus         INTEGER NOT NULL DEFAULT 0,
    match_confidence   TEXT,    -- 'exact' | 'strong' | 'probable'
    needs_review       INTEGER NOT NULL DEFAULT 0,
    review_reason      TEXT,
    created_at         TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_person_email ON person(email) WHERE email IS NOT NULL AND email <> '';
CREATE UNIQUE INDEX IF NOT EXISTS ux_person_phone ON person(phone) WHERE phone IS NOT NULL AND phone <> '';

CREATE TABLE IF NOT EXISTS person_source (
    person_id     INTEGER NOT NULL REFERENCES person(person_id) ON DELETE CASCADE,
    record_id     INTEGER NOT NULL REFERENCES source_record(record_id),
    match_rule    TEXT NOT NULL,   -- which rule attached this row
    match_score   REAL NOT NULL,
    PRIMARY KEY (person_id, record_id)
);

-- ------------------------------------------------------------------- skills
CREATE TABLE IF NOT EXISTS skill (
    skill_id      INTEGER PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS person_skill (
    person_id     INTEGER NOT NULL REFERENCES person(person_id) ON DELETE CASCADE,
    skill_id      INTEGER NOT NULL REFERENCES skill(skill_id),
    PRIMARY KEY (person_id, skill_id)
);

-- --------------------------------------------------------- conflicts + issues
-- Where two sources disagree on the same field for the same person we keep BOTH
-- and record the disagreement rather than silently picking one.
CREATE TABLE IF NOT EXISTS field_conflict (
    conflict_id   INTEGER PRIMARY KEY,
    person_id     INTEGER NOT NULL REFERENCES person(person_id) ON DELETE CASCADE,
    field         TEXT NOT NULL,
    chosen_value  TEXT,
    chosen_source TEXT,
    rejected_json TEXT NOT NULL,   -- [{source_id, value}, ...]
    resolution    TEXT NOT NULL    -- which precedence rule decided it
);

CREATE TABLE IF NOT EXISTS data_issue (
    issue_id      INTEGER PRIMARY KEY,
    source_id     TEXT,
    row_number    INTEGER,
    column_name   TEXT,
    issue_code    TEXT NOT NULL,
    raw_value     TEXT,
    action_taken  TEXT NOT NULL,
    severity      TEXT NOT NULL   -- 'high' | 'medium' | 'low'
);

CREATE INDEX IF NOT EXISTS ix_issue_code ON data_issue(issue_code);

-- ---------------------------------------------------------------- Task 3: audio
CREATE TABLE IF NOT EXISTS audio_submission (
    submission_id      INTEGER PRIMARY KEY,
    person_id          INTEGER REFERENCES person(person_id),   -- NULL = new/unknown worker
    matched_by         TEXT,                                   -- 'phone' | 'name+phone' | 'new-person'
    submitted_name     TEXT NOT NULL,
    submitted_phone    TEXT NOT NULL,
    submitted_phone_raw TEXT NOT NULL,

    stored_filename    TEXT NOT NULL,
    original_filename  TEXT,
    mime_type          TEXT,
    file_size_bytes    INTEGER NOT NULL,
    sha256             TEXT NOT NULL,
    capture_method     TEXT NOT NULL,   -- 'browser-record' | 'file-upload'

    -- required extracted properties
    duration_seconds   REAL,
    sample_rate_hz     INTEGER,
    sample_rate_khz    REAL,
    bitrate_kbps       REAL,
    loudness_dbfs      REAL,   -- mean RMS level, dBFS  (ffmpeg volumedetect/astats)
    loudness_lufs      REAL,   -- EBU R128 integrated loudness (ebur128)

    -- bonus: quality estimate
    peak_dbfs          REAL,
    noise_floor_dbfs   REAL,
    est_snr_db         REAL,
    clipping_pct       REAL,
    silence_pct        REAL,
    quality_score      INTEGER,   -- 0-100
    quality_label      TEXT,      -- 'good' | 'usable' | 'poor'
    quality_flags_json TEXT,

    codec              TEXT,
    channels           INTEGER,
    probe_json         TEXT,
    extraction_error   TEXT,
    created_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_audio_person ON audio_submission(person_id);

-- ------------------------------------------------------------------- views
CREATE VIEW IF NOT EXISTS v_person_full AS
SELECT p.*,
       (SELECT group_concat(s.name, ', ')
          FROM person_skill ps JOIN skill s ON s.skill_id = ps.skill_id
         WHERE ps.person_id = p.person_id) AS skills,
       (SELECT count(*) FROM audio_submission a WHERE a.person_id = p.person_id) AS audio_count
  FROM person p;

CREATE VIEW IF NOT EXISTS v_merge_audit AS
SELECT p.person_id, p.full_name, p.match_confidence, p.needs_review, p.review_reason,
       sr.source_id, sr.row_number, ps.match_rule, ps.match_score,
       sr.full_name AS source_name, sr.email, sr.phone, sr.city
  FROM person p
  JOIN person_source ps ON ps.person_id = p.person_id
  JOIN source_record sr ON sr.record_id = ps.record_id
 ORDER BY p.person_id, sr.source_id;
