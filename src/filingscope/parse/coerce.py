"""Defensive scalar coercion for filer-supplied text.

Nothing in a 13F is validated by the SEC beyond schema well-formedness. Filers
submit share counts with thousands separators, values with trailing decimals,
dates in three formats, and booleans as any of true/false/Y/N/1/0. Coercion
never raises: an unparseable field becomes None and is recorded as a quality
flag rather than aborting the filing.
"""

from __future__ import annotations

import re
from datetime import date

_NUMERIC_NOISE = re.compile(r"[,\s$_]")


def to_int(value: str | None) -> int | None:
    """Parse an integer, tolerating separators and a decimal tail of zeros.

    `1,234` -> 1234 · `1234.00` -> 1234 · `1234.7` -> 1235 (banker-free rounding
    is wrong for share counts, but a fractional share count is already a filer
    error; rounding preserves the magnitude for the implied-price check).
    """
    if value is None:
        return None
    cleaned = _NUMERIC_NOISE.sub("", value)
    if not cleaned or cleaned in {"-", "+", "."}:
        return None
    try:
        return int(cleaned)
    except ValueError:
        pass
    try:
        return round(float(cleaned))
    except (ValueError, OverflowError):
        return None


def to_str(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


def to_upper(value: str | None) -> str | None:
    cleaned = to_str(value)
    return cleaned.upper() if cleaned else None


_TRUE = {"true", "t", "y", "yes", "1"}
_FALSE = {"false", "f", "n", "no", "0"}


def to_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    v = value.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    return None


_DATE_FORMATS = (
    "%m-%d-%Y",  # 13F cover pages: 06-30-2026
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%Y%m%d",
    "%d-%b-%Y",  # SEC bulk 13F TSVs: 31-MAR-2026
    "%d-%m-%Y",
)


def to_date(value: str | None) -> date | None:
    """Parse the several date shapes the SEC uses across its own products.

    Cover pages use MM-DD-YYYY; the bulk 13F TSVs use DD-MON-YYYY
    (`31-MAR-2026`) in both FILING_DATE and PERIODOFREPORT. Those TSV dates are
    stored as strings, so they also sort lexicographically rather than
    chronologically — anything comparing them must parse first.

    MM-DD-YYYY is attempted before DD-MM-YYYY, so an ambiguous `03-04-2026`
    resolves to March 4 — the SEC convention. Unambiguous day-first dates
    (`31-03-2026`) still parse correctly via the later format.
    """
    from datetime import datetime

    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


_CUSIP_RE = re.compile(r"^[0-9A-Z]{9}$")


def to_cusip(value: str | None) -> str | None:
    """Normalise a CUSIP to 9 uppercase alphanumerics.

    Filers pad, truncate, lowercase, and hyphenate. An 8-character value is
    almost always a lost leading zero — a real and common filer error — so we
    left-pad it. Anything still not 9 characters is returned as-is for the
    quality layer to flag; discarding it would silently drop a position.
    """
    cleaned = to_upper(value)
    if cleaned is None:
        return None
    cleaned = re.sub(r"[^0-9A-Z]", "", cleaned)
    if not cleaned:
        return None
    if len(cleaned) == 8:
        cleaned = "0" + cleaned
    return cleaned


def is_wellformed_cusip(value: str | None) -> bool:
    return bool(value and _CUSIP_RE.match(value))
