from __future__ import annotations

from datetime import date

import pytest

from filingscope.parse.coerce import (
    is_wellformed_cusip,
    to_bool,
    to_cusip,
    to_date,
    to_int,
    to_str,
    to_upper,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1234", 1234),
        ("1,234,567", 1234567),  # filers submit thousands separators
        ("  42 ", 42),
        ("1234.00", 1234),  # trailing decimal on an integer field
        ("1234.7", 1235),
        ("$1,000", 1000),
        ("-500", -500),
        ("0", 0),
        ("", None),
        ("   ", None),
        (None, None),
        ("N/A", None),
        ("-", None),
    ],
)
def test_to_int(raw: str | None, expected: int | None) -> None:
    assert to_int(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("06-30-2026", date(2026, 6, 30)),  # 13F cover-page convention
        ("2026-06-30", date(2026, 6, 30)),
        ("06/30/2026", date(2026, 6, 30)),
        ("20260630", date(2026, 6, 30)),
        ("30-JUN-2026", date(2026, 6, 30)),  # SEC bulk 13F TSV convention
        ("31-MAR-2026", date(2026, 3, 31)),
        ("01-apr-2026", date(2026, 4, 1)),
        ("", None),
        (None, None),
        ("not a date", None),
    ],
)
def test_to_date(raw: str | None, expected: date | None) -> None:
    assert to_date(raw) == expected


def test_ambiguous_date_resolves_month_first() -> None:
    """03-04-2026 is March 4 under the SEC's MM-DD-YYYY convention."""
    assert to_date("03-04-2026") == date(2026, 3, 4)


def test_unambiguous_day_first_date_still_parses() -> None:
    assert to_date("31-03-2026") == date(2026, 3, 31)


def test_bulk_tsv_dates_sort_correctly_only_after_parsing() -> None:
    """The bulk TSVs store dates as DD-MON-YYYY strings, so lexicographic order
    is not chronological order — `01-APR-2026` sorts before `31-MAR-2026`.
    Anything comparing these must parse first."""
    raw = ["31-MAR-2026", "01-APR-2026", "29-MAY-2026"]
    assert sorted(raw) != raw, "string order is misleading"
    assert sorted(raw, key=to_date) == ["31-MAR-2026", "01-APR-2026", "29-MAY-2026"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        ("Y", True),
        ("yes", True),
        ("1", True),
        ("false", False),
        ("N", False),
        ("0", False),
        ("", None),
        (None, None),
        ("maybe", None),
    ],
)
def test_to_bool(raw: str | None, expected: bool | None) -> None:
    assert to_bool(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("037833100", "037833100"),
        ("  037833100  ", "037833100"),
        ("037833-100", "037833100"),  # hyphenated
        ("037833100".lower(), "037833100"),
        ("02005n100", "02005N100"),
        ("37833100", "037833100"),  # 8 chars: dropped leading zero
        ("", None),
        (None, None),
    ],
)
def test_to_cusip(raw: str | None, expected: str | None) -> None:
    assert to_cusip(raw) == expected


def test_malformed_cusip_is_preserved_not_discarded() -> None:
    """A bad CUSIP is flagged downstream; dropping it would lose a real position."""
    assert to_cusip("12345") == "12345"
    assert is_wellformed_cusip("12345") is False
    assert is_wellformed_cusip("037833100") is True


def test_to_str_collapses_whitespace() -> None:
    assert to_str("  ALPHABET   INC \n CL C ") == "ALPHABET INC CL C"
    assert to_str("   ") is None
    assert to_upper(" spon adr ") == "SPON ADR"
