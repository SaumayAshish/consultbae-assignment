"""
Field-level normalisers.

Every function here is deliberately pure and total: it takes whatever garbage the
source CSVs contain and returns (value, note). `note` is None when the value was
already clean, otherwise it is a short machine-readable string that the ingest
layer writes into the `data_issue` table. That is how DATA_ISSUES.md gets its
counts -- the report is generated from the pipeline, not typed by hand.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime

# --------------------------------------------------------------------------
# text
# --------------------------------------------------------------------------

_WS = re.compile(r"\s+")


def squash(value: str | None) -> str:
    """Collapse whitespace, strip, NFKC-normalise. The base for everything else."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    return _WS.sub(" ", text).strip()


# --------------------------------------------------------------------------
# names
# --------------------------------------------------------------------------

_NAME_NOISE = re.compile(r"[^a-z ]")
# Honorifics and suffixes that carry no identity signal.
_TITLES = {"mr", "mrs", "ms", "miss", "dr", "prof", "shri", "smt"}


def clean_name(value: str | None) -> tuple[str, str | None]:
    """'RITU SHARMA ' -> ('Ritu Sharma', 'name_case_normalised')."""
    raw = squash(value)
    if not raw:
        return "", "name_missing"
    note = None
    if raw != raw.title() and (raw.isupper() or raw.islower()):
        note = "name_case_normalised"
    parts = [p for p in raw.split(" ") if p.strip(".").lower() not in _TITLES]
    return " ".join(p.capitalize() if p.isupper() or p.islower() else p for p in parts), note


def name_key(value: str | None) -> str:
    """Aggressive key for blocking: lowercase, letters only, sorted-insensitive."""
    return _NAME_NOISE.sub("", squash(value).lower()).strip()


def name_tokens(value: str | None) -> list[str]:
    return [t for t in name_key(value).split(" ") if t]


def surname(value: str | None) -> str:
    toks = name_tokens(value)
    return toks[-1] if toks else ""


def initial_compatible(a: str | None, b: str | None) -> bool:
    """
    'R. Verma' vs 'Rohit Verma' -> True.
    Same surname, and every given-name token of one is either equal to, or a
    single-letter prefix of, the corresponding token of the other.
    """
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb or ta[-1] != tb[-1]:
        return False
    ga, gb = ta[:-1], tb[:-1]
    if len(ga) != len(gb) or not ga:
        return ta == tb
    for x, y in zip(ga, gb):
        if x == y:
            continue
        if len(x) == 1 and y.startswith(x):
            continue
        if len(y) == 1 and x.startswith(y):
            continue
        return False
    return True


# --------------------------------------------------------------------------
# email
# --------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$")
# Prefixes the source systems bolt on when a user re-registers.
_ALIAS_PREFIXES = ("alt.", "alt_", "new.", "old.", "dup.")


def clean_email(value: str | None) -> tuple[str, str | None]:
    raw = squash(value).lower()
    if not raw:
        return "", "email_missing"
    if not _EMAIL_RE.match(raw):
        return "", "email_malformed"
    note = "email_case_normalised" if raw != squash(value) else None
    return raw, note


def email_identity(email: str) -> str:
    """
    Collapse an address to the identity it most likely represents.

    Two transforms, both observed in the data:
      * `alt.nikhil.chopra70@example.com` and `nikhil.chopra70@example.com` are
        the same human -- strip the alias prefix.
      * gmail-style dots/plus tags are folded, harmlessly, for good measure.
    """
    if not email or "@" not in email:
        return ""
    local, _, domain = email.partition("@")
    for prefix in _ALIAS_PREFIXES:
        if local.startswith(prefix):
            local = local[len(prefix):]
            break
    local = local.split("+", 1)[0]
    return f"{local}@{domain}"


def email_local_stem(email: str) -> str:
    """`priya.singh61@x.org` -> `priya.singh`. Used only as corroborating evidence."""
    local = email_identity(email).split("@")[0]
    return re.sub(r"\d+$", "", local).strip("._-")


# --------------------------------------------------------------------------
# phone
# --------------------------------------------------------------------------

_DIGITS = re.compile(r"\D")


def clean_phone(value: str | None) -> tuple[str, str | None]:
    """
    Reduce every observed Indian format to the bare 10-digit subscriber number.

    Observed in the wild across the three files:
        +919000000254   919000000231   09000000287
        9000000113      +91-9000000131
    """
    raw = squash(value)
    if not raw:
        return "", "phone_missing"
    digits = _DIGITS.sub("", raw)
    note = "phone_format_normalised" if digits != raw else None

    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    elif len(digits) == 13 and digits.startswith("091"):
        digits = digits[3:]

    if len(digits) != 10 or digits[0] not in "6789":
        return "", "phone_invalid"
    return digits, note


# --------------------------------------------------------------------------
# city
# --------------------------------------------------------------------------

# Canonical city + the aliases actually present in the three files. Delhi/Gurgaon/
# Noida are separate cities but one metro; we keep the city AND a metro grouping,
# because "Delhi NCR" cannot be resolved to a single city and throwing it away
# would lose a real signal.
_CITY_ALIASES = {
    "bengaluru": ("Bengaluru", "Bengaluru"),
    "bangalore": ("Bengaluru", "Bengaluru"),
    "blr": ("Bengaluru", "Bengaluru"),
    "pune": ("Pune", "Pune"),
    "gurgaon": ("Gurugram", "Delhi NCR"),
    "gurugram": ("Gurugram", "Delhi NCR"),
    "noida": ("Noida", "Delhi NCR"),
    "delhi": ("Delhi", "Delhi NCR"),
    "new delhi": ("Delhi", "Delhi NCR"),
    "newdelhi": ("Delhi", "Delhi NCR"),
    "delhi ncr": ("", "Delhi NCR"),
    "ncr": ("", "Delhi NCR"),
}


def clean_city(value: str | None) -> tuple[str, str, str | None]:
    """Returns (city, metro, note). city may be '' for an NCR-only value."""
    raw = squash(value)
    if not raw:
        return "", "", "city_missing"
    key = raw.lower()
    note = None
    if raw != str(value or "").strip() or key != raw:
        note = "city_whitespace_or_case_normalised"
    if key in _CITY_ALIASES:
        city, metro = _CITY_ALIASES[key]
        if city.lower() != key:
            note = "city_alias_mapped"
        return city, metro, note
    return raw.title(), raw.title(), "city_unknown_value"


# --------------------------------------------------------------------------
# dates
# --------------------------------------------------------------------------

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()

_DATE_PATTERNS = [
    # (regex, builder, format label)
    (re.compile(r"^(\d{4})-(\d{2})-(\d{2})$"), lambda m: (int(m[1]), int(m[2]), int(m[3])), "ISO yyyy-mm-dd"),
    (re.compile(r"^(\d{2})-(\d{2})-(\d{4})$"), lambda m: (int(m[3]), int(m[2]), int(m[1])), "dd-mm-yyyy"),
    (re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$"), lambda m: (int(m[3]), int(m[1]), int(m[2])), "mm/dd/yyyy"),
    (re.compile(r"^(\d{1,2}) ([A-Za-z]{3,}) (\d{4})$"),
     lambda m: (int(m[3]), _MONTHS.index(m[2][:3].lower()) + 1, int(m[1])), "d Mon yyyy"),
]


def clean_date(value: str | None, *, today: date | None = None) -> tuple[str, str | None, str | None]:
    """
    Parse the four (!) date formats present in source1 into ISO.

    Returns (iso_date, detected_format, note).

    The nasty one is `07/03/2026`. Source1 also contains `07/13/2026`, where a
    13 in the first position is impossible for a month -- that proves the slash
    format is US mm/dd/yyyy for this file, so we apply mm/dd consistently rather
    than guessing per row. That inference is asserted in tests/test_normalize.py.
    """
    raw = squash(value)
    if not raw:
        return "", None, "date_missing"
    for pattern, build, label in _DATE_PATTERNS:
        m = pattern.match(raw)
        if not m:
            continue
        try:
            y, mo, d = build(m)
            parsed = date(y, mo, d)
        except (ValueError, IndexError):
            return "", label, "date_unparseable"
        note = None if label == "ISO yyyy-mm-dd" else "date_format_normalised"
        if today and parsed > today:
            note = "date_in_future"
        return parsed.isoformat(), label, note
    return "", None, "date_unparseable"


# --------------------------------------------------------------------------
# money
# --------------------------------------------------------------------------

LAKH = 100_000
# Below this a "CTC" cannot be an annual rupee figure for a salaried engineer,
# so the value is being quoted in lakhs. 4.2 -> 420000. The two populations in
# source1 are cleanly separated (max lakh-style value 11.9, min rupee-style
# value 327287), so a threshold is safe here -- see tests.
_LAKH_CEILING = 1000


def clean_ctc(value: str | None) -> tuple[float | None, str | None, str | None]:
    """Returns (annual_ctc_inr, unit_detected, note)."""
    raw = squash(value).replace(",", "").replace("₹", "")
    if not raw:
        return None, None, "ctc_missing"
    try:
        num = float(raw)
    except ValueError:
        return None, None, "ctc_unparseable"
    if num <= 0:
        return None, None, "ctc_non_positive"
    if num < _LAKH_CEILING:
        return round(num * LAKH, 2), "lakhs", "ctc_unit_lakhs_converted"
    return round(num, 2), "rupees", None


_RATE_RE = re.compile(r"^([\d.]+)\s*(k?)\s*/\s*(hr|hour|month|mo|day)$", re.I)
# Assumption stated in README: a gig month is 160 billable hours (20 days x 8h).
HOURS_PER_MONTH = 160


def clean_rate(value: str | None) -> tuple[float | None, str | None, str | None]:
    """
    '1415/hr' and '15k/month' are the same column. Normalise both to INR/hour so
    the two populations are comparable, and keep the original unit for audit.

    Returns (rate_inr_per_hour, unit_detected, note).
    """
    raw = squash(value).replace(",", "")
    if not raw:
        return None, None, "rate_missing"
    m = _RATE_RE.match(raw)
    if not m:
        return None, None, "rate_unparseable"
    num = float(m.group(1)) * (1000 if m.group(2).lower() == "k" else 1)
    unit = m.group(3).lower()
    if unit in ("hr", "hour"):
        return round(num, 2), "per_hour", None
    if unit in ("month", "mo"):
        return round(num / HOURS_PER_MONTH, 2), "per_month", "rate_monthly_converted_to_hourly"
    return round(num / 8, 2), "per_day", "rate_daily_converted_to_hourly"


# --------------------------------------------------------------------------
# enums
# --------------------------------------------------------------------------

_STATUS = {"active": "active", "inactive": "inactive", "paused": "paused"}
_BOOL_TRUE = {"y", "yes", "true", "1"}
_BOOL_FALSE = {"n", "no", "false", "0"}


def clean_status(value: str | None) -> tuple[str, str | None]:
    raw = squash(value).lower()
    if not raw:
        return "", "status_missing"
    if raw in _STATUS:
        return _STATUS[raw], "status_case_normalised" if raw != squash(value) else None
    return "", "status_unknown_value"


def clean_bool(value: str | None) -> tuple[int | None, str | None]:
    raw = squash(value).lower()
    if not raw:
        return None, "bool_missing"
    if raw in _BOOL_TRUE:
        return 1, None
    if raw in _BOOL_FALSE:
        return 0, None
    return None, "bool_unknown_value"


def clean_int(value: str | None, *, field: str) -> tuple[int | None, str | None]:
    raw = squash(value)
    if not raw:
        return None, f"{field}_missing"
    try:
        return int(float(raw)), None
    except ValueError:
        return None, f"{field}_unparseable"


def clean_float(value: str | None, *, field: str) -> tuple[float | None, str | None]:
    raw = squash(value)
    if not raw:
        return None, f"{field}_missing"
    try:
        return float(raw), None
    except ValueError:
        return None, f"{field}_unparseable"


# --------------------------------------------------------------------------
# skills
# --------------------------------------------------------------------------

# source1 writes "REST APIs", source2 writes "rest apis". Same skill, and the
# canonical spelling should be the one a human would recognise.
_SKILL_CANON = {
    "rest apis": "REST APIs", "restapis": "REST APIs", "rest api": "REST APIs",
    "sql": "SQL", "mysql": "MySQL", "mongodb": "MongoDB", "postgres": "PostgreSQL",
    "n8n": "n8n", "zapier": "Zapier", "make": "Make",
    "langchain": "LangChain", "python": "Python", "javascript": "JavaScript",
    "react": "React", "docker": "Docker", "fastapi": "FastAPI", "flask": "Flask",
    "pandas": "Pandas", "selenium": "Selenium", "web scraping": "Web Scraping",
    "webscraping": "Web Scraping", "scraping": "Web Scraping",
}


def clean_skills(value: str | None) -> tuple[list[str], str | None]:
    raw = squash(value)
    if not raw:
        return [], "skills_missing"
    out, seen = [], set()
    note = None
    for chunk in re.split(r"[,;|/]", raw):
        s = squash(chunk).lower()
        if not s:
            continue
        canon = _SKILL_CANON.get(s)
        if canon is None:
            canon = s.title()
            note = "skill_unmapped_value"
        if canon.lower() not in seen:
            seen.add(canon.lower())
            out.append(canon)
    return sorted(out), note


def skill_key(skills: list[str]) -> str:
    return "|".join(sorted(s.lower() for s in skills))


def jaccard(a: list[str], b: list[str]) -> float:
    sa, sb = {s.lower() for s in a}, {s.lower() for s in b}
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)
