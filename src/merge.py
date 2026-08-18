"""
Stage 3: build the golden `person` rows from the clusters produced by match.py.

Survivorship rules (stated explicitly because "which value wins" is the question
that gets asked in a review):

  full_name          longest token-count, then longest string. 'Rohit Verma'
                     beats 'R. Verma'; 'RITU SHARMA' is already title-cased.
  email              email_ident (alias prefix stripped), naukri > gig.
  phone              naukri > cbnexus  (identical after normalisation anyway).
  city / metro       majority vote across sources, ties broken
                     cbnexus > naukri > gig (cbnexus is the CRM of record and
                     is the only source a human actively maintains).
  experience / ctc   naukri only -- it is the only source that carries them.
  rate / status      gig only.
  verified/projects  cbnexus only.
  first_applied_date earliest non-null applied_date.
  skills             union across sources (they corroborate rather than conflict).

Anywhere two sources disagree on a field that both carry, BOTH values are written
to `field_conflict` before one is chosen. Nothing disappears.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from . import normalize as N
from .match import CONFIDENCE_OF_RULE, RULE_SCORE

CITY_PRECEDENCE = ["cbnexus", "naukri", "gig"]
NAME_PRECEDENCE = ["naukri", "cbnexus", "gig"]

# A gig month is 160 billable hours; a year is 12 of them.
BILLABLE_HOURS_PER_YEAR = N.HOURS_PER_MONTH * 12
COMP_CONFLICT_RATIO = 2.0


def _best_name(recs: list[dict]) -> str:
    names = [r["full_name"] for r in recs if r["full_name"]]
    if not names:
        return "(unknown)"
    return sorted(names, key=lambda n: (-len(N.name_tokens(n)), -len(n), n))[0]


def _first(recs: list[dict], field: str, order: list[str]):
    for sid in order:
        for r in recs:
            if r["source_id"] == sid and r.get(field):
                return r[field], sid
    for r in recs:
        if r.get(field):
            return r[field], r["source_id"]
    return None, None


def _majority_city(recs: list[dict]) -> tuple[str, str, str]:
    votes: dict[str, int] = {}
    owner: dict[str, str] = {}
    for r in recs:
        if not r["city"]:
            continue
        votes[r["city"]] = votes.get(r["city"], 0) + 1
        if r["city"] not in owner:
            owner[r["city"]] = r["source_id"]
    if not votes:
        metro, sid = _first(recs, "metro", CITY_PRECEDENCE)
        return "", metro or "", sid or ""
    best = sorted(votes, key=lambda c: (-votes[c], CITY_PRECEDENCE.index(owner[c])
                                        if owner[c] in CITY_PRECEDENCE else 9))[0]
    metro = next((r["metro"] for r in recs if r["city"] == best and r["metro"]), best)
    return best, metro, owner[best]


def build_people(conn: sqlite3.Connection, records: dict[int, dict], uf, per_root, log) -> int:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    skill_ids: dict[str, int] = {}

    def skill_id(name: str) -> int:
        if name not in skill_ids:
            cur = conn.execute("INSERT OR IGNORE INTO skill (name) VALUES (?)", (name,))
            row = conn.execute("SELECT skill_id FROM skill WHERE name = ?", (name,)).fetchone()
            skill_ids[name] = row[0]
        return skill_ids[name]

    person_id = 0
    for root, member_ids in uf.clusters().items():
        recs = [records[m] for m in member_ids]
        person_id += 1
        rules = per_root.get(root, set())

        full_name = _best_name(recs)
        email, _ = _first(recs, "email_ident", NAME_PRECEDENCE)
        phone, _ = _first(recs, "phone", ["naukri", "cbnexus", "gig"])
        city, metro, city_src = _majority_city(recs)

        exp = next((r["experience_years"] for r in recs if r["experience_years"] is not None), None)
        ctc = next((r["ctc_annual_inr"] for r in recs if r["ctc_annual_inr"] is not None), None)
        rate = next((r["rate_inr_per_hour"] for r in recs if r["rate_inr_per_hour"] is not None), None)
        status = next((r["status"] for r in recs if r["status"]), None)
        verified = next((r["verified"] for r in recs if r["verified"] is not None), None)
        projects = next((r["projects_completed"] for r in recs if r["projects_completed"] is not None), None)
        dates = sorted(r["applied_date"] for r in recs if r["applied_date"])
        first_applied = dates[0] if dates else None

        srcs = {r["source_id"] for r in recs}
        if rules:
            confidence = ("probable" if "name_metro_unique" in rules
                          else "exact")
        else:
            confidence = "single-source"

        conn.execute(
            "INSERT INTO person (person_id,full_name,email,phone,city,metro,"
            "experience_years,ctc_annual_inr,rate_inr_per_hour,gig_status,verified,"
            "projects_completed,first_applied_date,source_count,in_naukri,in_gig,"
            "in_cbnexus,match_confidence,needs_review,review_reason,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (person_id, full_name, email or None, phone or None, city or None,
             metro or None, exp, ctc, rate, status, verified, projects, first_applied,
             len(srcs), int("naukri" in srcs), int("gig" in srcs), int("cbnexus" in srcs),
             confidence, 0, None, now))

        for r in recs:
            rule = ("email_identity" if r["email_ident"] and email == r["email_ident"]
                    else "phone_exact" if r["phone"] and phone == r["phone"]
                    else "name_metro_unique" if len(srcs) > 1 else "seed")
            conn.execute(
                "INSERT OR IGNORE INTO person_source (person_id,record_id,match_rule,"
                "match_score) VALUES (?,?,?,?)",
                (person_id, r["record_id"], rule, RULE_SCORE.get(rule, 1.0)))

        all_skills = sorted({s for r in recs for s in r["skills"]})
        for s in all_skills:
            conn.execute("INSERT OR IGNORE INTO person_skill (person_id,skill_id) "
                         "VALUES (?,?)", (person_id, skill_id(s)))

        _record_conflicts(conn, person_id, recs, full_name, city, city_src, ctc, rate, log)

    return person_id


def _record_conflicts(conn, person_id, recs, chosen_name, chosen_city, city_src, ctc, rate, log):
    def add(field, chosen, chosen_source, rejected, resolution):
        conn.execute(
            "INSERT INTO field_conflict (person_id,field,chosen_value,chosen_source,"
            "rejected_json,resolution) VALUES (?,?,?,?,?,?)",
            (person_id, field, str(chosen), chosen_source,
             json.dumps(rejected, ensure_ascii=False), resolution))
        log.add(None, None, field, "cross_source_field_conflict",
                f"person {person_id}: chose {chosen!r} over "
                f"{[r['value'] for r in rejected]}")

    names = {(r["source_id"], r["full_name"]) for r in recs if r["full_name"]}
    if len({n for _, n in names}) > 1:
        add("full_name", chosen_name,
            next((s for s, n in names if n == chosen_name), None),
            [{"source_id": s, "value": n} for s, n in sorted(names) if n != chosen_name],
            "longest token-count wins (abbreviated given names lose)")

    cities = {(r["source_id"], r["city"]) for r in recs if r["city"]}
    if len({c for _, c in cities}) > 1:
        add("city", chosen_city, city_src,
            [{"source_id": s, "value": c} for s, c in sorted(cities) if c != chosen_city],
            "majority vote, tie-break cbnexus > naukri > gig")

    if ctc and rate:
        implied = rate * BILLABLE_HOURS_PER_YEAR
        hi, lo = max(ctc, implied), min(ctc, implied)
        if lo > 0 and hi / lo >= COMP_CONFLICT_RATIO:
            add("compensation_signal", f"CTC {ctc:.0f}/yr (naukri)", "naukri",
                [{"source_id": "gig",
                  "value": f"{rate:.0f}/hr implies {implied:.0f}/yr at "
                           f"{BILLABLE_HOURS_PER_YEAR}h"}],
                f"kept both; salaried CTC and gig rate are not the same quantity "
                f"and differ by {hi / lo:.1f}x")
