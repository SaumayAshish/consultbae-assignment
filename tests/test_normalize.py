"""Unit tests for the field normalisers.

These are not decorative. Each one pins down a decision that is arguable, so
that if someone changes the rule the test tells them what they broke.
"""
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import normalize as N  # noqa: E402


# ------------------------------------------------------------------ phones
@pytest.mark.parametrize("raw", [
    "+919000000254", "919000000254", "09000000254", "9000000254",
    "+91-9000000254", " 9000000254 ", "+91 90000 00254",
])
def test_every_observed_phone_format_reduces_to_the_same_number(raw):
    assert N.clean_phone(raw)[0] == "9000000254"


def test_phone_that_is_not_an_indian_mobile_is_rejected_not_guessed():
    assert N.clean_phone("12345")[0] == ""
    assert N.clean_phone("12345")[1] == "phone_invalid"
    assert N.clean_phone("1000000254")[0] == ""      # leading 1 is not a mobile


# ------------------------------------------------------------------ emails
def test_alias_prefix_is_stripped_for_identity_but_the_raw_value_still_parses():
    assert N.clean_email("alt.nikhil.chopra70@example.com")[0] == \
        "alt.nikhil.chopra70@example.com"
    assert N.email_identity("alt.nikhil.chopra70@example.com") == \
        "nikhil.chopra70@example.com"


def test_uppercase_email_is_the_same_identity():
    a, _ = N.clean_email("ISHA.CHOPRA95@MAILTEST.EXAMPLE.ORG")
    b, _ = N.clean_email("isha.chopra95@mailtest.example.org")
    assert a == b == "isha.chopra95@mailtest.example.org"


def test_a_skill_list_in_the_email_column_is_not_an_email():
    assert N.clean_email("react, javascript, mysql")[0] == ""


# ------------------------------------------------------------------- names
def test_abbreviated_given_name_matches_the_full_name():
    assert N.initial_compatible("R. Verma", "Rohit Verma")
    assert N.initial_compatible("Rohit Verma", "R. Verma")


def test_different_people_with_the_same_surname_do_not_match():
    assert not N.initial_compatible("Rahul Verma", "Rohit Verma")
    assert not N.initial_compatible("R. Verma", "R. Sharma")


def test_case_variants_produce_one_key():
    assert N.name_key("RITU SHARMA ") == N.name_key("Ritu Sharma") == "ritu sharma"


# ------------------------------------------------------------------ cities
@pytest.mark.parametrize("raw,city,metro", [
    ("Bengaluru", "Bengaluru", "Bengaluru"),
    ("bangalore", "Bengaluru", "Bengaluru"),
    ("GURGAON", "Gurugram", "Delhi NCR"),
    ("gurugram ", "Gurugram", "Delhi NCR"),
    ("NOIDA", "Noida", "Delhi NCR"),
    ("new delhi", "Delhi", "Delhi NCR"),
    ("Delhi NCR", "", "Delhi NCR"),     # not resolvable to one city -- say so
])
def test_city_aliases_collapse_but_ncr_stays_honest(raw, city, metro):
    got_city, got_metro, _ = N.clean_city(raw)
    assert (got_city, got_metro) == (city, metro)


# ------------------------------------------------------------------- dates
@pytest.mark.parametrize("raw,iso", [
    ("2026-07-13", "2026-07-13"),
    ("13-07-2026", "2026-07-13"),
    ("07/13/2026", "2026-07-13"),     # mm/dd -- 13 cannot be a month
    ("13 Jul 2026", "2026-07-13"),
    ("7 Jul 2026", "2026-07-07"),
])
def test_all_four_date_formats_land_on_the_same_calendar(raw, iso):
    assert N.clean_date(raw)[0] == iso


def test_the_slash_format_is_us_order_because_the_file_proves_it():
    """
    source1 contains '07/13/2026'. 13 is not a month, so the slash format in
    this file must be mm/dd/yyyy. That single row settles the otherwise
    ambiguous '07/03/2026', which is therefore 3 July, not 7 March.
    """
    assert N.clean_date("07/13/2026")[0] == "2026-07-13"
    assert N.clean_date("07/03/2026")[0] == "2026-07-03"


def test_future_dated_application_is_flagged_not_dropped():
    iso, _, note = N.clean_date("22-08-2026", today=date(2026, 8, 18))
    assert iso == "2026-08-22"
    assert note == "date_in_future"


def test_nonsense_date_is_reported_rather_than_guessed():
    assert N.clean_date("32-13-2026")[2] == "date_unparseable"


# ------------------------------------------------------------------- money
def test_ctc_in_lakhs_and_in_rupees_end_up_on_the_same_scale():
    assert N.clean_ctc("4.2")[0] == 420000.0
    assert N.clean_ctc("11.9")[0] == 1190000.0
    assert N.clean_ctc("417964")[0] == 417964.0


def test_the_lakh_threshold_separates_the_two_populations_in_the_real_file():
    """Largest lakh-style value in source1 is 11.9; smallest rupee-style is
    327287. A threshold of 1000 sits comfortably between them."""
    assert N.clean_ctc("11.9")[1] == "lakhs"
    assert N.clean_ctc("327287")[1] == "rupees"


def test_hourly_and_monthly_rates_are_comparable_after_normalisation():
    assert N.clean_rate("1415/hr")[0] == 1415.0
    assert N.clean_rate("15k/month")[0] == pytest.approx(15000 / 160)
    assert N.clean_rate("15k/month")[2] == "rate_monthly_converted_to_hourly"


def test_unparseable_rate_is_not_silently_zero():
    assert N.clean_rate("negotiable") == (None, None, "rate_unparseable")


# ------------------------------------------------------------------ skills
def test_skill_casing_is_canonicalised_across_sources():
    a, _ = N.clean_skills("REST APIs, MongoDB, n8n")
    b, _ = N.clean_skills("rest apis, mongodb, n8n")
    assert a == b == ["MongoDB", "REST APIs", "n8n"]


def test_duplicate_skills_within_one_cell_collapse():
    assert N.clean_skills("SQL, sql, SQL")[0] == ["SQL"]


# ------------------------------------------------------------------- enums
@pytest.mark.parametrize("raw", ["Active", "active", "ACTIVE"])
def test_status_case_variants_collapse(raw):
    assert N.clean_status(raw)[0] == "active"


@pytest.mark.parametrize("raw,val", [("Y", 1), ("yes", 1), ("Yes", 1),
                                     ("N", 0), ("No", 0), ("no", 0)])
def test_verified_flag_accepts_every_spelling_in_the_file(raw, val):
    assert N.clean_bool(raw)[0] == val
