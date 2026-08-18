"""§8.2 — amendment replay.

The load-bearing tests are the two that show the naive shortcut producing a
different, wrong answer: `test_new_holdings_amendment_*`.
"""

from __future__ import annotations

from datetime import date

import pytest

from filingscope.normalize.amendments import (
    ResolvedPeriod,
    naive_latest_only,
    replay,
)
from filingscope.parse.models import Filing, Holding, ParsedFiling

CIK = "0000012345"
PERIOD = date(2026, 3, 31)


def _filing(accession: str, **kw) -> Filing:
    base = {
        "accession": accession,
        "cik": CIK,
        "submission_type": "13F-HR",
        "report_type": "13F HOLDINGS REPORT",
        "period_of_report": PERIOD,
        "filing_manager_name": "Test Manager LP",
    }
    return Filing(**{**base, **kw})


def _rows(n: int, start: int = 1, prefix: str = "ISSUER") -> tuple[Holding, ...]:
    return tuple(
        Holding(
            row_num=i,
            name_of_issuer=f"{prefix} {i}",
            title_of_class="COM",
            cusip=f"{i:09d}",
            value_raw=1_000_000,
            ssh_prnamt=10_000,
            ssh_prnamt_type="SH",
        )
        for i in range(start, start + n)
    )


def _original(accession="0000000000-26-000001", rows=200) -> ParsedFiling:
    return ParsedFiling(_filing(accession, table_entry_total=rows), _rows(rows))


def _amendment(accession: str, rows: tuple[Holding, ...], amendment_type: str | None, no: int = 1):
    return ParsedFiling(
        _filing(
            accession,
            submission_type="13F-HR/A",
            is_amendment=True,
            amendment_no=no,
            amendment_type=amendment_type,
            table_entry_total=len(rows),
        ),
        rows,
    )


# --- the base case ---------------------------------------------------------


def test_single_original_filing() -> None:
    out = replay([(_original(rows=200), date(2026, 5, 15))])
    assert len(out.holdings) == 200
    assert [s.action for s in out.steps] == ["base"]
    assert out.effective_accession == "0000000000-26-000001"
    assert out.flags == ()


def test_provenance_is_recorded() -> None:
    out = replay([(_original(rows=3), date(2026, 5, 15))])
    assert {h.accession for h in out.holdings} == {"0000000000-26-000001"}
    assert [h.row_num for h in out.holdings] == [1, 2, 3]


# --- RESTATEMENT: replaces -------------------------------------------------


def test_restatement_replaces_the_original() -> None:
    out = replay(
        [
            (_original(rows=200), date(2026, 5, 15)),
            (
                _amendment("0000000000-26-000002", _rows(180), "RESTATEMENT"),
                date(2026, 6, 20),
            ),
        ]
    )
    assert len(out.holdings) == 180
    assert {h.accession for h in out.holdings} == {"0000000000-26-000002"}
    assert [s.action for s in out.steps] == ["base", "replace"]


def test_restatement_agrees_with_the_naive_shortcut() -> None:
    """For restatements only, 'keep the latest filing' happens to be correct."""
    filings = [
        (_original(rows=200), date(2026, 5, 15)),
        (_amendment("0000000000-26-000002", _rows(180), "RESTATEMENT"), date(2026, 6, 20)),
    ]
    assert len(replay(filings).holdings) == len(naive_latest_only(filings)) == 180


# --- NEW HOLDINGS: appends -------------------------------------------------


def test_new_holdings_amendment_appends() -> None:
    out = replay(
        [
            (_original(rows=200), date(2026, 5, 15)),
            (
                _amendment("0000000000-26-000002", _rows(3, start=900), "NEW HOLDINGS"),
                date(2026, 6, 20),
            ),
        ]
    )
    assert len(out.holdings) == 203
    assert [s.action for s in out.steps] == ["base", "append"]
    assert {h.accession for h in out.holdings} == {
        "0000000000-26-000001",
        "0000000000-26-000002",
    }


def test_new_holdings_amendment_diverges_from_the_naive_shortcut() -> None:
    """This is the bug the module exists to prevent.

    'Keep the most recent filing per manager-quarter' turns a 200-position book
    into a 3-position book, and the fund page shows a manager who supposedly
    liquidated 98.5% of their portfolio.
    """
    filings = [
        (_original(rows=200), date(2026, 5, 15)),
        (
            _amendment("0000000000-26-000002", _rows(3, start=900), "NEW HOLDINGS"),
            date(2026, 6, 20),
        ),
    ]
    correct = replay(filings).holdings
    naive = naive_latest_only(filings)

    assert len(correct) == 203
    assert len(naive) == 3
    assert len(naive) / len(correct) < 0.02


def test_union_everything_would_double_count_a_restatement() -> None:
    """The opposite shortcut is equally wrong, in the other direction."""
    filings = [
        (_original(rows=200), date(2026, 5, 15)),
        (_amendment("0000000000-26-000002", _rows(200), "RESTATEMENT"), date(2026, 6, 20)),
    ]
    correct = replay(filings).holdings
    naive_union = sum(len(p.holdings) for p, _ in filings)

    assert len(correct) == 200
    assert naive_union == 400


# --- ordering --------------------------------------------------------------


def test_filings_are_replayed_in_filing_order_not_input_order() -> None:
    original = (_original(rows=200), date(2026, 5, 15))
    amendment = (
        _amendment("0000000000-26-000002", _rows(50), "RESTATEMENT"),
        date(2026, 6, 20),
    )
    assert len(replay([amendment, original]).holdings) == 50
    assert len(replay([original, amendment]).holdings) == 50


def test_amendment_number_breaks_same_day_ties() -> None:
    """Filers commonly submit a correction hours after the original."""
    same_day = date(2026, 5, 15)
    out = replay(
        [
            (_amendment("0000000000-26-000003", _rows(10), "RESTATEMENT", no=2), same_day),
            (_amendment("0000000000-26-000002", _rows(50), "RESTATEMENT", no=1), same_day),
            (_original(rows=200), same_day),
        ]
    )
    assert len(out.holdings) == 10
    assert [s.accession for s in out.steps][-1] == "0000000000-26-000003"


def test_successive_amendments_compose() -> None:
    out = replay(
        [
            (_original(rows=100), date(2026, 5, 15)),
            (
                _amendment("0000000000-26-000002", _rows(5, start=900), "NEW HOLDINGS", no=1),
                date(2026, 6, 1),
            ),
            (
                _amendment("0000000000-26-000003", _rows(2, start=950), "NEW HOLDINGS", no=2),
                date(2026, 6, 10),
            ),
        ]
    )
    assert len(out.holdings) == 107


def test_restatement_after_appends_discards_them_all() -> None:
    """A restatement re-sends the whole book, so everything before it is void."""
    out = replay(
        [
            (_original(rows=100), date(2026, 5, 15)),
            (
                _amendment("0000000000-26-000002", _rows(5, start=900), "NEW HOLDINGS", no=1),
                date(2026, 6, 1),
            ),
            (_amendment("0000000000-26-000003", _rows(120), "RESTATEMENT", no=2), date(2026, 7, 1)),
        ]
    )
    assert len(out.holdings) == 120
    assert {h.accession for h in out.holdings} == {"0000000000-26-000003"}
    assert [s.action for s in out.steps] == ["base", "append", "replace"]


# --- undeclared amendment type ---------------------------------------------


def test_large_undeclared_amendment_inferred_as_restatement() -> None:
    out = replay(
        [
            (_original(rows=200), date(2026, 5, 15)),
            (_amendment("0000000000-26-000002", _rows(190), None), date(2026, 6, 20)),
        ]
    )
    assert len(out.holdings) == 190
    assert any("amendment_type_inferred" in f and "RESTATEMENT" in f for f in out.flags)


def test_small_undeclared_amendment_inferred_as_new_holdings() -> None:
    out = replay(
        [
            (_original(rows=200), date(2026, 5, 15)),
            (_amendment("0000000000-26-000002", _rows(4, start=900), None), date(2026, 6, 20)),
        ]
    )
    assert len(out.holdings) == 204
    assert any("amendment_type_inferred" in f and "NEW HOLDINGS" in f for f in out.flags)


def test_unrecognised_amendment_type_falls_back_to_inference() -> None:
    out = replay(
        [
            (_original(rows=100), date(2026, 5, 15)),
            (
                _amendment("0000000000-26-000002", _rows(2, start=900), "CORRECTION"),
                date(2026, 6, 20),
            ),
        ]
    )
    assert len(out.holdings) == 102
    assert any("amendment_type_inferred" in f for f in out.flags)


def test_amendment_with_no_original_becomes_the_base() -> None:
    """Originals are sometimes missing from the index; an amendment alone is
    better than nothing, and must not append to an empty book and be flagged as
    an increment."""
    out = replay([(_amendment("0000000000-26-000002", _rows(30), None), date(2026, 6, 20))])
    assert len(out.holdings) == 30
    assert [s.action for s in out.steps] == ["replace"]


# --- notices ---------------------------------------------------------------


def test_notice_filing_contributes_nothing_but_is_recorded() -> None:
    notice = ParsedFiling(_filing("0000000000-26-000009", submission_type="13F-NT"), ())
    out = replay([(notice, date(2026, 5, 15))])
    assert out.holdings == ()
    assert [s.action for s in out.steps] == ["skip"]
    assert any("notice_filing_present" in f for f in out.flags)


def test_notice_does_not_wipe_a_real_holdings_report() -> None:
    """A manager can file an NT for one entity and an HR for another in the same
    period. The NT must not be read as 'went to cash' (§8.8)."""
    notice = ParsedFiling(_filing("0000000000-26-000009", submission_type="13F-NT"), ())
    out = replay(
        [
            (_original(rows=40), date(2026, 5, 15)),
            (notice, date(2026, 5, 20)),
        ]
    )
    assert len(out.holdings) == 40


# --- degenerate inputs -----------------------------------------------------


def test_no_filings() -> None:
    out = replay([], cik=CIK, period=PERIOD)
    assert out.holdings == ()
    assert out.steps == ()
    assert out.effective_accession is None


def test_two_originals_are_flagged() -> None:
    out = replay(
        [
            (_original("0000000000-26-000001", rows=10), date(2026, 5, 15)),
            (_original("0000000000-26-000005", rows=20), date(2026, 5, 16)),
        ]
    )
    assert len(out.holdings) == 20
    assert any("multiple_original_filings" in f for f in out.flags)


def test_replay_is_idempotent() -> None:
    """Ingest re-runs constantly as amendments arrive; the same inputs must give
    byte-identical output every time."""
    filings = [
        (_original(rows=100), date(2026, 5, 15)),
        (_amendment("0000000000-26-000002", _rows(5, start=900), "NEW HOLDINGS"), date(2026, 6, 1)),
    ]
    a: ResolvedPeriod = replay(filings)
    b: ResolvedPeriod = replay(list(reversed(filings)))
    assert a.holdings == b.holdings
    assert a.steps == b.steps


@pytest.mark.parametrize("declared", ["restatement", "Restatement", "RESTATEMENT"])
def test_declared_type_is_case_insensitive(declared: str) -> None:
    out = replay(
        [
            (_original(rows=100), date(2026, 5, 15)),
            (_amendment("0000000000-26-000002", _rows(3), declared), date(2026, 6, 1)),
        ]
    )
    assert len(out.holdings) == 3
    assert out.flags == ()
