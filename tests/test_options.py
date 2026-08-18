"""§8.4 — option segregation and value-basis recovery."""

from __future__ import annotations

from pathlib import Path

import pytest

from filingscope.normalize.options import (
    CONTRACTS_SUSPECTED,
    NOTIONAL,
    PREMIUM,
    UNKNOWN,
    classify_options,
    equity_price_index,
    partition,
    portfolio_value,
    summarize,
    weights,
)
from filingscope.parse.infotable import parse_infotable
from filingscope.parse.models import Holding

FIXTURES = Path(__file__).parent / "fixtures"

AAPL = "037833100"
MSFT = "594918104"
AAPL_PRICE = 250.0


def _equity(row_num: int, cusip: str = AAPL, price: float = AAPL_PRICE, shares: int = 100_000):
    return Holding(
        row_num=row_num,
        name_of_issuer="APPLE INC",
        title_of_class="COM",
        cusip=cusip,
        value_raw=round(price * shares),
        ssh_prnamt=shares,
        ssh_prnamt_type="SH",
    )


def _option(row_num: int, value: int, shares: int, put_call: str = "Put", cusip: str = AAPL):
    return Holding(
        row_num=row_num,
        name_of_issuer="APPLE INC",
        title_of_class="COM",
        cusip=cusip,
        value_raw=value,
        ssh_prnamt=shares,
        ssh_prnamt_type="SH",
        put_call=put_call,
    )


# --- partitioning ----------------------------------------------------------


def test_partition_splits_equity_from_options() -> None:
    rows = [_equity(1), _option(2, 100_000, 50_000), _equity(3, cusip=MSFT)]
    equity, options = partition(rows)
    assert [h.row_num for h in equity] == [1, 3]
    assert [h.row_num for h in options] == [2]


def test_partition_of_empty_input() -> None:
    assert partition([]) == ((), ())


# --- value basis recovery --------------------------------------------------


def test_notional_basis_detected_from_same_filing_equity_row() -> None:
    """The filing states the share price itself, so no market data is needed."""
    rows = [_equity(1), _option(2, value=round(AAPL_PRICE * 50_000), shares=50_000)]
    (opt,) = classify_options(rows)
    assert opt.value_basis == NOTIONAL
    assert opt.reference_share_price == pytest.approx(AAPL_PRICE)
    assert opt.ratio == pytest.approx(1.0)


def test_premium_basis_detected() -> None:
    """A put premium is a small fraction of the underlying's price."""
    rows = [_equity(1), _option(2, value=round(AAPL_PRICE * 0.08 * 50_000), shares=50_000)]
    (opt,) = classify_options(rows)
    assert opt.value_basis == PREMIUM
    assert opt.ratio == pytest.approx(0.08, abs=0.01)


def test_contract_quantities_suspected() -> None:
    """sshPrnamt must be underlying shares; 100x implies the filer sent contracts."""
    contracts = 500
    rows = [_equity(1), _option(2, value=round(AAPL_PRICE * contracts * 100), shares=contracts)]
    (opt,) = classify_options(rows)
    assert opt.value_basis == CONTRACTS_SUSPECTED
    assert "contracts" in opt.reason


def test_deep_in_the_money_option_is_honestly_ambiguous() -> None:
    """A ratio between the bands is genuinely undecidable — say so rather than guess."""
    rows = [_equity(1), _option(2, value=round(AAPL_PRICE * 0.42 * 50_000), shares=50_000)]
    (opt,) = classify_options(rows)
    assert opt.value_basis == UNKNOWN
    assert "ambiguous" in opt.reason or "between" in opt.reason


def test_no_matching_equity_row_yields_unknown_not_a_guess() -> None:
    rows = [_equity(1, cusip=MSFT), _option(2, value=1_000_000, shares=50_000, cusip=AAPL)]
    (opt,) = classify_options(rows)
    assert opt.value_basis == UNKNOWN
    assert "no equity row" in opt.reason


def test_reference_price_uses_median_across_duplicate_rows() -> None:
    """Multi-entity filers report the same security several times; one botched
    row among them must not move the reference price."""
    rows = [
        _equity(1, shares=100_000),
        _equity(2, shares=200_000),
        Holding(3, "APPLE INC", "COM", AAPL, 999_999_999_999, 10, "SH"),  # botched
    ]
    assert equity_price_index(rows)[AAPL] == pytest.approx(AAPL_PRICE)


def test_option_rows_are_excluded_from_the_price_index() -> None:
    rows = [_equity(1), _option(2, value=1, shares=1_000_000)]
    assert equity_price_index(rows)[AAPL] == pytest.approx(AAPL_PRICE)


# --- summary ---------------------------------------------------------------


def test_summary_counts_puts_and_calls() -> None:
    rows = [
        _equity(1),
        _option(2, 100_000, 50_000, "Put"),
        _option(3, 100_000, 50_000, "Call"),
        _option(4, 100_000, 50_000, "Put"),
    ]
    s = summarize(rows)
    assert s.option_row_count == 3
    assert s.equity_row_count == 1
    assert s.put_rows == 2
    assert s.call_rows == 1
    assert s.uses_options is True


def test_material_option_exposure_is_flagged() -> None:
    rows = [_equity(1, shares=10_000), _option(2, value=round(AAPL_PRICE * 50_000), shares=50_000)]
    s = summarize(rows)
    assert s.option_value_share > 0.10
    assert s.is_material is True
    assert any("material_option_exposure" in f for f in s.flags)


def test_small_option_overlay_is_not_flagged_as_material() -> None:
    rows = [_equity(1, shares=1_000_000), _option(2, value=100_000, shares=10_000)]
    s = summarize(rows)
    assert s.is_material is False
    assert not any("material_option_exposure" in f for f in s.flags)


def test_notional_valued_options_are_flagged() -> None:
    rows = [_equity(1), _option(2, value=round(AAPL_PRICE * 50_000), shares=50_000)]
    assert any("notional_valued_options" in f for f in summarize(rows).flags)


def test_filing_with_no_options_produces_no_flags() -> None:
    s = summarize([_equity(1), _equity(2, cusip=MSFT)])
    assert s.option_row_count == 0
    assert s.uses_options is False
    assert s.flags == ()


def test_summary_of_empty_filing_does_not_divide_by_zero() -> None:
    s = summarize([])
    assert s.option_value_share == 0.0
    assert s.is_material is False


# --- weights and totals ----------------------------------------------------


def test_portfolio_value_excludes_options_by_default() -> None:
    rows = [_equity(1, shares=100_000), _option(2, value=999_999_999, shares=50_000)]
    assert portfolio_value(rows) == round(AAPL_PRICE * 100_000)
    assert portfolio_value(rows, include_options=True) == round(AAPL_PRICE * 100_000) + 999_999_999


def test_weights_exclude_options_by_default_and_sum_to_one() -> None:
    rows = [
        _equity(1, shares=100_000),
        _equity(2, cusip=MSFT, shares=100_000),
        _option(3, 10**9, 50_000),
    ]
    w = weights(rows)
    assert len(w) == 2
    assert sum(w.values()) == pytest.approx(1.0)


def test_including_options_visibly_distorts_weights() -> None:
    """The whole point of segregation: a notional-valued option row can dominate
    a portfolio that does not really hold it that way."""
    rows = [
        _equity(1, shares=100_000),
        _option(2, value=round(AAPL_PRICE * 5_000_000), shares=5_000_000),
    ]
    equity_only = weights(rows)
    with_options = weights(rows, include_options=True)

    assert equity_only[(AAPL, 1)] == pytest.approx(1.0)
    assert with_options[(AAPL, 1)] < 0.03


def test_weights_of_zero_value_portfolio_is_empty_not_a_crash() -> None:
    """A $0 portfolio while naming holdings is a shipped competitor bug (§14.3);
    it must not come from a division here."""
    assert weights([Holding(1, "ACME", "COM", AAPL, 0, 100, "SH")]) == {}


# --- against the real filing ----------------------------------------------


def test_berkshire_has_no_option_rows() -> None:
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    s = summarize(holdings)
    assert s.option_row_count == 0
    assert s.equity_row_count == 89
    assert s.uses_options is False


def test_berkshire_weights_sum_to_one_and_top_holding_is_apple() -> None:
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    w = weights(holdings)
    assert sum(w.values()) == pytest.approx(1.0)

    by_cusip: dict[str, float] = {}
    for (cusip, _row), weight in w.items():
        by_cusip[cusip] = by_cusip.get(cusip, 0.0) + weight
    top_cusip = max(by_cusip, key=by_cusip.__getitem__)
    assert top_cusip == AAPL
    assert by_cusip[top_cusip] == pytest.approx(0.22, abs=0.02)
