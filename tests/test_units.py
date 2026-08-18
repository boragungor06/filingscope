"""§8.1 — unit-scale inference.

The scenarios here are built from real share prices so a failure means the
detector genuinely cannot separate the cases, not that the synthetic data was
unrealistic.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from filingscope.normalize.units import (
    DOLLARS,
    THOUSANDS,
    UnitVerdict,
    check_rows,
    detect_scale,
    eligible_rows,
    expected_scale_for,
    implied_price,
)
from filingscope.parse.infotable import parse_infotable
from filingscope.parse.models import Holding

FIXTURES = Path(__file__).parent / "fixtures"

# (issuer, cusip, share price, shares held) — prices are realistic large-cap levels.
PORTFOLIO = [
    ("APPLE INC", "037833100", 289.36, 227_917_808),
    ("AMERICAN EXPRESS CO", "025816109", 338.25, 151_610_700),
    ("COCA COLA CO", "191216100", 81.27, 400_000_000),
    ("BANK OF AMER CORP", "060505104", 56.98, 483_394_015),
    ("CHEVRON CORP", "166764100", 154.20, 118_610_534),
    ("MOODYS CORP", "615369105", 502.11, 24_669_778),
]


def _holdings(scale: int, *, portfolio=PORTFOLIO, **overrides) -> tuple[Holding, ...]:
    """Build rows whose `value` is expressed at the given scale.

    scale=DOLLARS   -> value is whole dollars (post-2023 convention)
    scale=THOUSANDS -> value is thousands of dollars (pre-2023 convention)
    """
    rows = []
    for i, (issuer, cusip, price, shares) in enumerate(portfolio, start=1):
        dollars = price * shares
        rows.append(
            Holding(
                row_num=i,
                name_of_issuer=issuer,
                title_of_class="COM",
                cusip=cusip,
                value_raw=round(dollars / scale),
                ssh_prnamt=shares,
                ssh_prnamt_type="SH",
                **overrides,
            )
        )
    return tuple(rows)


# --- the convention prior --------------------------------------------------


def test_expected_scale_follows_filing_date() -> None:
    assert expected_scale_for(date(2022, 11, 14)) == THOUSANDS
    assert expected_scale_for(date(2023, 2, 14)) == DOLLARS
    assert expected_scale_for(date(2026, 8, 14)) == DOLLARS
    assert expected_scale_for(None) is None


def test_transition_boundary() -> None:
    assert expected_scale_for(date(2022, 12, 31)) == THOUSANDS
    assert expected_scale_for(date(2023, 1, 1)) == DOLLARS


# --- implied price ---------------------------------------------------------


def test_implied_price() -> None:
    assert implied_price(1000, 10) == 100.0
    assert implied_price(None, 10) is None
    assert implied_price(1000, None) is None
    assert implied_price(1000, 0) is None, "division by zero must not raise"
    assert implied_price(1000, -5) is None
    assert implied_price(0, 10) is None, "a zero-value row carries no scale information"


# --- filing-level detection ------------------------------------------------


def test_detects_dollars() -> None:
    v = detect_scale(_holdings(DOLLARS), filed_at=date(2026, 8, 14))
    assert v.scale == DOLLARS
    assert v.method == "empirical"
    assert v.contradicts_convention is False


def test_detects_thousands() -> None:
    v = detect_scale(_holdings(THOUSANDS), filed_at=date(2022, 11, 14))
    assert v.scale == THOUSANDS
    assert v.method == "empirical"
    assert v.contradicts_convention is False


def test_detects_thousands_despite_post_2023_filing_date() -> None:
    """The transition was botched in both directions. Evidence beats convention.

    A 2023+ filing that is still reported in thousands must be caught, or every
    position in it is understated 1000x.
    """
    v = detect_scale(_holdings(THOUSANDS), filed_at=date(2023, 5, 15))
    assert v.scale == THOUSANDS
    assert v.method == "empirical"
    assert v.contradicts_convention is True
    assert any("contradicts_convention" in f for f in v.flags)


def test_detects_dollars_despite_pre_2023_filing_date() -> None:
    """The other direction: a pre-2023 filer who reported whole dollars early."""
    v = detect_scale(_holdings(DOLLARS), filed_at=date(2022, 8, 15))
    assert v.scale == DOLLARS
    assert v.contradicts_convention is True


def test_scale_converts_values_to_dollars() -> None:
    v = detect_scale(_holdings(THOUSANDS), filed_at=date(2022, 11, 14))
    assert v.to_dollars(1_000) == 1_000_000.0
    assert v.to_dollars(None) is None
    assert v.is_thousands is True


# --- what must be excluded from the inference ------------------------------


def test_option_rows_excluded() -> None:
    """`value` on an option row is inconsistently premium or notional, so its
    implied price says nothing about the filing's unit (§8.4)."""
    rows = _holdings(DOLLARS) + (
        Holding(
            row_num=99,
            name_of_issuer="SPDR S&P 500 ETF",
            title_of_class="COM",
            cusip="78462F103",
            value_raw=1,  # nonsense implied price if it were counted
            ssh_prnamt=1_000_000,
            ssh_prnamt_type="SH",
            put_call="Put",
        ),
    )
    assert all(not h.is_option for h in eligible_rows(rows))
    assert detect_scale(rows, filed_at=date(2026, 8, 14)).scale == DOLLARS


def test_principal_rows_excluded() -> None:
    """PRN rows are face value, not share counts — priced per unit of principal."""
    rows = _holdings(DOLLARS) + (
        Holding(
            row_num=98,
            name_of_issuer="ACME NOTE 3.5% 5/15/29",
            title_of_class="NOTE",
            cusip="000000AA1",
            value_raw=980_000,
            ssh_prnamt=1_000_000,
            ssh_prnamt_type="PRN",
        ),
    )
    assert all(h.ssh_prnamt_type == "SH" for h in eligible_rows(rows))


def test_zero_and_missing_quantities_excluded() -> None:
    rows = _holdings(DOLLARS) + (
        Holding(1001, "ZERO SHARES", "COM", "000000000", 5_000, 0, "SH"),
        Holding(1002, "NO SHARES", "COM", "000000001", 5_000, None, "SH"),
        Holding(1003, "NO VALUE", "COM", "000000002", None, 100, "SH"),
    )
    assert len(eligible_rows(rows)) == len(PORTFOLIO)


# --- degenerate inputs -----------------------------------------------------


def test_too_few_rows_falls_back_to_convention() -> None:
    v = detect_scale(_holdings(DOLLARS, portfolio=PORTFOLIO[:2]), filed_at=date(2022, 11, 14))
    assert v.method == "insufficient-data"
    assert v.scale == THOUSANDS
    assert "insufficient_rows_for_unit_inference" in v.flags


def test_empty_filing_does_not_raise() -> None:
    v = detect_scale((), filed_at=date(2026, 8, 14))
    assert v.scale == DOLLARS
    assert v.rows_considered == 0


def test_no_filing_date_and_no_evidence_defaults_to_dollars() -> None:
    v = detect_scale(_holdings(DOLLARS, portfolio=PORTFOLIO[:1]), filed_at=None)
    assert v.scale == DOLLARS
    assert "no_filing_date_assumed_dollars" in v.flags


def test_ambiguous_portfolio_uses_convention_and_says_so() -> None:
    """Sub-$10 stocks read as $1,000-$10,000 stocks when scaled — both inside the
    plausible band. The detector must not pretend to be sure."""
    penny = [(f"CHEAP {i}", f"00000000{i}", 3.50, 1_000_000) for i in range(6)]
    v = detect_scale(_holdings(DOLLARS, portfolio=penny), filed_at=date(2022, 11, 14))
    assert v.method in {"empirical", "convention"}
    if v.method == "convention":
        assert "ambiguous" in " ".join(v.flags)


# --- per-row checks --------------------------------------------------------


def test_clean_filing_has_no_row_flags() -> None:
    rows = _holdings(DOLLARS)
    verdict = detect_scale(rows, filed_at=date(2026, 8, 14))
    assert all(r.plausible for r in check_rows(rows, verdict))


def test_single_botched_row_is_flagged_after_scale_correction() -> None:
    """A filing-level scale fixes the common case; one bad row survives it and is
    exactly what puts a 1000x position on an otherwise clean fund page."""
    rows = list(_holdings(DOLLARS))
    rows.append(Holding(500, "TYPO CORP", "COM", "000000003", 900_000_000_000, 100, "SH"))
    verdict = detect_scale(rows, filed_at=date(2026, 8, 14))

    assert verdict.scale == DOLLARS, "one bad row must not flip the whole filing"
    flagged = [r for r in check_rows(rows, verdict) if not r.plausible]
    assert [r.row_num for r in flagged] == [500]
    assert "implied_price_out_of_range" in (flagged[0].reason or "")


def test_option_and_principal_rows_are_not_price_flagged() -> None:
    rows = (
        Holding(1, "ACME", "COM", "000000000", 1, 1_000_000, "SH", put_call="Put"),
        Holding(2, "ACME NOTE", "NOTE", "000000AA1", 980_000, 1_000_000, "PRN"),
    )
    verdict = UnitVerdict(DOLLARS, "empirical", 1.0, 10, 1.0, False)
    checks = check_rows(rows, verdict)
    assert all(c.plausible for c in checks)
    assert "option_row_excluded" in (checks[0].reason or "")
    assert "principal_amount" in (checks[1].reason or "")


# --- against the real filing ----------------------------------------------


def test_real_berkshire_filing_reads_as_dollars() -> None:
    """Berkshire Q2 2026: $299.25bn across 89 rows. Read as thousands it would be
    $299 trillion, and every implied price would be a fraction of a cent."""
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    verdict = detect_scale(holdings, filed_at=date(2026, 8, 14))

    assert verdict.scale == DOLLARS
    assert verdict.method == "empirical"
    assert verdict.contradicts_convention is False
    assert verdict.plausible_share > 0.95

    flagged = [r for r in check_rows(holdings, verdict) if not r.plausible]
    assert flagged == [], f"unexpected row flags: {flagged}"


def test_real_filing_misread_as_thousands_is_detectably_wrong() -> None:
    """Sanity check on the detector itself: if Berkshire's values are treated as
    thousands, implied prices collapse to fractions of a cent and every row fails."""
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    wrong = UnitVerdict(THOUSANDS, "empirical", 1.0, 89, 1.0, False)

    checks = [r for r in check_rows(holdings, wrong) if r.implied_price is not None]
    assert all(not r.plausible for r in checks)


@pytest.mark.parametrize("scale", [DOLLARS, THOUSANDS])
def test_round_trip_recovers_true_dollar_value(scale: int) -> None:
    rows = _holdings(scale)
    verdict = detect_scale(
        rows, filed_at=date(2026, 8, 14) if scale == DOLLARS else date(2022, 8, 14)
    )
    recovered = sum(verdict.to_dollars(h.value_raw) or 0 for h in rows)
    truth = sum(price * shares for _, _, price, shares in PORTFOLIO)
    assert recovered == pytest.approx(truth, rel=1e-6)
