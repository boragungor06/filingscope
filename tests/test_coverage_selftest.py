"""The reference document's Appendix coverage self-test, made executable.

Every case here is a REAL filing located in EDGAR and adversarially verified
before being accepted as a fixture — the numbers asserted below were reproduced
independently from sec.gov, not invented. Synthetic tests prove the logic is
self-consistent; these prove it survives contact with what filers actually
submit.

    Appendix case                          Covered by
    -------------------------------------  ----------------------------------
    Berkshire Hathaway, any quarter        test_baseline_*
    Any manager, Q1 2023 (units)           test_units_*
    A fund with heavy option positions     test_options_*
    Fidelity / FMR entities                test_multi_entity_*
    A NEW HOLDINGS amendment               test_amendment_*
    isConfidentialOmitted = true           test_confidential_*
    An RIA holding 85% VTI/SPY             test_ria_*
    NVDA holders, Q2 2024 (split)          tests/test_splits.py
    A CUSIP changed on reincorporation     tests/test_identifiers.py
    Vanguard vs Pershing through the       Phase 5 (§13 classifier); the
      classifier / Citadel / ETF inflows     contrast fixtures are asserted here
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from filingscope.normalize import options, units
from filingscope.normalize.affiliates import (
    aggregate_positions,
    build_affiliate_graph,
    identity_of,
)
from filingscope.normalize.amendments import naive_latest_only, replay
from filingscope.parse.infotable import parse_infotable
from filingscope.parse.models import Filing, Holding, ParsedFiling
from filingscope.parse.primary_doc import parse_primary_doc
from filingscope.store.staging import check_filing

FIXTURES = Path(__file__).parent / "fixtures"


def load(stem: str, accession: str = "TEST") -> tuple[Filing, tuple[Holding, ...]]:
    """Load a fixture pair. Falls back to the trimmed table when one exists."""
    filing = parse_primary_doc(
        (FIXTURES / f"{stem}_primary_doc.xml").read_bytes(), accession=accession
    )
    table = FIXTURES / f"{stem}_infotable.xml"
    if not table.exists():
        table = FIXTURES / f"{stem}_infotable_trimmed.xml"
    holdings = parse_infotable(table.read_bytes()) if table.exists() else ()
    return filing, holdings


def meta(case: str) -> dict:
    return json.loads((FIXTURES / f"{case}_meta.json").read_text())


# ===========================================================================
# Baseline — Berkshire Hathaway
# ===========================================================================


def test_baseline_berkshire_reconciles_exactly() -> None:
    """The most publicly cross-checked 13F there is. If this drifts, everything
    downstream is suspect."""
    filing, holdings = load("berkshire_2026q2", "0001193125-26-352200")
    check = check_filing(filing, holdings)

    assert check.rows_parsed == 89 == filing.table_entry_total
    assert check.value_sum_parsed == 299_253_556_246 == filing.table_value_total
    assert check.entry_total_matches is True
    assert check.value_total_matches is True


# ===========================================================================
# §8.1 — the 2023 thousands-to-dollars transition
# CULLINAN ASSOCIATES INC, CIK 1161670, period 2022-12-31, filed 2023-01-11
# ===========================================================================


def test_units_thousands_filing_detected_despite_2023_filing_date() -> None:
    """Filed in 2023, when the whole-dollar rule was already in force, but still
    reported in thousands. Read at face value every position is 1000x too small."""
    _filing, holdings = load("units-2023_cullinan_2022q4_thousands")
    verdict = units.detect_scale(holdings, filed_at=date(2023, 1, 11))

    assert len(holdings) == 272
    assert verdict.scale == units.THOUSANDS
    assert verdict.method == "empirical"
    assert verdict.contradicts_convention is True
    assert any("contradicts_convention" in f for f in verdict.flags)


def test_units_correction_reproduces_the_filers_own_declared_total() -> None:
    """The strongest possible confirmation the inferred scale is right: the
    corrected sum lands on the number the filer wrote on its own summary page.

    As filed the rows sum to 1,804,658; the cover page declares 1,804,658,000.
    The ratio is exactly 1000.
    """
    filing, holdings = load("units-2023_cullinan_2022q4_thousands")
    verdict = units.detect_scale(holdings, filed_at=date(2023, 1, 11))

    as_filed = sum(h.value_raw or 0 for h in holdings)
    corrected = sum(verdict.to_dollars(h.value_raw) or 0 for h in holdings)

    assert as_filed == 1_804_658
    assert filing.table_value_total == 1_804_658_000
    assert corrected == pytest.approx(filing.table_value_total)
    assert filing.table_value_total / as_filed == pytest.approx(1000.0)


def test_units_control_same_quarter_in_whole_dollars_is_not_rescaled() -> None:
    """Berkshire's filing for the same quarter is in dollars. The detector must
    separate the two rather than assuming a vintage."""
    _filing, holdings = load("units-2023_berkshire_2022q4_dollars")
    verdict = units.detect_scale(holdings, filed_at=date(2023, 2, 14))

    assert verdict.scale == units.DOLLARS
    assert verdict.contradicts_convention is False


def test_units_misread_filing_produces_absurd_prices() -> None:
    """Why it matters: taken at face value, Cullinan's Apple position implies a
    share price of about 13 cents."""
    _filing, holdings = load("units-2023_cullinan_2022q4_thousands")
    apple = next(h for h in holdings if h.cusip == "037833100")

    naive = units.implied_price(apple.value_raw, apple.ssh_prnamt)
    corrected = naive * units.THOUSANDS

    assert naive < 0.20
    assert 100 < corrected < 200  # Apple closed 2022-12-30 at $129.93


# ===========================================================================
# §8.4 — a large option book
# AKUNA SECURITIES LLC, CIK 1529090, period 2026-03-31
# ===========================================================================


def test_options_dominate_a_market_makers_reported_value() -> None:
    """20 of 32 rows carry putCall and account for 99.55% of reported value. A
    fund page that treats `tableValueTotal` as the portfolio shows a $44bn book
    where the real equity holdings are $199m."""
    filing, holdings = load("options-heavy_akuna_2026q1")
    summary = options.summarize(holdings)

    assert len(holdings) == 32
    assert summary.option_row_count == 20
    assert summary.equity_row_count == 12
    assert summary.option_value_share == pytest.approx(0.9955, abs=0.0005)
    assert summary.is_material is True
    assert filing.table_value_total == 44_137_360_696


def test_options_excluded_equity_book_is_two_hundred_times_smaller() -> None:
    _filing, holdings = load("options-heavy_akuna_2026q1")

    equity_only = options.portfolio_value(holdings)
    everything = options.portfolio_value(holdings, include_options=True)

    assert equity_only == 199_153_213
    assert everything == 44_137_360_696
    assert (everything - equity_only) / equity_only > 200


def test_options_material_exposure_is_flagged() -> None:
    _filing, holdings = load("options-heavy_akuna_2026q1")
    assert any("material_option_exposure" in f for f in options.summarize(holdings).flags)


def test_options_basis_is_reported_unknown_rather_than_guessed() -> None:
    """Akuna holds options on names it holds no equity in, so the same-filing
    price comparison has nothing to compare against. Saying so is correct; an
    external price provider (Phase 3) is what resolves it."""
    _filing, holdings = load("options-heavy_akuna_2026q1")
    summary = options.summarize(holdings)

    assert summary.basis_counts.get(options.UNKNOWN) == 20
    assert any("option_basis_undetermined" in f for f in summary.flags)


def test_options_are_a_tier_a_risk_taker_signal() -> None:
    """§13.2 Tier A: index funds and nearly all wealth managers never hold puts."""
    _filing, akuna = load("options-heavy_akuna_2026q1")
    _f2, hirtle = load("ria-etf_hirtle_2026q1")

    assert options.summarize(akuna).uses_options is True
    assert options.summarize(hirtle).uses_options is False


# ===========================================================================
# §8.2 — a NEW HOLDINGS amendment
# ExodusPoint Capital Management LP, CIK 1736225, period 2026-03-31
# ===========================================================================


def test_amendment_is_declared_new_holdings() -> None:
    amendment, rows = load("amendment-new-holdings_exoduspoint_2026q1_amendment", "AMD")
    assert amendment.submission_type == "13F-HR/A"
    assert amendment.amendment_type == "NEW HOLDINGS"
    assert len(rows) == 41 == amendment.table_entry_total


def test_amendment_replay_appends_rather_than_replaces() -> None:
    original, orig_rows = load("amendment-new-holdings_exoduspoint_2026q1_original", "ORIG")
    amendment, amd_rows = load("amendment-new-holdings_exoduspoint_2026q1_amendment", "AMD")

    resolved = replay(
        [
            (ParsedFiling(original, orig_rows), date(2026, 5, 14)),
            (ParsedFiling(amendment, amd_rows), date(2026, 5, 15)),
        ]
    )

    assert len(orig_rows) == 1454
    assert len(resolved.holdings) == 1495
    assert [s.action for s in resolved.steps] == ["base", "append"]


def test_amendment_naive_shortcut_destroys_97_percent_of_a_real_book() -> None:
    """The concrete cost of the §8.2 mistake on a real $12.4bn hedge fund.

    "Keep the most recent filing per manager-quarter" leaves 41 of 1,495
    positions and reports a manager who apparently liquidated almost everything.
    """
    original, orig_rows = load("amendment-new-holdings_exoduspoint_2026q1_original", "ORIG")
    amendment, amd_rows = load("amendment-new-holdings_exoduspoint_2026q1_amendment", "AMD")
    filings = [
        (ParsedFiling(original, orig_rows), date(2026, 5, 14)),
        (ParsedFiling(amendment, amd_rows), date(2026, 5, 15)),
    ]

    correct = replay(filings).holdings
    naive = naive_latest_only(filings)

    assert len(correct) == 1495
    assert len(naive) == 41
    assert 1 - len(naive) / len(correct) > 0.97


def test_amendment_both_filings_reconcile_to_their_own_checksums() -> None:
    for stem, rows_expected, value_expected in [
        ("amendment-new-holdings_exoduspoint_2026q1_original", 1454, 12_396_161_314),
        ("amendment-new-holdings_exoduspoint_2026q1_amendment", 41, 196_247_520),
    ]:
        filing, holdings = load(stem)
        check = check_filing(filing, holdings)
        assert check.rows_parsed == rows_expected
        assert check.value_sum_parsed == value_expected == filing.table_value_total


# ===========================================================================
# Confidential treatment — positions withheld
# NORGES BANK, CIK 1374170, period 2025-03-31
# ===========================================================================


def test_confidential_filing_declares_holdings_it_does_not_contain() -> None:
    """Norges Bank petitioned to withhold positions while accumulating. The cover
    page claims 1,743 entries worth $712bn; the information table contains a
    single placeholder row of zeroes."""
    filing, holdings = load("confidential_norges_2025q1_withheld")

    assert filing.is_confidential_omitted is True
    assert filing.table_entry_total == 1743
    assert filing.table_value_total == 712_472_908_814
    assert len(holdings) == 1


def test_confidential_placeholder_row_is_recognisably_empty() -> None:
    _filing, holdings = load("confidential_norges_2025q1_withheld")
    placeholder = holdings[0]

    assert placeholder.name_of_issuer == "NA"
    assert placeholder.cusip == "000000000"
    assert placeholder.value_raw == 0
    assert placeholder.ssh_prnamt == 0


def test_confidential_filing_fails_its_own_checksums_and_warns() -> None:
    """This portfolio must never be presented as complete. Both checksums fail
    and the warning names the reason."""
    filing, holdings = load("confidential_norges_2025q1_withheld")
    check = check_filing(filing, holdings)

    assert check.entry_total_matches is False
    assert check.value_total_matches is False
    assert check.ok is False
    assert any("confidential_treatment" in w for w in check.warnings)


def test_confidential_placeholder_carries_no_scale_information() -> None:
    """A zero-value, zero-share row must not be fed to the unit detector — there
    is no implied price to compute."""
    _filing, holdings = load("confidential_norges_2025q1_withheld")
    assert units.eligible_rows(holdings) == []

    verdict = units.detect_scale(holdings, filed_at=date(2025, 5, 13))
    assert verdict.method == "insufficient-data"


# ===========================================================================
# §8.3 — Fidelity / FMR multi-entity filing
# FMR LLC, CIK 315066, period 2026-03-31
# ===========================================================================


def test_multi_entity_parent_declares_eleven_included_managers() -> None:
    filing, _holdings = load("multi-entity_fmr_llc_2026q1", "0000315066-26-001390")

    assert filing.cik == "0000315066"
    assert filing.provide_info_for_instruction5 is True
    assert filing.other_included_managers_count == 11
    assert filing.table_entry_total == 13_282
    assert filing.table_value_total == 1_898_434_661_409


def test_multi_entity_sub_advisers_file_notices_naming_the_parent() -> None:
    for name, cik in [
        ("multi-entity_fmr_co_llc_2026q1_notice", "0000035368"),
        ("multi-entity_fiam_llc_2026q1_notice", "0001385495"),
    ]:
        filing = parse_primary_doc((FIXTURES / f"{name}.xml").read_bytes(), accession=name)
        assert filing.is_notice is True
        assert filing.has_holdings is False
        assert filing.cik == cik
        assert [m.cik for m in filing.other_managers] == ["0000315066"]


def test_multi_entity_notice_does_not_mark_the_parent_as_a_duplicate() -> None:
    """Regression. A 13F-NT names the manager who reports ON ITS BEHALF — the
    opposite of "this filing includes your holdings". Reading the arrow the wrong
    way marks FMR LLC as covered and drops a $1.9tn filer, the largest in the
    dataset, out of every cross-manager aggregate.
    """
    parent, _ = load("multi-entity_fmr_llc_2026q1", "PARENT")
    notice = parse_primary_doc(
        (FIXTURES / "multi-entity_fmr_co_llc_2026q1_notice.xml").read_bytes(), accession="NOTICE"
    )

    graph = build_affiliate_graph(
        [
            identity_of(parent, (), reported_value=parent.table_value_total or 0),
            identity_of(notice, ()),
        ]
    )

    assert graph.is_covered("PARENT") is False, "the trillion-dollar filer must survive"
    assert graph.is_covered("NOTICE") is True
    assert "PARENT" in graph.primary_accessions


# ===========================================================================
# §13.2 — the classifier's contrast pair
# Hirtle & Co (RIA, ETF book) vs Pershing Square (concentrated activist)
# ===========================================================================


def test_ria_portfolio_is_dominated_by_third_party_etfs() -> None:
    """The wealth-manager tell (§13.2 anti-signals). Hirtle's top holdings are
    SPY, IEFA, IVV, EFA and IEMG — third-party index products, not views."""
    filing, holdings = load("ria-etf_hirtle_2026q1")
    positions = aggregate_positions(holdings)
    total = sum(p.value for p in positions)

    assert filing.table_entry_total == 112
    assert filing.table_value_total == 2_919_333_564

    top = sorted(positions, key=lambda p: -p.value)[:5]
    assert all("ETF" in (p.display_issuer or "") for p in top)
    assert sum(p.value for p in top) / total > 0.50


def test_activist_portfolio_is_concentrated_operating_companies() -> None:
    filing, holdings = load("ria-etf_contrast_pershing_2026q1")
    positions = aggregate_positions(holdings)

    assert filing.table_entry_total == 11
    assert not any("ETF" in (p.display_issuer or "") for p in positions)


def test_concentration_alone_fails_to_separate_them() -> None:
    """The finding that makes §13 hard, on real data.

    Hirtle's top-10 weight is ~78% — high enough to look like a concentrated
    risk-taker on that metric alone. Position count does not separate them
    reliably either. What does separate them is the ETF-dominance anti-signal,
    which is why §13.2 calls it "extremely reliable" and why a classifier built
    on concentration alone would tier a wealth manager as an activist.
    """

    def top10_weight(stem: str) -> float:
        _filing, holdings = load(stem)
        positions = sorted(aggregate_positions(holdings), key=lambda p: -p.value)
        total = sum(p.value for p in positions)
        return sum(p.value for p in positions[:10]) / total

    hirtle = top10_weight("ria-etf_hirtle_2026q1")
    pershing = top10_weight("ria-etf_contrast_pershing_2026q1")

    assert hirtle > 0.70, "the RIA looks concentrated by this measure"
    assert pershing > 0.95
    assert pershing - hirtle < 0.30, "the gap is too small to classify on"


# ===========================================================================
# Fixture provenance
# ===========================================================================


@pytest.mark.parametrize(
    "case",
    [
        "units-2023",
        "options-heavy",
        "amendment-new-holdings",
        "confidential",
        "multi-entity",
        "ria-etf",
        "cusip-change",
        "split-nvda",
    ],
)
def test_every_fixture_records_its_provenance(case: str) -> None:
    """Each fixture ships a metadata file naming the real filing it came from, so
    a future reader can re-fetch and re-verify rather than trusting the bytes."""
    payload = meta(case)
    blob = json.dumps(payload).lower()
    assert "accession" in blob
    assert "cusip" in blob or "cik" in blob
