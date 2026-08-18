"""
Stage 1 of the pipeline: read the three CSVs into `source_record`, logging every
data quality problem into `data_issue` as it goes.

Nothing is dropped silently. A row that cannot be used is still inserted, with
is_usable = 0 and a quarantine_reason, so the counts always reconcile:

    rows in file == usable rows + quarantined rows
"""
from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

from . import normalize as N

# Severity for each issue code. Used by the generated report so the reader can
# see at a glance what actually threatens the merge vs what is cosmetic.
SEVERITY = {
    "duplicate_row_exact": "high",
    "duplicate_row_after_repair": "high",
    "row_field_rotation": "high",
    "header_row_repeated": "high",
    "blank_row": "high",
    "ctc_unit_lakhs_converted": "high",
    "rate_monthly_converted_to_hourly": "high",
    "email_alias_prefix": "high",
    "name_abbreviated_given_name": "high",
    "homonym_ambiguous_match": "high",
    "cross_source_field_conflict": "high",
    "date_in_future": "medium",
    "date_format_normalised": "medium",
    "date_unparseable": "medium",
    "phone_invalid": "medium",
    "phone_missing": "medium",
    "email_missing": "medium",
    "email_malformed": "medium",
    "city_unknown_value": "medium",
    "city_alias_mapped": "medium",
    "no_shared_key_between_sources": "medium",
    "skill_unmapped_value": "medium",
    "status_unknown_value": "medium",
    "bool_unknown_value": "medium",
    "phone_format_normalised": "low",
    "name_case_normalised": "low",
    "email_case_normalised": "low",
    "city_whitespace_or_case_normalised": "low",
    "status_case_normalised": "low",
    "skills_missing": "low",
    "ctc_missing": "low",
    "rate_missing": "low",
    "experience_missing": "low",
}

ACTION = {
    "duplicate_row_exact": "Second occurrence quarantined; only one source_record kept.",
    "duplicate_row_after_repair": "Repaired row was identical to an earlier row; quarantined as duplicate.",
    "row_field_rotation": "Fields were rotated back into the correct columns, then re-parsed.",
    "header_row_repeated": "Row quarantined; it is a repeated header, not a person.",
    "blank_row": "Row quarantined; no data present.",
    "ctc_unit_lakhs_converted": "Value < 1000 read as lakhs and multiplied by 100000; original kept in raw_json.",
    "rate_monthly_converted_to_hourly": "Monthly rate divided by 160 billable hours to get INR/hour; original unit stored.",
    "email_alias_prefix": "Alias prefix stripped to derive email_ident, which is what identity matching uses.",
    "name_abbreviated_given_name": "Matched to the full name via same-surname + initial-prefix rule.",
    "homonym_ambiguous_match": "NOT merged. Two distinct people share name+city; merging would corrupt both.",
    "cross_source_field_conflict": "Both values retained in field_conflict; golden value chosen by source precedence.",
    "date_in_future": "Kept, flagged. Application date is after the file was issued.",
    "date_format_normalised": "Parsed to ISO 8601; the detected format is stored per row.",
    "date_unparseable": "Left NULL and flagged.",
    "phone_invalid": "Left NULL; row can still match on email.",
    "phone_missing": "Left NULL; this source has no phone column at all.",
    "email_missing": "Left NULL; this source has no email column at all.",
    "email_malformed": "Left NULL and flagged.",
    "city_unknown_value": "Title-cased and kept as-is; not used for blocking.",
    "city_alias_mapped": "Mapped to canonical city + metro grouping.",
    "no_shared_key_between_sources": "Handled by the third matching pass (name + metro), gated on uniqueness.",
    "skill_unmapped_value": "Title-cased and kept; add to _SKILL_CANON to canonicalise.",
    "status_unknown_value": "Left NULL and flagged.",
    "bool_unknown_value": "Left NULL and flagged.",
    "phone_format_normalised": "Reduced to bare 10-digit subscriber number.",
    "name_case_normalised": "Title-cased for display; matching uses a case-insensitive key.",
    "email_case_normalised": "Lower-cased.",
    "city_whitespace_or_case_normalised": "Whitespace collapsed and case normalised.",
    "status_case_normalised": "Lower-cased to a controlled vocabulary.",
    "skills_missing": "Empty skill list.",
    "ctc_missing": "Left NULL.",
    "rate_missing": "Left NULL.",
    "experience_missing": "Left NULL.",
}

SOURCES = {
    "naukri": {
        "filename": "source1_naukri_applicants.csv",
        "system_name": "Naukri job applications",
        "header": ["Full Name", "Email", "Phone", "City", "Experience (Years)",
                   "Current CTC", "Applied Date", "Skills"],
    },
    "gig": {
        "filename": "source2_gig_workers.csv",
        "system_name": "Gig worker roster",
        "header": ["email_id", "worker_name", "rate", "location", "status", "skill_tags"],
    },
    "cbnexus": {
        "filename": "source3_cbnexus_contacts.csv",
        "system_name": "CBNexus contacts",
        "header": ["Name", "Phone Number", "City", "Verified", "Projects Completed"],
    },
}


class IssueLog:
    def __init__(self) -> None:
        self.rows: list[tuple] = []

    def add(self, source_id, row_number, column, code, raw_value):
        if not code:
            return
        self.rows.append((
            source_id, row_number, column, code,
            None if raw_value is None else str(raw_value)[:200],
            ACTION.get(code, "Flagged for review."),
            SEVERITY.get(code, "medium"),
        ))

    def flush(self, conn: sqlite3.Connection) -> None:
        conn.executemany(
            "INSERT INTO data_issue (source_id,row_number,column_name,issue_code,"
            "raw_value,action_taken,severity) VALUES (?,?,?,?,?,?,?)", self.rows)


# --------------------------------------------------------------------------
# row-level repair
# --------------------------------------------------------------------------

def looks_like_email(v: str) -> bool:
    return bool(v) and "@" in v and "." in v.split("@")[-1]


def repair_rotation(row: list[str], header: list[str]) -> tuple[list[str], bool]:
    """
    source2 row 19 is field-rotated:

        "react, javascript, mysql",ISHA.CHOPRA95@...,Isha Chopra,1406/hr,Pune,active

    i.e. every value shifted one position right. Detect by "the email column
    does not hold an email but some other column does", then rotate back.
    """
    if len(row) != len(header) or looks_like_email(row[0]):
        return row, False
    idx = next((i for i, v in enumerate(row) if looks_like_email(v)), None)
    if idx is None or idx == 0:
        return row, False
    rotated = row[idx:] + row[:idx]
    if looks_like_email(rotated[0]):
        return rotated, True
    return row, False


def is_blank(row: list[str]) -> bool:
    return all(not N.squash(v) for v in row)


def is_header_repeat(row: list[str], header: list[str]) -> bool:
    return [N.squash(v).lower() for v in row] == [h.lower() for h in header]


# --------------------------------------------------------------------------
# per-source row builders
# --------------------------------------------------------------------------

def build_naukri(row: dict, rn: int, log: IssueLog, today: date) -> dict:
    sid = "naukri"
    name, n_note = N.clean_name(row["Full Name"])
    log.add(sid, rn, "Full Name", n_note, row["Full Name"])

    email, e_note = N.clean_email(row["Email"])
    log.add(sid, rn, "Email", e_note, row["Email"])
    ident = N.email_identity(email)
    if ident and ident != email:
        log.add(sid, rn, "Email", "email_alias_prefix", row["Email"])

    phone, p_note = N.clean_phone(row["Phone"])
    log.add(sid, rn, "Phone", p_note, row["Phone"])

    city, metro, c_note = N.clean_city(row["City"])
    log.add(sid, rn, "City", c_note, row["City"])

    exp, x_note = N.clean_float(row["Experience (Years)"], field="experience")
    log.add(sid, rn, "Experience (Years)", x_note, row["Experience (Years)"])

    ctc, ctc_unit, ctc_note = N.clean_ctc(row["Current CTC"])
    log.add(sid, rn, "Current CTC", ctc_note, row["Current CTC"])

    d, dfmt, d_note = N.clean_date(row["Applied Date"], today=today)
    log.add(sid, rn, "Applied Date", d_note, row["Applied Date"])

    skills, s_note = N.clean_skills(row["Skills"])
    log.add(sid, rn, "Skills", s_note, row["Skills"])

    return dict(full_name=name, name_key=N.name_key(name), email=email,
                email_ident=ident, phone=phone, city=city, metro=metro,
                experience_years=exp, ctc_annual_inr=ctc, ctc_unit_detected=ctc_unit,
                applied_date=d, date_format_detected=dfmt,
                rate_inr_per_hour=None, rate_unit_detected=None,
                status=None, verified=None, projects_completed=None,
                skills_json=json.dumps(skills))


def build_gig(row: dict, rn: int, log: IssueLog, today: date) -> dict:
    sid = "gig"
    name, n_note = N.clean_name(row["worker_name"])
    log.add(sid, rn, "worker_name", n_note, row["worker_name"])

    email, e_note = N.clean_email(row["email_id"])
    log.add(sid, rn, "email_id", e_note, row["email_id"])
    ident = N.email_identity(email)
    if ident and ident != email:
        log.add(sid, rn, "email_id", "email_alias_prefix", row["email_id"])

    city, metro, c_note = N.clean_city(row["location"])
    log.add(sid, rn, "location", c_note, row["location"])

    rate, r_unit, r_note = N.clean_rate(row["rate"])
    log.add(sid, rn, "rate", r_note, row["rate"])

    status, st_note = N.clean_status(row["status"])
    log.add(sid, rn, "status", st_note, row["status"])

    skills, s_note = N.clean_skills(row["skill_tags"])
    log.add(sid, rn, "skill_tags", s_note, row["skill_tags"])

    log.add(sid, rn, "(table)", "phone_missing", "no phone column in this source")

    return dict(full_name=name, name_key=N.name_key(name), email=email,
                email_ident=ident, phone="", city=city, metro=metro,
                experience_years=None, ctc_annual_inr=None, ctc_unit_detected=None,
                applied_date=None, date_format_detected=None,
                rate_inr_per_hour=rate, rate_unit_detected=r_unit,
                status=status, verified=None, projects_completed=None,
                skills_json=json.dumps(skills))


def build_cbnexus(row: dict, rn: int, log: IssueLog, today: date) -> dict:
    sid = "cbnexus"
    name, n_note = N.clean_name(row["Name"])
    log.add(sid, rn, "Name", n_note, row["Name"])

    phone, p_note = N.clean_phone(row["Phone Number"])
    log.add(sid, rn, "Phone Number", p_note, row["Phone Number"])

    city, metro, c_note = N.clean_city(row["City"])
    log.add(sid, rn, "City", c_note, row["City"])

    verified, v_note = N.clean_bool(row["Verified"])
    log.add(sid, rn, "Verified", v_note, row["Verified"])

    projects, pr_note = N.clean_int(row["Projects Completed"], field="projects")
    log.add(sid, rn, "Projects Completed", pr_note, row["Projects Completed"])

    log.add(sid, rn, "(table)", "email_missing", "no email column in this source")

    return dict(full_name=name, name_key=N.name_key(name), email="", email_ident="",
                phone=phone, city=city, metro=metro,
                experience_years=None, ctc_annual_inr=None, ctc_unit_detected=None,
                applied_date=None, date_format_detected=None,
                rate_inr_per_hour=None, rate_unit_detected=None,
                status=None, verified=verified, projects_completed=projects,
                skills_json=json.dumps([]))


BUILDERS = {"naukri": build_naukri, "gig": build_gig, "cbnexus": build_cbnexus}


# --------------------------------------------------------------------------

def ingest_all(conn: sqlite3.Connection, raw_dir: Path, today: date | None = None) -> IssueLog:
    today = today or date.today()
    log = IssueLog()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for source_id, spec in SOURCES.items():
        path = raw_dir / spec["filename"]
        raw_bytes = path.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()

        with path.open(newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.reader(fh))

        header, body = rows[0], rows[1:]
        # Registered up front so source_record's FK is satisfied; row_count is
        # corrected once the file has actually been walked.
        conn.execute(
            "INSERT OR REPLACE INTO source_file (source_id,filename,system_name,"
            "loaded_at,row_count,sha256) VALUES (?,?,?,?,0,?)",
            (source_id, spec["filename"], spec["system_name"], now, sha))

        seen_fingerprints: dict[str, int] = {}
        row_number = 0
        inserted = 0

        for raw_row in body:
            if not raw_row:
                continue
            row_number += 1
            raw_json = json.dumps(raw_row, ensure_ascii=False)

            if is_blank(raw_row):
                log.add(source_id, row_number, None, "blank_row", "")
                _insert_quarantined(conn, source_id, row_number, raw_json, "blank_row")
                inserted += 1
                continue

            if is_header_repeat(raw_row, header):
                log.add(source_id, row_number, None, "header_row_repeated", ",".join(raw_row[:3]))
                _insert_quarantined(conn, source_id, row_number, raw_json, "header_row_repeated")
                inserted += 1
                continue

            row_vals, rotated = (raw_row, False)
            if source_id == "gig":
                row_vals, rotated = repair_rotation(raw_row, header)
                if rotated:
                    log.add(source_id, row_number, None, "row_field_rotation", ",".join(raw_row[:2]))

            if len(row_vals) != len(header):
                log.add(source_id, row_number, None, "row_field_rotation",
                        f"{len(row_vals)} fields, expected {len(header)}")
                _insert_quarantined(conn, source_id, row_number, raw_json, "column_count_mismatch")
                inserted += 1
                continue

            rec = BUILDERS[source_id](dict(zip(header, row_vals)), row_number, log, today)

            # Exact-duplicate detection on the normalised identity + payload.
            fp = "|".join([rec["name_key"], rec["email_ident"], rec["phone"],
                           rec["city"], str(rec["ctc_annual_inr"]),
                           str(rec["rate_inr_per_hour"]), rec["skills_json"]])
            if fp in seen_fingerprints:
                code = "duplicate_row_after_repair" if rotated else "duplicate_row_exact"
                log.add(source_id, row_number, None, code,
                        f"identical to row {seen_fingerprints[fp]}: {rec['full_name']}")
                _insert_quarantined(conn, source_id, row_number, raw_json,
                                    f"{code}_of_row_{seen_fingerprints[fp]}")
                inserted += 1
                continue
            seen_fingerprints[fp] = row_number

            cols = ["source_id", "row_number", "raw_json"] + list(rec)
            vals = [source_id, row_number, raw_json] + list(rec.values())
            conn.execute(
                f"INSERT INTO source_record ({','.join(cols)}) "
                f"VALUES ({','.join('?' * len(cols))})", vals)
            inserted += 1

        conn.execute("UPDATE source_file SET row_count = ? WHERE source_id = ?",
                     (inserted, source_id))

    _log_structural_gaps(log)
    return log


def _insert_quarantined(conn, source_id, row_number, raw_json, reason):
    conn.execute(
        "INSERT INTO source_record (source_id,row_number,raw_json,is_usable,"
        "quarantine_reason,skills_json) VALUES (?,?,?,0,?,'[]')",
        (source_id, row_number, raw_json, reason))


def _log_structural_gaps(log: IssueLog) -> None:
    log.add("gig", None, "(schema)", "no_shared_key_between_sources",
            "source2 has email but no phone; source3 has phone but no email -> "
            "no key joins them directly")
    log.add("cbnexus", None, "(schema)", "no_shared_key_between_sources",
            "source3 has phone but no email; source2 has email but no phone -> "
            "no key joins them directly")
