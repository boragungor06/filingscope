"""§8.3 — affiliated filers, intra-filing aggregation, and cross-filing dedup."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from filingscope.normalize.affiliates import (
    aggregate_positions,
    build_affiliate_graph,
    identity_of,
    normalize_file_number,
)
from filingscope.parse.infotable import parse_infotable
from filingscope.parse.models import Filing, Holding, OtherManager
from filingscope.parse.primary_doc import parse_primary_doc

FIXTURES = Path(__file__).parent / "fixtures"
PERIOD = date(2026, 6, 30)
AAPL = "037833100"


# --- file number normalisation --------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("028-04545", "28-4545"),
        ("28-4545", "28-4545"),
        ("28-04545", "28-4545"),
        (" 028 - 4545 ", "28-4545"),
        ("28-2226", "28-2226"),
        (None, None),
        ("", None),
    ],
)
def test_normalize_file_number(raw: str | None, expected: str | None) -> None:
    """The same entity is `028-04545` on its own cover page and `28-4545` when
    another manager names it. Without normalisation every lookup misses and the
    dedup silently does nothing."""
    assert normalize_file_number(raw) == expected


def test_berkshire_self_and_referenced_numbers_are_comparable() -> None:
    filing = parse_primary_doc(
        (FIXTURES / "berkshire_2026q2_primary_doc.xml").read_bytes(), accession="X"
    )
    assert normalize_file_number(filing.form_13f_file_number) == "28-4545"
    referenced = {normalize_file_number(o.form_13f_file_number) for o in filing.other_managers}
    assert "28-2226" in referenced
    assert None not in referenced


# --- cross-filing coverage graph ------------------------------------------


def _filing(accession: str, cik: str, file_number: str, others=(), **kw) -> Filing:
    return Filing(
        accession=accession,
        cik=cik,
        submission_type="13F-HR",
        report_type="13F HOLDINGS REPORT",
        period_of_report=PERIOD,
        filing_manager_name=kw.pop("name", f"Manager {cik}"),
        form_13f_file_number=file_number,
        other_managers=tuple(
            OtherManager(sequence_number=i, name=f"Sub {i}", form_13f_file_number=fn)
            for i, fn in enumerate(others, start=1)
        ),
        other_included_managers_count=len(others) or None,
        **kw,
    )


def test_parent_covers_its_named_subsidiary() -> None:
    parent = identity_of(
        _filing("A", "0000000001", "028-00001", others=["28-2"], table_value_total=900)
    )
    sub = identity_of(_filing("B", "0000000002", "028-00002", table_value_total=100))

    graph = build_affiliate_graph([parent, sub])

    assert graph.is_covered("B") is True
    assert graph.is_covered("A") is False
    assert graph.primary_accessions == frozenset({"A"})
    assert graph.covered_by["B"] == frozenset({"A"})


def test_zero_padding_mismatch_does_not_break_coverage() -> None:
    """The realistic form of the bug: parent writes `28-2`, sub writes `028-00002`."""
    parent = identity_of(_filing("A", "0000000001", "028-00001", others=["28-2"]))
    sub = identity_of(_filing("B", "0000000002", "028-00002"))
    assert build_affiliate_graph([parent, sub]).covered_accessions == frozenset({"B"})


def test_unrelated_filers_are_all_primary() -> None:
    a = identity_of(_filing("A", "0000000001", "028-00001"))
    b = identity_of(_filing("B", "0000000002", "028-00002"))
    graph = build_affiliate_graph([a, b])
    assert graph.primary_accessions == frozenset({"A", "B"})
    assert graph.covered_accessions == frozenset()


def test_subsidiary_that_does_not_file_separately_is_not_a_problem() -> None:
    """Berkshire names 14 affiliates; most do not file their own 13F, so there is
    nothing to exclude."""
    parent = identity_of(_filing("A", "0000000001", "028-00001", others=["28-2", "28-3", "28-4"]))
    graph = build_affiliate_graph([parent])
    assert graph.covered_accessions == frozenset()
    assert graph.primary_accessions == frozenset({"A"})


def test_coverage_by_cik_when_file_numbers_are_absent() -> None:
    parent = Filing(
        accession="A",
        cik="0000000001",
        submission_type="13F-HR",
        report_type="13F HOLDINGS REPORT",
        period_of_report=PERIOD,
        filing_manager_name="Parent",
        other_managers=(OtherManager(sequence_number=1, name="Sub", cik="0000000002"),),
    )
    sub = _filing("B", "0000000002", "028-00002")
    graph = build_affiliate_graph([identity_of(parent), identity_of(sub)])
    assert graph.covered_accessions == frozenset({"B"})


def test_a_notice_is_covered_by_the_manager_it_names_not_the_reverse() -> None:
    """The arrow points the other way for a 13F-NT.

    A notice says "my holdings are reported by X", which makes the notice the
    covered party. Reading it as "this filing includes X's holdings" marks the
    parent as a duplicate — for the Fidelity complex that would drop a $1.9tn
    filer out of every aggregate.
    """
    parent = identity_of(_filing("PARENT", "0000000001", "028-00001", table_value_total=900))
    notice = identity_of(
        Filing(
            accession="NOTICE",
            cik="0000000002",
            submission_type="13F-NT",
            report_type="13F NOTICE",
            period_of_report=PERIOD,
            filing_manager_name="Sub Adviser",
            other_managers=(OtherManager(sequence_number=1, name="Parent", cik="0000000001"),),
        )
    )

    assert notice.reports_holdings is False
    graph = build_affiliate_graph([parent, notice])

    assert graph.is_covered("PARENT") is False
    assert graph.is_covered("NOTICE") is True
    assert graph.covered_by["NOTICE"] == frozenset({"PARENT"})


def test_mutual_coverage_keeps_the_larger_book() -> None:
    """Two entities each naming the other would otherwise exclude both, leaving
    the securities absent from aggregates entirely."""
    a = identity_of(_filing("A", "0000000001", "028-00001", others=["28-2"], table_value_total=900))
    b = identity_of(_filing("B", "0000000002", "028-00002", others=["28-1"], table_value_total=100))

    graph = build_affiliate_graph([a, b])

    assert "A" in graph.primary_accessions
    assert graph.covered_accessions == frozenset({"B"})
    assert any("mutual_coverage" in f for f in graph.flags)


def test_unresolvable_other_managers_are_flagged() -> None:
    """The filer says it combines other managers but names none we can match, so
    an invisible double count is possible."""
    filing = Filing(
        accession="A",
        cik="0000000001",
        submission_type="13F-HR",
        report_type="13F HOLDINGS REPORT",
        period_of_report=PERIOD,
        filing_manager_name="Parent",
        other_included_managers_count=7,
    )
    graph = build_affiliate_graph([identity_of(filing)])
    assert any("unresolvable_other_managers" in f for f in graph.flags)


def test_empty_input() -> None:
    graph = build_affiliate_graph([])
    assert graph.primary_accessions == frozenset()
    assert graph.covered_accessions == frozenset()


# --- intra-filing aggregation ---------------------------------------------


def _row(row_num: int, cusip=AAPL, shares=1000, value=250_000, **kw) -> Holding:
    base = {
        "name_of_issuer": "APPLE INC",
        "title_of_class": "COM",
        "cusip": cusip,
        "value_raw": value,
        "ssh_prnamt": shares,
        "ssh_prnamt_type": "SH",
    }
    return Holding(row_num=row_num, **{**base, **kw})


def test_sub_adviser_lots_are_summed_not_deduplicated() -> None:
    """These rows are separate lots of one holding. Deduplicating them would
    understate the manager's real position."""
    rows = [_row(1, shares=1000, value=250_000), _row(2, shares=500, value=125_000)]
    (position,) = aggregate_positions(rows)
    assert position.shares == 1500
    assert position.value == 375_000
    assert position.row_count == 2


def test_option_and_share_rows_never_merge() -> None:
    rows = [_row(1, shares=1000), _row(2, shares=500, put_call="Put")]
    positions = aggregate_positions(rows)
    assert len(positions) == 2
    assert {p.is_option for p in positions} == {True, False}
    assert next(p for p in positions if p.is_option).put_call == "Put"


def test_puts_and_calls_are_separate_legs() -> None:
    rows = [_row(1, put_call="Put"), _row(2, put_call="Call")]
    assert len(aggregate_positions(rows)) == 2


def test_voting_authority_is_summed() -> None:
    rows = [
        _row(1, voting_sole=1000, voting_shared=0, voting_none=0),
        _row(2, voting_sole=400, voting_shared=100, voting_none=0),
    ]
    (position,) = aggregate_positions(rows)
    assert (position.voting_sole, position.voting_shared, position.voting_none) == (1400, 100, 0)


def test_other_manager_sequences_are_collected_and_deduplicated() -> None:
    rows = [_row(1, other_manager="4"), _row(2, other_manager="2,4,11")]
    (position,) = aggregate_positions(rows)
    assert position.other_manager_sequences == (2, 4, 11)


def test_discretions_are_collected() -> None:
    rows = [_row(1, investment_discretion="SOLE"), _row(2, investment_discretion="DFND")]
    (position,) = aggregate_positions(rows)
    assert set(position.discretions) == {"SOLE", "DFND"}


def test_positions_sorted_by_value_descending() -> None:
    rows = [_row(1, cusip="000000001", value=100), _row(2, cusip="000000002", value=900)]
    assert [p.cusip for p in aggregate_positions(rows)] == ["000000002", "000000001"]


def test_display_name_is_the_longest_spelling() -> None:
    """Never used for grouping — the CUSIP is the identity (§8.7)."""
    rows = [_row(1, name_of_issuer="ALPHABET INC"), _row(2, name_of_issuer="ALPHABET INC CL C")]
    (position,) = aggregate_positions(rows)
    assert position.display_issuer == "ALPHABET INC CL C"


# --- against the real filing ----------------------------------------------


def test_berkshire_89_rows_aggregate_to_29_positions() -> None:
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    positions = aggregate_positions(holdings)

    assert len(holdings) == 89
    assert len(positions) == 29
    assert sum(p.row_count for p in positions) == 89


def test_berkshire_aggregation_preserves_total_value() -> None:
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    positions = aggregate_positions(holdings)
    assert sum(p.value for p in positions) == 299_253_556_246


def test_berkshire_apple_position_is_the_sum_of_its_lots() -> None:
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    apple = next(p for p in aggregate_positions(holdings) if p.cusip == AAPL)

    raw_rows = [h for h in holdings if h.cusip == AAPL]
    assert apple.row_count == len(raw_rows)
    assert apple.shares == sum(h.ssh_prnamt or 0 for h in raw_rows)
    assert apple.shares == 227_917_808
    assert apple.value == 65_950_296_923
