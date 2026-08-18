"""§8.7 — issuer identity via CUSIP structure, never via `nameOfIssuer`."""

from __future__ import annotations

from pathlib import Path

import pytest

from filingscope.normalize.issuers import (
    choose_display_name,
    cusip6,
    cusip_check_digit,
    group_by_issuer,
    group_by_security,
    has_valid_check_digit,
    identify_security,
    issue_code,
    normalize_issuer_name,
    strip_class_suffix,
)
from filingscope.parse.infotable import parse_infotable

FIXTURES = Path(__file__).parent / "fixtures"

GOOGL_A = "02079K305"
GOOG_C = "02079K107"
AAPL = "037833100"
MSFT = "594918104"


# --- CUSIP structure -------------------------------------------------------


def test_cusip6_identifies_the_issuer_across_share_classes() -> None:
    assert cusip6(GOOGL_A) == cusip6(GOOG_C) == "02079K"
    assert cusip6(AAPL) == "037833"


def test_issue_code_distinguishes_the_classes() -> None:
    assert issue_code(GOOG_C) == "10"
    assert issue_code(GOOGL_A) == "30"
    assert issue_code(GOOG_C) != issue_code(GOOGL_A)


def test_cusip6_of_short_or_missing_input() -> None:
    assert cusip6(None) is None
    assert cusip6("12345") is None
    assert issue_code("1234567") is None


# --- check digit -----------------------------------------------------------


@pytest.mark.parametrize(
    ("cusip", "expected"),
    [
        (AAPL, 0),
        (MSFT, 4),
        (GOOG_C, 7),
        (GOOGL_A, 5),
        ("037833100", 0),
    ],
)
def test_check_digit_matches_real_cusips(cusip: str, expected: int) -> None:
    """The ninth character is derivable from the first eight, so a transcription
    error is detectable with no reference data at all."""
    assert cusip_check_digit(cusip) == expected
    assert has_valid_check_digit(cusip) is True


def test_transcription_error_is_caught() -> None:
    """Two digits transposed — the classic manual-entry mistake."""
    assert has_valid_check_digit("037833100") is True
    assert has_valid_check_digit("037833110") is False
    assert has_valid_check_digit("073833100") is False


def test_check_digit_of_unjudgeable_input() -> None:
    assert has_valid_check_digit(None) is None
    assert has_valid_check_digit("12345") is None
    assert has_valid_check_digit("037833_00") is None


def test_letter_bearing_cusip_validates() -> None:
    assert has_valid_check_digit("02005N100") is True  # ALLY FINL INC, from the real filing


# --- names: display and search only ---------------------------------------


def test_normalize_collapses_spelling_variants() -> None:
    assert normalize_issuer_name("Alphabet, Inc.") == normalize_issuer_name("ALPHABET INC")
    assert normalize_issuer_name("  Apple   Inc.  ") == "APPLE"


def test_normalize_of_empty_input() -> None:
    assert normalize_issuer_name(None) is None
    assert normalize_issuer_name("   ") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ALPHABET INC CL C", "ALPHABET INC"),
        ("ALPHABET INC CAP STK CL C", "ALPHABET INC"),
        ("LENNAR CORP CL B", "LENNAR CORP"),
        ("LIBERTY LIVE HOLDINGS INC COM SHS SER C", "LIBERTY LIVE HOLDINGS INC"),
        ("TAIWAN SEMICONDUCTOR MFG SPON ADR", "TAIWAN SEMICONDUCTOR MFG"),
        ("APPLE INC", "APPLE INC"),
    ],
)
def test_strip_class_suffix(raw: str, expected: str) -> None:
    assert strip_class_suffix(raw) == expected


def test_display_name_prefers_the_modal_spelling() -> None:
    names = ["ALPHABET INC", "ALPHABET INC", "Alphabet, Inc."]
    assert choose_display_name(names) == "ALPHABET INC"


def test_display_name_breaks_ties_toward_the_more_specific_string() -> None:
    assert choose_display_name(["ALPHABET INC", "ALPHABET INC CL C"]) == "ALPHABET INC CL C"


def test_display_name_of_nothing() -> None:
    assert choose_display_name([]) is None
    assert choose_display_name([None, "  "]) is None


# --- the core rule ---------------------------------------------------------


def test_grouping_by_name_merges_two_distinct_securities() -> None:
    """The §8.7 mistake, demonstrated. One spelling, two tradeable instruments."""
    rows = [
        (GOOG_C, "ALPHABET INC", "CAP STK CL C"),
        (GOOGL_A, "ALPHABET INC", "CAP STK CL A"),
    ]
    by_name = {name for _, name, _ in rows}
    by_cusip = group_by_security(rows)

    assert len(by_name) == 1, "the names are identical"
    assert len(by_cusip) == 2, "but they are different securities"


def test_grouping_by_issuer_collapses_the_classes_deliberately() -> None:
    rows = [
        (GOOG_C, "ALPHABET INC", "CAP STK CL C"),
        (GOOGL_A, "ALPHABET INC", "CAP STK CL A"),
        (AAPL, "APPLE INC", "COM"),
    ]
    issuers = group_by_issuer(group_by_security(rows).values())
    assert set(issuers) == {"02079K", "037833"}
    assert len(issuers["02079K"]) == 2
    assert [s.cusip for s in issuers["02079K"]] == sorted([GOOG_C, GOOGL_A])


def test_identity_records_variants_and_flags_them() -> None:
    identity = identify_security(AAPL, ["APPLE INC", "Apple, Inc.", "APPLE INC"], ["COM", "COM"])
    assert identity.display_name == "APPLE INC"
    assert identity.issuer_cusip6 == "037833"
    assert identity.check_digit_valid is True
    assert len(identity.name_variants) == 2
    assert any("issuer_name_variants" in f for f in identity.flags)


def test_identity_flags_a_bad_check_digit() -> None:
    identity = identify_security("037833110", ["APPLE INC"])
    assert identity.check_digit_valid is False
    assert any("cusip_check_digit_failed" in f for f in identity.flags)


def test_identity_flags_a_malformed_cusip() -> None:
    identity = identify_security("12345", ["MYSTERY CO"])
    assert identity.check_digit_valid is None
    assert any("cusip_malformed" in f for f in identity.flags)


def test_rows_without_a_cusip_are_skipped_not_crashed() -> None:
    assert group_by_security([(None, "NO CUSIP CO", "COM")]) == {}


# --- against the real filing ----------------------------------------------


def test_berkshire_alphabet_is_two_securities_one_issuer() -> None:
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    securities = group_by_security((h.cusip, h.name_of_issuer, h.title_of_class) for h in holdings)

    alphabet = {c: s for c, s in securities.items() if s.issuer_cusip6 == "02079K"}
    assert set(alphabet) == {GOOG_C, GOOGL_A}
    assert {s.display_name for s in alphabet.values()} == {"ALPHABET INC"}
    assert {s.title_of_class for s in alphabet.values()} == {"CAP STK CL A", "CAP STK CL C"}


def test_berkshire_name_grouping_undercounts_securities() -> None:
    """Concrete cost of the mistake on a real filing: three issuers whose share
    classes would silently merge."""
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())

    distinct_cusips = {h.cusip for h in holdings}
    distinct_names = {h.name_of_issuer for h in holdings}

    assert len(distinct_cusips) == 29
    assert len(distinct_names) == 26
    assert len(distinct_names) < len(distinct_cusips)


def test_every_berkshire_cusip_passes_its_check_digit() -> None:
    """A clean filing from a large filer should have no transcription errors."""
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    bad = [h.cusip for h in holdings if has_valid_check_digit(h.cusip) is not True]
    assert bad == []


def test_berkshire_issuer_grouping_finds_the_multiclass_holdings() -> None:
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    securities = group_by_security((h.cusip, h.name_of_issuer, h.title_of_class) for h in holdings)
    issuers = group_by_issuer(securities.values())

    multiclass = {k: v for k, v in issuers.items() if len(v) > 1}
    assert set(multiclass) == {"02079K", "526057", "530909"}
    assert len(issuers) == 26
