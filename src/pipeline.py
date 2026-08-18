"""
Pipeline entry point.

    python -m src.pipeline build          # drop + rebuild db/consultbae.db
    python -m src.pipeline report         # regenerate DATA_ISSUES.md from the db
    python -m src.pipeline stats          # quick console summary

The build is deterministic: same inputs -> same database, every time. That is
why `person` can be dropped and rebuilt without touching `source_record`.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from . import normalize as N
from .ingest import ACTION, SEVERITY, ingest_all
from .match import load_records, resolve
from .merge import build_people

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "db" / "consultbae.db"
RAW_DIR = ROOT / "data" / "raw"
SCHEMA = Path(__file__).resolve().parent / "schema.sql"

# The email that carried the assignment is dated 2026-08-18; "today" for the
# purpose of flagging future-dated applications is pinned so the report is
# reproducible rather than drifting with the wall clock.
AS_OF = date(2026, 8, 18)


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def build(db_path: Path = DB_PATH, raw_dir: Path = RAW_DIR, verbose: bool = True) -> dict:
    if db_path.exists():
        db_path.unlink()
    conn = connect(db_path)
    conn.executescript(SCHEMA.read_text())

    log = ingest_all(conn, raw_dir, today=AS_OF)
    records = load_records(conn)
    uf, per_root, ambiguities = resolve(records, log)
    n_people = build_people(conn, records, uf, per_root, log)
    log.flush(conn)
    conn.commit()

    stats = summarise(conn, ambiguities)
    if verbose:
        print(render_stats(stats))
    conn.close()
    return stats


def summarise(conn: sqlite3.Connection, ambiguities: list | None = None) -> dict:
    conn.row_factory = sqlite3.Row
    q = lambda sql, *a: conn.execute(sql, a).fetchall()
    total_rows = q("SELECT count(*) c FROM source_record")[0]["c"]
    usable = q("SELECT count(*) c FROM source_record WHERE is_usable=1")[0]["c"]
    people = q("SELECT count(*) c FROM person")[0]["c"]
    return {
        "rows_read": total_rows,
        "rows_usable": usable,
        "rows_quarantined": total_rows - usable,
        "people": people,
        "collapse": total_rows - people,
        "per_source": {r["source_id"]: r["c"] for r in
                       q("SELECT source_id, count(*) c FROM source_record GROUP BY 1")},
        "by_source_count": {r["source_count"]: r["c"] for r in
                            q("SELECT source_count, count(*) c FROM person GROUP BY 1")},
        "by_confidence": {r["match_confidence"]: r["c"] for r in
                          q("SELECT match_confidence, count(*) c FROM person GROUP BY 1")},
        "three_way": q("SELECT count(*) c FROM person WHERE in_naukri=1 AND in_gig=1 "
                       "AND in_cbnexus=1")[0]["c"],
        "issues": {r["issue_code"]: r["c"] for r in
                   q("SELECT issue_code, count(*) c FROM data_issue GROUP BY 1 "
                     "ORDER BY 2 DESC")},
        "issues_total": q("SELECT count(*) c FROM data_issue")[0]["c"],
        "distinct_issue_types": q("SELECT count(DISTINCT issue_code) c FROM data_issue")[0]["c"],
        "conflicts": q("SELECT count(*) c FROM field_conflict")[0]["c"],
        "ambiguities": ambiguities or [],
    }


def render_stats(s: dict) -> str:
    lines = [
        "",
        "  ConsultBae merge pipeline",
        "  " + "-" * 52,
        f"  rows read          {s['rows_read']:>4}   {s['per_source']}",
        f"  usable / quarantined {s['rows_usable']:>2} / {s['rows_quarantined']}",
        f"  unique people      {s['people']:>4}   (collapsed {s['collapse']} rows)",
        f"  in all 3 sources   {s['three_way']:>4}",
        f"  by source count    {dict(sorted(s['by_source_count'].items()))}",
        f"  match confidence   {s['by_confidence']}",
        f"  data issues logged {s['issues_total']:>4}   "
        f"({s['distinct_issue_types']} distinct types)",
        f"  field conflicts    {s['conflicts']:>4}",
        f"  homonym blocks refused {len(s['ambiguities']):>1}",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# DATA_ISSUES.md generator (Task 4)
# --------------------------------------------------------------------------

ISSUE_TITLES = {
    "duplicate_row_exact": "Exact duplicate rows within a single file",
    "duplicate_row_after_repair": "Duplicate revealed only after repairing a corrupt row",
    "row_field_rotation": "Row with every field shifted one column right",
    "header_row_repeated": "Header row repeated in the middle of the file",
    "blank_row": "Completely blank row",
    "ctc_unit_lakhs_converted": "`Current CTC` mixes rupees and lakhs in one column",
    "rate_monthly_converted_to_hourly": "`rate` mixes INR/hour and INR/month in one column",
    "email_alias_prefix": "Same person registered twice with an `alt.` email alias",
    "name_abbreviated_given_name": "Same person stored once with an abbreviated given name",
    "homonym_ambiguous_match": "Two different people share a name and a city",
    "cross_source_field_conflict": "Sources disagree on a field for the same person",
    "date_in_future": "Application dated after the file was issued",
    "date_format_normalised": "Four different date formats in one column",
    "date_unparseable": "Date that no format could parse",
    "phone_invalid": "Phone number that is not a valid 10-digit Indian mobile",
    "phone_missing": "Source has no phone column at all",
    "email_missing": "Source has no email column at all",
    "email_malformed": "Value in an email column that is not an email",
    "city_unknown_value": "City value not in the alias map",
    "city_alias_mapped": "City aliases (Bangalore/Bengaluru, Gurgaon/Gurugram, ...)",
    "no_shared_key_between_sources": "No key is common to all three files",
    "skill_unmapped_value": "Skill string not in the canonical vocabulary",
    "status_unknown_value": "Status outside the controlled vocabulary",
    "bool_unknown_value": "Boolean outside Y/N/yes/no",
    "phone_format_normalised": "Five different phone formats",
    "name_case_normalised": "Names in ALL CAPS / lower case",
    "email_case_normalised": "Emails in ALL CAPS",
    "city_whitespace_or_case_normalised": "Trailing whitespace and inconsistent case in city",
    "status_case_normalised": "Status in mixed case (Active/active/ACTIVE)",
    "skills_missing": "No skills recorded",
    "ctc_missing": "No CTC recorded",
    "rate_missing": "No rate recorded",
    "experience_missing": "No experience recorded",
}

SEV_ORDER = {"high": 0, "medium": 1, "low": 2}


def report(db_path: Path = DB_PATH, out: Path | None = None) -> str:
    conn = connect(db_path)
    conn.row_factory = sqlite3.Row
    stats = summarise(conn)

    grouped: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in conn.execute("SELECT * FROM data_issue ORDER BY issue_id"):
        grouped[r["issue_code"]].append(r)

    order = sorted(grouped, key=lambda c: (SEV_ORDER.get(SEVERITY.get(c, "medium"), 1),
                                           -len(grouped[c]), c))

    L: list[str] = []
    L.append("# Data issues report\n")
    L.append("_Generated by `python -m src.pipeline report`. Every number below is "
             "queried from `data_issue`, not typed by hand, so it cannot drift out "
             "of sync with the code._\n")
    L.append(f"**{stats['issues_total']} issue instances across "
             f"{stats['distinct_issue_types']} distinct problem types.** "
             f"{stats['rows_read']} source rows collapsed into "
             f"**{stats['people']} unique people**; "
             f"{stats['rows_quarantined']} rows quarantined.\n")

    L.append("## Summary\n")
    L.append("| # | Severity | Problem | Instances | Where |")
    L.append("|---|---|---|---|---|")
    for i, code in enumerate(order, 1):
        rows = grouped[code]
        where = ", ".join(sorted({r["source_id"] or "cross-source" for r in rows}))
        L.append(f"| {i} | {SEVERITY.get(code, 'medium')} | "
                 f"{ISSUE_TITLES.get(code, code)} | {len(rows)} | {where} |")

    L.append("\n## Detail\n")
    for i, code in enumerate(order, 1):
        rows = grouped[code]
        L.append(f"### {i}. {ISSUE_TITLES.get(code, code)}")
        L.append(f"`{code}` &nbsp;·&nbsp; severity **{SEVERITY.get(code, 'medium')}** "
                 f"&nbsp;·&nbsp; {len(rows)} instance(s)\n")
        L.append(f"**What I did:** {ACTION.get(code, 'Flagged for review.')}\n")
        examples = rows[:4]
        if any(r["raw_value"] for r in examples):
            L.append("Examples:\n")
            for r in examples:
                loc = (f"`{r['source_id']}` row {r['row_number']}"
                       if r["source_id"] and r["row_number"] else "cross-source")
                col = f", column `{r['column_name']}`" if r["column_name"] else ""
                L.append(f"- {loc}{col} — `{(r['raw_value'] or '')[:160]}`")
            if len(rows) > 4:
                L.append(f"- …and {len(rows) - 4} more")
        L.append("")

    # conflicts
    conflicts = conn.execute(
        "SELECT fc.*, p.full_name FROM field_conflict fc "
        "JOIN person p USING(person_id) ORDER BY field, person_id").fetchall()
    L.append("## Cross-source field conflicts kept, not discarded\n")
    L.append("| Person | Field | Kept | Rejected | Why |")
    L.append("|---|---|---|---|---|")
    for c in conflicts:
        rej = ", ".join(f"{x['value']} ({x['source_id']})"
                        for x in json.loads(c["rejected_json"]))
        L.append(f"| {c['full_name']} | {c['field']} | {c['chosen_value']} "
                 f"({c['chosen_source']}) | {rej} | {c['resolution']} |")

    L.append("\n## Reconciliation\n")
    L.append("```")
    L.append(render_stats(stats).strip("\n"))
    L.append("```")

    text = "\n".join(L) + "\n"
    out = out or (ROOT / "DATA_ISSUES.md")
    out.write_text(text, encoding="utf-8")
    conn.close()
    return text


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="src.pipeline")
    ap.add_argument("command", choices=["build", "report", "stats", "all"])
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--raw", default=str(RAW_DIR))
    args = ap.parse_args(argv)

    db = Path(args.db)
    if args.command in ("build", "all"):
        build(db, Path(args.raw))
    if args.command in ("report", "all"):
        report(db)
        print(f"  wrote {ROOT / 'DATA_ISSUES.md'}\n")
    if args.command == "stats":
        conn = connect(db)
        print(render_stats(summarise(conn)))
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
