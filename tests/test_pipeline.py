"""
End-to-end tests over the real source files.

These assert the *outcomes* the merge is supposed to produce -- particularly the
two that are easy to get wrong in opposite directions:

    over-merging  : Arjun Mehta / Deepak Nair must stay separate people
    under-merging : Isha Chopra must become one person across all three files
"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.pipeline import RAW_DIR, build  # noqa: E402


@pytest.fixture(scope="module")
def conn(tmp_path_factory):
    db = tmp_path_factory.mktemp("db") / "test.db"
    build(db, RAW_DIR, verbose=False)
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def one(conn, sql, *a):
    return conn.execute(sql, a).fetchone()


def person_named(conn, name):
    return conn.execute(
        "SELECT * FROM person WHERE full_name = ? ORDER BY person_id", (name,)).fetchall()


# ------------------------------------------------------------ counts reconcile
def test_every_source_row_is_accounted_for(conn):
    total = one(conn, "SELECT count(*) c FROM source_record")["c"]
    usable = one(conn, "SELECT count(*) c FROM source_record WHERE is_usable=1")["c"]
    quarantined = one(conn, "SELECT count(*) c FROM source_record WHERE is_usable=0")["c"]
    assert usable + quarantined == total == 105


def test_every_usable_row_belongs_to_exactly_one_person(conn):
    orphans = one(conn, "SELECT count(*) c FROM source_record sr "
                        "LEFT JOIN person_source ps USING(record_id) "
                        "WHERE sr.is_usable=1 AND ps.person_id IS NULL")["c"]
    doubled = one(conn, "SELECT count(*) c FROM (SELECT record_id FROM person_source "
                        "GROUP BY record_id HAVING count(DISTINCT person_id) > 1)")["c"]
    assert (orphans, doubled) == (0, 0)


def test_the_merge_actually_collapses_records(conn):
    rows = one(conn, "SELECT count(*) c FROM source_record WHERE is_usable=1")["c"]
    people = one(conn, "SELECT count(*) c FROM person")["c"]
    assert people < rows, "nothing was merged"
    assert one(conn, "SELECT count(*) c FROM person WHERE source_count=3")["c"] >= 15


# --------------------------------------------------------- must NOT over-merge
def test_two_different_arjun_mehtas_in_noida_are_not_merged(conn):
    """
    The planted homonym. cbnexus has Arjun Mehta on 9000000131 AND on
    9000000272; naukri has one on 9000000131; gig has one with no phone at all.
    Nothing in the data says which cbnexus row the gig row belongs to, so the
    only correct answer is to keep them apart.
    """
    rows = person_named(conn, "Arjun Mehta")
    assert len(rows) == 3, [dict(r) for r in rows]
    phones = {r["phone"] for r in rows}
    assert phones == {"9000000131", "9000000272", None}
    flagged = one(conn, "SELECT count(*) c FROM data_issue "
                        "WHERE issue_code='homonym_ambiguous_match'")["c"]
    assert flagged >= 1, "the ambiguity was resolved silently instead of reported"


def test_two_different_deepak_nairs_stay_separate(conn):
    """Same name, different email and different city -> different people."""
    rows = person_named(conn, "Deepak Nair")
    assert len(rows) == 2
    assert {r["city"] for r in rows} == {"Bengaluru", "Delhi"}


def test_no_person_ends_up_with_two_different_phone_numbers(conn):
    bad = conn.execute(
        "SELECT ps.person_id, count(DISTINCT sr.phone) n FROM person_source ps "
        "JOIN source_record sr USING(record_id) WHERE sr.phone <> '' "
        "GROUP BY 1 HAVING n > 1").fetchall()
    assert not bad, [dict(b) for b in bad]


def test_no_person_ends_up_with_two_different_email_identities(conn):
    bad = conn.execute(
        "SELECT ps.person_id, count(DISTINCT sr.email_ident) n FROM person_source ps "
        "JOIN source_record sr USING(record_id) WHERE sr.email_ident <> '' "
        "GROUP BY 1 HAVING n > 1").fetchall()
    assert not bad, [dict(b) for b in bad]


# -------------------------------------------------------- must NOT under-merge
def test_isha_chopra_is_one_person_across_all_three_files(conn):
    rows = person_named(conn, "Isha Chopra")
    assert len(rows) == 1
    p = rows[0]
    assert (p["in_naukri"], p["in_gig"], p["in_cbnexus"]) == (1, 1, 1)
    assert p["phone"] == "9000000138"
    assert p["email"] == "isha.chopra95@mailtest.example.org"
    # naukri gave the CTC, gig gave the rate, cbnexus gave the project count
    assert p["ctc_annual_inr"] and p["rate_inr_per_hour"] and p["projects_completed"]


def test_abbreviated_name_merged_into_the_full_name(conn):
    assert not person_named(conn, "R. Verma")
    rohit = person_named(conn, "Rohit Verma")
    assert len(rohit) == 1
    n = one(conn, "SELECT count(*) c FROM person_source WHERE person_id=?",
            rohit[0]["person_id"])["c"]
    assert n == 2, "the 'R. Verma' row was not attached to Rohit Verma"


def test_alias_email_duplicate_became_one_person(conn):
    rows = person_named(conn, "Nikhil Chopra")
    assert len(rows) == 1
    assert rows[0]["email"] == "nikhil.chopra70@example.com", \
        "the golden record kept the alt. alias instead of the real address"


def test_gig_and_cbnexus_only_people_are_joined_by_name_and_metro(conn):
    """These four appear in source2 and source3 but never on Naukri, so there is
    no email and no phone linking them. Name + metro is the only bridge."""
    for name in ["Manish Bhatia", "Divya Chopra", "Karan Chopra", "Vikram Mehta"]:
        rows = person_named(conn, name)
        assert len(rows) == 1, name
        p = rows[0]
        assert (p["in_gig"], p["in_cbnexus"]) == (1, 1), name
        assert p["match_confidence"] == "probable", name


# -------------------------------------------------------------- data handling
def test_corrupt_rotated_row_was_repaired_and_then_recognised_as_a_duplicate(conn):
    codes = {r["issue_code"] for r in conn.execute(
        "SELECT issue_code FROM data_issue WHERE source_id='gig' AND row_number=19")}
    assert "row_field_rotation" in codes
    assert "duplicate_row_after_repair" in codes


def test_repeated_header_and_blank_row_are_quarantined_not_ingested(conn):
    reasons = {r["quarantine_reason"] for r in conn.execute(
        "SELECT quarantine_reason FROM source_record WHERE is_usable=0")}
    assert "header_row_repeated" in reasons
    assert "blank_row" in reasons


def test_ctc_written_in_lakhs_was_converted(conn):
    p = person_named(conn, "Amit Agarwal")[0]
    assert p["ctc_annual_inr"] == 420000.0        # source said "4.2"


def test_monthly_gig_rate_was_converted_to_hourly(conn):
    p = person_named(conn, "Isha Kapoor")[0]
    assert p["rate_inr_per_hour"] == pytest.approx(15000 / 160)


def test_conflicting_compensation_signals_are_recorded_not_averaged(conn):
    n = one(conn, "SELECT count(*) c FROM field_conflict "
                  "WHERE field='compensation_signal'")["c"]
    assert n >= 1


def test_future_dated_applications_are_flagged(conn):
    n = one(conn, "SELECT count(*) c FROM data_issue WHERE issue_code='date_in_future'")["c"]
    assert n >= 1


def test_skills_are_unioned_across_sources_without_duplicates(conn):
    p = person_named(conn, "Varun Jain")[0]
    skills = [r["name"] for r in conn.execute(
        "SELECT s.name FROM person_skill ps JOIN skill s USING(skill_id) "
        "WHERE ps.person_id=?", (p["person_id"],))]
    assert len(skills) == len(set(skills))
    assert {"n8n", "FastAPI", "MongoDB"} <= set(skills)


def test_the_build_is_deterministic(tmp_path):
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    build(a, RAW_DIR, verbose=False)
    build(b, RAW_DIR, verbose=False)
    q = ("SELECT person_id, full_name, email, phone, city, match_confidence "
         "FROM person ORDER BY person_id")
    ra = sqlite3.connect(a).execute(q).fetchall()
    rb = sqlite3.connect(b).execute(q).fetchall()
    assert ra == rb
