"""Layer 3 delta engine — §8.5 and §8.6 applied to a boundary, and the
constraint that a published boundary may never move afterwards.

Every fixture here is synthetic and in-memory, so the suite runs with no network
and no store. The real-data reconciliation lives outside the suite; what is
pinned here is the arithmetic and the invariants.
"""

from __future__ import annotations

from datetime import date
from fractions import Fraction
from pathlib import Path

import duckdb
import pytest

from filingscope.derive import deltas
from filingscope.normalize import identifiers, splits
from filingscope.normalize.issuers import cusip_check_digit
from filingscope.store.db import connect_memory

Q0 = date(2023, 12, 31)
Q1 = date(2024, 3, 31)
Q2 = date(2024, 6, 30)
Q3 = date(2024, 9, 30)
Q4 = date(2024, 12, 31)


# ---------------------------------------------------------------------------
# Fixture construction
# ---------------------------------------------------------------------------


def cusip(base8: str) -> str:
    """A syntactically valid nine-character CUSIP from an eight-character base.

    The check digit matters: `identifiers` halves the confidence of any
    succession whose identifiers fail their own check digit, which is enough to
    push a perfect consensus below MIN_CONFIDENCE. A fixture with an invented
    ninth character would quietly test nothing.
    """
    digit = cusip_check_digit(base8)
    assert digit is not None
    return f"{base8}{digit}"


NVDA = cusip("67066G10")  # the security that splits
FLAT = cusip("03783310")  # a security that does nothing, so the market has context
OLD = cusip("Y8565N30")  # Marshall Islands base — the identifier that is retired
NEW = cusip("G8726X10")  # Bermuda base — its successor
LATER = cusip("G8726T10")  # what NEW becomes on a *later* boundary


@pytest.fixture
def con() -> duckdb.DuckDBPyConnection:
    store = connect_memory()
    deltas.ensure_schema(store)
    try:
        yield store
    finally:
        store.close()


def add_manager(
    con: duckdb.DuckDBPyConnection,
    cik: str,
    period: date,
    *,
    staleness: tuple[int, int] | None = (45, 134),
    covered: bool = False,
    notice_only: bool = False,
) -> None:
    lo, hi = staleness if staleness else (None, None)
    con.execute(
        "INSERT INTO norm.manager_period (cik, period, manager_name, staleness_days_min, "
        "staleness_days_max, is_covered_by_affiliate, is_notice_only) VALUES (?,?,?,?,?,?,?)",
        [cik, period, f"MANAGER {cik}", lo, hi, covered, notice_only],
    )


def add_position(
    con: duckdb.DuckDBPyConnection,
    cik: str,
    period: date,
    security: str,
    shares: int | None,
    value: int | None,
    *,
    leg: str = "EQUITY",
    weight: float | None = None,
    name: str = "ACME CORP",
    basis: str | None = None,
) -> None:
    con.execute(
        "INSERT INTO norm.position (cik, period, cusip, leg, issuer_cusip6, display_name, "
        "shares, value_usd, weight, option_value_basis) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [cik, period, security, leg, security[:6], name, shares, value, weight, basis],
    )


def market_with_a_split(
    con: duckdb.DuckDBPyConnection, *, holders: int = 12, price_before: int = 100
) -> None:
    """A 10-for-1 on NVDA that every holder reports, plus a security that stays put.

    Modelled on the real 2024Q1 -> 2024Q2 boundary: SoftBank's NVDA count went
    1,051,232 -> 10,512,320 with the implied price falling 903.56 -> 123.54, and
    the true share change was exactly zero.
    """
    for i in range(holders):
        cik = f"C{i:04d}"
        add_manager(con, cik, Q1)
        add_manager(con, cik, Q2)
        add_position(con, cik, Q1, NVDA, 1_000, 1_000 * price_before, weight=0.5)
        add_position(con, cik, Q2, NVDA, 10_000, 1_300 * price_before, weight=0.5)
        add_position(con, cik, Q1, FLAT, 500, 50_000, weight=0.5)
        add_position(con, cik, Q2, FLAT, 500, 50_000, weight=0.5)


def market_with_a_rename(con: duckdb.DuckDBPyConnection, *, holders: int = 12) -> None:
    """OLD retired in favour of NEW, one-for-one, with every holder converting."""
    for i in range(holders):
        cik = f"R{i:04d}"
        add_manager(con, cik, Q1)
        add_manager(con, cik, Q2)
        add_position(con, cik, Q1, OLD, 1_200, 24_000, weight=0.5, name="TEEKAY TANKERS LTD")
        add_position(con, cik, Q2, NEW, 1_200, 25_000, weight=0.5, name="TEEKAY TANKERS LTD")
        add_position(con, cik, Q1, FLAT, 500, 50_000, weight=0.5)
        add_position(con, cik, Q2, FLAT, 500, 50_000, weight=0.5)


def rows(con: duckdb.DuckDBPyConnection, **where: object) -> list[dict]:
    clause = " AND ".join(f"{k} = ?" for k in where) or "TRUE"
    cur = con.execute(f"SELECT * FROM mart.position_delta WHERE {clause}", list(where.values()))
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def one(con: duckdb.DuckDBPyConnection, **where: object) -> dict:
    found = rows(con, **where)
    assert len(found) == 1, f"expected exactly one row for {where}, got {len(found)}"
    return found[0]


# ---------------------------------------------------------------------------
# Period discovery
# ---------------------------------------------------------------------------


def test_previous_period_is_the_nearest_built_quarter_not_the_nearest_calendar_one(con):
    """Three built periods, deliberately.

    With only two, "nearest earlier" and "earliest" are the same period and the
    assertion pins nothing — `min` would pass where `max` is meant. Q3 is left
    unbuilt so the other half still holds: the predecessor of Q4 is the nearest
    *built* quarter, not the nearest calendar one.
    """
    add_manager(con, "C1", Q1)
    add_manager(con, "C1", Q2)
    add_manager(con, "C1", Q4)
    assert deltas.built_periods(con) == (Q1, Q2, Q4)
    assert deltas.previous_period(con, Q4) == Q2
    assert deltas.previous_period(con, Q2) == Q1
    assert deltas.previous_period(con, Q1) is None
    assert deltas.boundaries(con) == ((Q1, Q2), (Q2, Q4))


def test_a_first_period_has_no_boundary_and_says_so(con):
    add_manager(con, "C1", Q1)
    add_position(con, "C1", Q1, FLAT, 100, 10_000)
    with pytest.raises(ValueError, match="no built period precedes"):
        deltas.build(con, period=Q1)


def test_a_reversed_boundary_is_refused_rather_than_silently_inverted(con):
    """Matched on this module's own message, not on any message.

    A boundary is directional: handed backwards, every split factor inverts and
    every increase reads as a decrease. `splits.record_scan` happens to refuse a
    reversed span too, so a loose `match=` here would pass with this check
    deleted and pin nothing.
    """
    add_manager(con, "C1", Q1)
    add_manager(con, "C1", Q2)
    with pytest.raises(ValueError, match="prev_period must precede period"):
        deltas.build(con, period=Q1, prev_period=Q2)


# ---------------------------------------------------------------------------
# §8.6 — the split correction
# ---------------------------------------------------------------------------


def test_a_ten_for_one_split_is_not_a_nine_hundred_percent_increase(con):
    market_with_a_split(con)
    report = deltas.build(con, period=Q2)

    assert report.actions_detected == 1
    row = one(con, cik="C0000", cusip=NVDA)
    assert row["classification"] == deltas.HELD
    assert row["raw_classification"] == deltas.ADDED
    assert row["is_split_corrupted"] is True
    assert row["split_factor"] == pytest.approx(10.0)
    assert row["prev_shares_raw"] == 1_000
    assert row["prev_shares_adjusted"] == 10_000
    assert row["share_delta"] == 0
    assert row["share_delta_pct"] == pytest.approx(0.0)


def test_the_split_correction_leaves_untouched_securities_alone(con):
    market_with_a_split(con)
    deltas.build(con, period=Q2)
    row = one(con, cik="C0000", cusip=FLAT)
    assert row["split_factor"] == pytest.approx(1.0)
    assert row["classification"] == deltas.HELD
    assert row["raw_classification"] == deltas.HELD
    assert row["is_split_corrupted"] is False


def test_a_real_increase_on_top_of_a_split_is_still_an_increase(con):
    market_with_a_split(con)
    # One manager doubled its NVDA position across the split: 1,000 -> 20,000
    # raw, which is 10,000 -> 20,000 once the rebasing is removed.
    con.execute(
        "UPDATE norm.position SET shares = 20000 WHERE cik = 'C0000' AND period = ? AND cusip = ?",
        [Q2, NVDA],
    )
    deltas.build(con, period=Q2)
    row = one(con, cik="C0000", cusip=NVDA)
    assert row["classification"] == deltas.ADDED
    assert row["share_delta"] == 10_000
    assert row["share_delta_pct"] == pytest.approx(100.0)
    # A naive engine would also have said ADDED — at +1900%. The correction
    # changed the magnitude, not the verdict, so nothing is flagged as corrupted.
    assert row["raw_classification"] == deltas.ADDED
    assert row["is_split_corrupted"] is False


def test_prev_shares_raw_is_kept_next_to_the_restated_count(con):
    market_with_a_split(con)
    deltas.build(con, period=Q2)
    for row in rows(con, cusip=NVDA):
        assert row["prev_shares_raw"] == 1_000
        assert row["prev_shares_adjusted"] == row["prev_shares_raw"] * row["split_factor"]


def test_the_boundary_scan_is_recorded_even_when_it_finds_nothing(con):
    for i in range(3):
        cik = f"C{i}"
        add_manager(con, cik, Q1)
        add_manager(con, cik, Q2)
        add_position(con, cik, Q1, FLAT, 500, 50_000)
        add_position(con, cik, Q2, FLAT, 500, 50_000)
    deltas.build(con, period=Q2)
    scans = con.execute(
        "SELECT period_before, period_after FROM ref.corporate_action_scan"
    ).fetchall()
    assert scans == [(Q1, Q2)]


# ---------------------------------------------------------------------------
# §8.5 — the succession correction
# ---------------------------------------------------------------------------


def test_a_cusip_change_is_one_continued_position_not_an_exit_plus_an_initiation(con):
    market_with_a_rename(con)
    report = deltas.build(con, period=Q2)

    assert report.successions_detected == 1
    assert report.identity_changes == 12

    row = one(con, cik="R0000", cusip=NEW)
    assert row["prev_cusip"] == OLD
    assert row["is_identity_change"] is True
    assert row["succession_confidence"] is not None and row["succession_confidence"] >= 0.65
    assert row["classification"] == deltas.HELD
    assert row["share_delta"] == 0
    assert not rows(con, cik="R0000", cusip=OLD)
    assert not rows(con, cik="R0000", classification=deltas.EXITED)
    assert not rows(con, cik="R0000", classification=deltas.NEW)


def test_without_the_succession_rule_the_same_market_reads_as_an_exit_and_an_initiation(con):
    """The counterfactual, so the correction is measured rather than asserted."""
    market_with_a_rename(con)
    deltas.build(con, period=Q2, detect=False)  # nothing detected, nothing stored

    assert one(con, cik="R0000", cusip=OLD)["classification"] == deltas.EXITED
    assert one(con, cik="R0000", cusip=NEW)["classification"] == deltas.NEW


def test_an_exited_position_keeps_the_identifier_it_last_carried(con):
    market_with_a_split(con)
    con.execute(
        "DELETE FROM norm.position WHERE cik = 'C0000' AND period = ? AND cusip = ?", [Q2, FLAT]
    )
    deltas.build(con, period=Q2)
    row = one(con, cik="C0000", cusip=FLAT)
    assert row["classification"] == deltas.EXITED
    assert row["cusip"] == FLAT
    assert row["prev_cusip"] == FLAT
    assert row["shares"] == 0
    assert row["prev_shares_raw"] == 500
    assert row["share_delta"] == -500
    assert row["share_delta_pct"] == pytest.approx(-100.0)


def test_a_position_that_left_during_a_rename_keeps_the_identifier_it_last_carried(con):
    """The one case where "last carried" and "the live identity" disagree.

    A manager that held the retired identifier and then held nothing at all has
    no later snapshot, so there is no current identifier for the row to take.
    Keying it on the successor would file an exit under an identifier this
    manager never reported, and would put it in the successor's holder history
    on a quarter where it held none of it. The identifier the position last
    carried is the only one the record supports.
    """
    market_with_a_rename(con)
    add_manager(con, "QUITTER", Q1)
    add_manager(con, "QUITTER", Q2)
    add_position(con, "QUITTER", Q1, OLD, 1_200, 24_000, name="TEEKAY TANKERS LTD")
    add_position(con, "QUITTER", Q2, FLAT, 500, 50_000)

    report = deltas.build(con, period=Q2)
    assert report.successions_detected == 1

    row = one(con, cik="QUITTER", cusip=OLD)
    assert row["classification"] == deltas.EXITED
    assert row["prev_cusip"] == OLD
    assert row["shares"] == 0
    assert row["is_identity_change"] is False, "nothing was converted; the position left"
    assert not rows(con, cik="QUITTER", cusip=NEW)


def test_a_straggler_still_filing_the_retired_identifier_is_keyed_on_the_live_one(con):
    """CIK 0000312069 filed amendments carrying Y8565N300 a year after the change.

    A row keyed on what that manager typed would sit under a dead identifier
    while every other holder of the same security sits under the live one, and
    the security's holder list would silently lose them.
    """
    market_with_a_rename(con)
    con.execute(
        "UPDATE norm.position SET cusip = ? WHERE cik = 'R0000' AND period = ? AND cusip = ?",
        [OLD, Q2, NEW],
    )
    deltas.build(con, period=Q2)

    row = one(con, cik="R0000", cusip=NEW)
    assert row["prev_cusip"] == OLD
    assert row["is_identity_change"] is True, "the row is keyed on the successor"
    assert row["succession_confidence"] is not None
    assert row["classification"] == deltas.HELD
    # Restated by nothing: this manager converted nothing, so applying the
    # cohort's exchange ratio to them would invent a change.
    assert row["split_factor"] == pytest.approx(1.0)
    assert f"filed_retired_identifier_{OLD}_at_period" in row["quality_flags"]
    assert not rows(con, cik="R0000", cusip=OLD)


def test_a_straggler_is_not_restated_by_an_exchange_ratio_it_never_received(con):
    """The same shape as above, but with a reverse split inside the rename.

    Twelve managers converted 12,000 shares of the retired identifier into 1,200
    of the successor; one kept filing the retired identifier and its 12,000
    shares, unchanged. Restating that manager by the cohort's 1-for-10 would
    report an untouched position as a tenfold increase — the §8.6 failure
    reintroduced through the §8.5 correction.
    """
    for i in range(12):
        cik = f"R{i:04d}"
        add_manager(con, cik, Q1)
        add_manager(con, cik, Q2)
        add_position(con, cik, Q1, OLD, 12_000, 24_000, name="TEEKAY TANKERS LTD")
        add_position(con, cik, Q2, NEW, 1_200, 25_000, name="TEEKAY TANKERS LTD")
    add_manager(con, "STRAGGLER", Q1)
    add_manager(con, "STRAGGLER", Q2)
    add_position(con, "STRAGGLER", Q1, OLD, 12_000, 24_000, name="TEEKAY TANKERS LTD")
    add_position(con, "STRAGGLER", Q2, OLD, 12_000, 25_000, name="TEEKAY TANKERS LTD")

    report = deltas.build(con, period=Q2)
    assert report.successions_detected == 1

    converted = one(con, cik="R0000", cusip=NEW)
    assert converted["split_factor"] == pytest.approx(0.1)
    assert converted["prev_shares_raw"] == 12_000
    assert converted["prev_shares_adjusted"] == 1_200
    assert converted["classification"] == deltas.HELD
    assert converted["raw_classification"] == deltas.TRIMMED

    straggler = one(con, cik="STRAGGLER", cusip=NEW)
    assert straggler["split_factor"] == pytest.approx(1.0)
    assert straggler["prev_shares_adjusted"] == 12_000
    assert straggler["shares"] == 12_000
    assert straggler["classification"] == deltas.HELD
    assert straggler["raw_classification"] == deltas.HELD


def test_a_split_and_a_succession_on_one_event_are_not_multiplied_together(con):
    """The real AstraZeneca 2026Q1 shape, reduced.

    The retired identifier carries a §8.6 verdict of its own — inferred from the
    managers who kept filing it — *and* a §8.5 succession whose exchange ratio
    the switching cohort agreed on. Both describe the same corporate event from
    different sides. Composing them squares the correction: on the real
    boundary that restates a switcher's 48,643,827 ADRs as 12,158,560 rather
    than 24,321,914, and every holder of the name flips from a decreased
    position to an increased one.

    The switching cohort's ratio is measured end to end and therefore wins; the
    §8.6 verdict is what applies to whoever never switched.
    """
    # 30 managers convert OLD -> NEW at one new share for two old.
    for i in range(30):
        cik = f"S{i:04d}"
        add_manager(con, cik, Q1)
        add_manager(con, cik, Q2)
        add_position(con, cik, Q1, OLD, 12_000, 240_000, name="ASTRAZENECA PLC")
        add_position(con, cik, Q2, NEW, 6_000, 240_000, name="ASTRAZENECA PLC")
    # 8 keep filing OLD, whose own count halves — enough for §8.6 to fire on it.
    for i in range(8):
        cik = f"T{i:04d}"
        add_manager(con, cik, Q1)
        add_manager(con, cik, Q2)
        add_position(con, cik, Q1, OLD, 12_000, 240_000, name="ASTRAZENECA PLC")
        add_position(con, cik, Q2, OLD, 6_000, 240_000, name="ASTRAZENECA PLC")
    # 22 leave the name entirely, so OLD is a genuinely retiring identifier.
    for i in range(22):
        cik = f"U{i:04d}"
        add_manager(con, cik, Q1)
        add_manager(con, cik, Q2)
        add_position(con, cik, Q1, OLD, 12_000, 240_000, name="ASTRAZENECA PLC")
        add_position(con, cik, Q2, FLAT, 500, 50_000)

    report = deltas.build(con, period=Q2)
    assert report.successions_detected == 1, "the §8.5 edge must be found"
    assert report.actions_detected == 1, "the §8.6 verdict on the retired identifier too"

    switcher = one(con, cik="S0000", cusip=NEW)
    assert switcher["split_factor"] == pytest.approx(0.5), "0.25 would be the double count"
    assert switcher["prev_shares_adjusted"] == 6_000
    assert switcher["classification"] == deltas.HELD
    flags = switcher["quality_flags"]
    assert any(f.startswith("identity_conversion_supersedes_split_") for f in flags)
    assert not any(f.startswith("split_adjusted_") for f in flags)

    straggler = one(con, cik="T0000", cusip=NEW)
    assert straggler["split_factor"] == pytest.approx(0.5)
    assert straggler["prev_shares_adjusted"] == 6_000
    assert straggler["classification"] == deltas.HELD
    assert "split_adjusted_1-for-2" in straggler["quality_flags"]


def test_a_new_position_has_no_earlier_side(con):
    market_with_a_split(con)
    add_position(con, "C0000", Q2, OLD, 700, 70_000, weight=0.1)
    deltas.build(con, period=Q2)
    row = one(con, cik="C0000", cusip=OLD)
    assert row["classification"] == deltas.NEW
    assert row["prev_cusip"] is None
    assert row["prev_shares_raw"] is None
    assert row["prev_shares_adjusted"] is None
    assert row["share_delta"] == 700
    assert row["is_identity_change"] is False


# ---------------------------------------------------------------------------
# The design constraint: a published boundary may not move
# ---------------------------------------------------------------------------


def _fabricate_later_succession(con: duckdb.DuckDBPyConnection) -> None:
    """A Q2 -> Q3 rename of NEW into LATER, at four shares for one.

    This is the shape that `docs/KNOWN-ISSUES.md` warns about: `share_factor`
    composes to the end of the chain, so an engine that restates by
    `share_factor(prev_cusip)` alone would suddenly scale the Q1 -> Q2 delta by
    four because of something that happened a quarter later.
    """
    evidence = identifiers.SuccessionEvidence(
        holders_before=40,
        holders_after=40,
        switching_managers=40,
        coexisting_holders=0,
        straggler_holders=0,
        precursor_holders=0,
        overlap_old=1.0,
        overlap_new=1.0,
        share_ratio=4.0,
        share_ratio_agreement=1.0,
        value_ratio=1.0,
        price_ratio=0.25,
        name_agreement=1.0,
        name_similarity=1.0,
        cins_prefix_changed=False,
        check_digits_ok=True,
        shares_one_for_one=False,
        conversion_factor=4.0,
        conversion_agreement=1.0,
    )
    identifiers.store_successions(
        con,
        [
            identifiers.CusipSuccession(
                old_cusip=NEW,
                new_cusip=LATER,
                from_period=Q2,
                to_period=Q3,
                confidence=0.95,
                evidence=evidence,
            )
        ],
    )


def _fabricate_other_splits(con: duckdb.DuckDBPyConnection) -> None:
    """Three NVDA actions on spans that are not the Q1 -> Q2 boundary.

    Each defeats a different sloppy reading of the calendar:

    * Q2 -> Q3 (3-for-1) starts after the boundary — the case the design
      constraint is written about, a factor discovered a quarter later;
    * Q1 -> Q3 (7-for-1) starts at the boundary but ends past it;
    * Q0 -> Q2 (5-for-1) *ends exactly at the boundary*, so it survives a
      `period_after = period` filter and is only excluded by chaining the span
      from `prev_period`. Without it that second guard is untested.
    """
    evidence = splits.SplitEvidence(
        holders=200,
        priced_holders=200,
        median_share_ratio=3.0,
        supporting_holders=180,
        support_share=0.9,
        unchanged_share=0.0,
        exact_multiple_share=0.9,
        median_price_ratio=0.33,
        adjusted_price_move=1.0,
        price_improvement=1.0,
    )
    splits.record_actions(
        con,
        [
            splits.CorporateAction(
                cusip=NVDA,
                period_before=Q2,
                period_after=Q3,
                action_type=splits.SPLIT,
                numerator=3,
                denominator=1,
                confidence=0.9,
                method="fixture",
                evidence=evidence,
            ),
            splits.CorporateAction(
                cusip=NVDA,
                period_before=Q1,
                period_after=Q3,
                action_type=splits.SPLIT,
                numerator=7,
                denominator=1,
                confidence=0.9,
                method="fixture",
                evidence=evidence,
            ),
            splits.CorporateAction(
                cusip=NVDA,
                period_before=Q0,
                period_after=Q2,
                action_type=splits.SPLIT,
                numerator=5,
                denominator=1,
                confidence=0.9,
                method="fixture",
                evidence=evidence,
            ),
        ],
    )


def test_a_later_corporate_action_does_not_move_an_earlier_boundary(con):
    market_with_a_split(con)
    market_with_a_rename(con)

    deltas.build(con, period=Q2)
    before = rows(con, period=Q2)
    assert before, "the boundary must produce rows for this to prove anything"

    _fabricate_later_succession(con)
    _fabricate_other_splits(con)

    deltas.build(con, period=Q2)
    after = rows(con, period=Q2)

    def comparable(batch: list[dict]) -> list[tuple]:
        return sorted(
            tuple(
                (k, tuple(v) if isinstance(v, list) else v)
                for k, v in sorted(r.items())
                if k != "built_at"
            )
            for r in batch
        )

    assert comparable(after) == comparable(before)


def test_the_boundary_resolver_ignores_edges_from_other_boundaries(con):
    market_with_a_rename(con)
    deltas.build(con, period=Q2)
    _fabricate_later_succession(con)

    scoped = deltas.boundary_resolver(con, Q1, Q2)
    assert scoped.current(OLD) == NEW
    assert scoped.share_factor(OLD) == 1.0

    unscoped = identifiers.build_resolver(identifiers.load_successions(con))
    assert unscoped.current(OLD) == LATER
    assert unscoped.share_factor(OLD) == 4.0


def test_the_split_factor_is_this_boundarys_and_not_a_composed_span(con):
    market_with_a_split(con)
    deltas.build(con, period=Q2)
    _fabricate_other_splits(con)

    # Loaded unfiltered on purpose: the span, not the loader, has to do the
    # scoping, or the second guard is never exercised.
    everything = splits.load_calendar(con)
    scoped, _declined = deltas.boundary_split_factors(everything, Q1, Q2)
    assert scoped[NVDA].ratio == Fraction(10, 1)

    # The compositions this must not have picked up: 10 x 3 over Q1 -> Q3, and
    # the 5-for-1 recorded over Q0 -> Q2, which ends exactly at the boundary.
    assert everything.ratio(NVDA, Q1, Q3) == Fraction(30, 1)
    assert everything.ratio(NVDA, Q0, Q2) == Fraction(5, 1)


def test_the_split_calendar_is_loaded_scoped_to_this_boundary(con, monkeypatch):
    """The outer of the two §8.6 guards, pinned where it is applied.

    `SplitCalendar.span` is the load-bearing one and the test above proves it
    by loading the calendar unfiltered on purpose. This asserts the build also
    asks the loader for this boundary's cutoff, which is what keeps a store
    holding many quarters of actions from materialising all of them to compute
    one boundary. It is defence in depth, so no output changes when it is
    dropped — which is exactly why it needs pinning at the call site instead.
    """
    market_with_a_split(con)
    calls: list[dict] = []
    real = splits.load_calendar

    def spy(connection, **kwargs):
        calls.append(kwargs)
        return real(connection, **kwargs)

    monkeypatch.setattr(deltas.splits, "load_calendar", spy)
    deltas.build(con, period=Q2)
    assert calls == [{"period_after": Q2}]


def test_the_restatement_factor_is_a_ratio_so_a_longer_chain_cannot_reach_back():
    """The second, independent guard on the design constraint.

    Scoping the resolver is the first: an edge from a later boundary never
    enters it. But `SuccessionResolver.share_factor` composes to the end of
    whatever chain it can see, so restating by `share_factor(prev_cusip)` alone
    would still be wrong the moment the scoping were relaxed or a chain grew
    inside one boundary. Taking the factor as
    `share_factor(prev) / share_factor(current)` is invariant to anything
    appended after `current`, and this pins that form directly — no store, no
    build, just the arithmetic.
    """

    def edge(old: str, new: str, factor: float) -> identifiers.CusipSuccession:
        return identifiers.CusipSuccession(
            old_cusip=old,
            new_cusip=new,
            from_period=Q1,
            to_period=Q2,
            confidence=0.9,
            evidence=identifiers.SuccessionEvidence(
                holders_before=40,
                holders_after=40,
                switching_managers=40,
                coexisting_holders=0,
                straggler_holders=0,
                precursor_holders=0,
                overlap_old=1.0,
                overlap_new=1.0,
                share_ratio=factor,
                share_ratio_agreement=1.0,
                value_ratio=1.0,
                price_ratio=1.0 / factor,
                name_agreement=1.0,
                name_similarity=1.0,
                cins_prefix_changed=False,
                check_digits_ok=True,
                shares_one_for_one=factor == 1.0,
                conversion_factor=factor,
                conversion_agreement=1.0,
            ),
        )

    # OLD -> NEW converted one-for-one; NEW -> LATER, later, at four for one.
    resolver = identifiers.build_resolver([edge(OLD, NEW, 1.0), edge(NEW, LATER, 4.0)])
    assert resolver.share_factor(OLD) == 4.0  # the chain-end product, as documented

    ratio, _split_conf, flags = deltas._restatement(OLD, NEW, resolver, {})
    assert ratio == Fraction(1), "the OLD -> NEW conversion was one-for-one"
    assert f"succession_applied_{OLD}_to_{NEW}" in flags

    # And the manager who filed OLD in both quarters converted nothing at all.
    assert deltas._restatement(OLD, OLD, resolver, {})[0] == Fraction(1)


def test_boundary_successions_keeps_only_edges_that_completed_inside_the_span(con):
    market_with_a_rename(con)
    deltas.build(con, period=Q2)
    _fabricate_later_succession(con)

    stored = identifiers.load_successions(con)
    assert len(stored) == 2
    kept = deltas.boundary_successions(stored, Q1, Q2)
    assert [(s.old_cusip, s.new_cusip) for s in kept] == [(OLD, NEW)]


# ---------------------------------------------------------------------------
# Option legs
# ---------------------------------------------------------------------------


def test_option_legs_get_their_own_rows_and_are_never_merged_with_equity(con):
    market_with_a_split(con)
    add_position(con, "C0000", Q1, FLAT, 100, 9_000, leg="PUT", basis="notional")
    add_position(con, "C0000", Q2, FLAT, 400, 9_500, leg="PUT", basis="notional")
    report = deltas.build(con, period=Q2)

    assert report.option_rows == 1
    equity = one(con, cik="C0000", cusip=FLAT, leg="EQUITY")
    put = one(con, cik="C0000", cusip=FLAT, leg="PUT")
    assert equity["shares"] == 500 and equity["classification"] == deltas.HELD
    assert put["shares"] == 400 and put["classification"] == deltas.ADDED
    assert "option_leg_value_delta_not_comparable_to_equity" in put["quality_flags"]
    assert "option_value_basis_notional" in put["quality_flags"]
    assert "option_leg_value_delta_not_comparable_to_equity" not in equity["quality_flags"]


def test_an_option_leg_is_restated_by_the_same_split_factor_as_the_equity_leg(con):
    market_with_a_split(con)
    add_position(con, "C0000", Q1, NVDA, 100, 10_000, leg="CALL", basis="premium")
    add_position(con, "C0000", Q2, NVDA, 1_000, 13_000, leg="CALL", basis="premium")
    deltas.build(con, period=Q2)
    call = one(con, cik="C0000", cusip=NVDA, leg="CALL")
    assert call["split_factor"] == pytest.approx(10.0)
    assert call["classification"] == deltas.HELD
    assert call["raw_classification"] == deltas.ADDED


def test_option_rows_carry_no_weight_so_no_weight_delta_is_invented(con):
    market_with_a_split(con)
    add_position(con, "C0000", Q1, FLAT, 100, 9_000, leg="PUT")
    add_position(con, "C0000", Q2, FLAT, 400, 9_500, leg="PUT")
    deltas.build(con, period=Q2)
    put = one(con, cik="C0000", cusip=FLAT, leg="PUT")
    assert put["weight"] is None
    assert put["prev_weight"] is None
    assert put["weight_delta"] is None


# ---------------------------------------------------------------------------
# Idempotency, coverage, staleness
# ---------------------------------------------------------------------------


def test_rebuilding_a_boundary_replaces_it_rather_than_duplicating_it(con):
    market_with_a_split(con)
    first = deltas.build(con, period=Q2)
    second = deltas.build(con, period=Q2)
    assert first.rows == second.rows
    stored = con.execute("SELECT count(*) FROM mart.position_delta WHERE period = ?", [Q2])
    assert stored.fetchone()[0] == second.rows
    duplicates = con.execute(
        "SELECT count(*) FROM (SELECT cik, cusip, leg FROM mart.position_delta "
        "WHERE period = ? GROUP BY 1,2,3 HAVING count(*) > 1)",
        [Q2],
    ).fetchone()[0]
    assert duplicates == 0


def test_an_affiliate_covered_manager_is_flagged_but_never_dropped(con):
    market_with_a_split(con)
    con.execute(
        "UPDATE norm.manager_period SET is_covered_by_affiliate = TRUE "
        "WHERE cik = 'C0000' AND period = ?",
        [Q2],
    )
    deltas.build(con, period=Q2)
    row = one(con, cik="C0000", cusip=NVDA)
    assert "manager_covered_by_affiliate" in row["quality_flags"]
    assert row["classification"] == deltas.HELD


def test_every_row_carries_the_disclosure_lag_of_the_snapshot_that_revealed_it(con):
    market_with_a_split(con)
    deltas.build(con, period=Q2)
    for row in rows(con, period=Q2):
        assert "disclosure_lag_days_45_to_134" in row["quality_flags"]


def test_a_missing_staleness_field_is_reported_as_unknown_not_as_zero(con):
    market_with_a_split(con, holders=8)
    con.execute(
        "UPDATE norm.manager_period SET staleness_days_min = NULL, staleness_days_max = NULL "
        "WHERE cik = 'C0000' AND period = ?",
        [Q2],
    )
    deltas.build(con, period=Q2)
    assert "disclosure_lag_unknown" in one(con, cik="C0000", cusip=FLAT)["quality_flags"]


def test_the_staleness_join_recovers_the_full_section_16_fields(con):
    market_with_a_split(con)
    deltas.build(con, period=Q2)
    row = con.execute(
        deltas.STALENESS_JOIN_SQL + " WHERE cik = 'C0000' AND cusip = ? LIMIT 1", [NVDA]
    ).fetchone()
    assert row[-2:] == (45, 134)


def test_a_manager_that_stopped_filing_is_flagged_rather_than_reported_as_exiting(con):
    market_with_a_split(con)
    con.execute("DELETE FROM norm.position WHERE cik = 'C0000' AND period = ?", [Q2])
    con.execute("DELETE FROM norm.manager_period WHERE cik = 'C0000' AND period = ?", [Q2])
    deltas.build(con, period=Q2)
    row = one(con, cik="C0000", cusip=FLAT)
    assert row["classification"] == deltas.EXITED
    assert "manager_absent_from_period_positions_left_the_record" in row["quality_flags"]


def test_a_manager_new_to_the_record_is_flagged_so_its_book_is_not_read_as_buying(con):
    market_with_a_split(con)
    add_manager(con, "LATECOMER", Q2)
    add_position(con, "LATECOMER", Q2, FLAT, 900, 90_000, weight=1.0)
    deltas.build(con, period=Q2)
    row = one(con, cik="LATECOMER", cusip=FLAT)
    assert row["classification"] == deltas.NEW
    assert "manager_absent_from_prev_period_book_is_new_to_the_record" in row["quality_flags"]


# ---------------------------------------------------------------------------
# Classification band
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        (500, deltas.HELD),
        (520, deltas.HELD),  # +4%, inside the default +/-5% band
        (530, deltas.ADDED),  # +6%
        (480, deltas.HELD),  # -4%
        (470, deltas.TRIMMED),  # -6%
        (0, deltas.EXITED),
    ],
)
def test_the_hold_band_comes_from_settings_and_is_applied_symmetrically(con, after, expected):
    market_with_a_split(con, holders=8)
    con.execute(
        "UPDATE norm.position SET shares = ? WHERE cik = 'C0000' AND period = ? AND cusip = ?",
        [after, Q2, FLAT],
    )
    deltas.build(con, period=Q2)
    assert one(con, cik="C0000", cusip=FLAT)["classification"] == expected


def test_a_narrower_hold_band_makes_a_small_change_visible(con):
    market_with_a_split(con, holders=8)
    con.execute(
        "UPDATE norm.position SET shares = 520 WHERE cik = 'C0000' AND period = ? AND cusip = ?",
        [Q2, FLAT],
    )
    deltas.build(con, period=Q2, hold_band_pct=1.0)
    assert one(con, cik="C0000", cusip=FLAT)["classification"] == deltas.ADDED


# ---------------------------------------------------------------------------
# Bookkeeping the whole boundary
# ---------------------------------------------------------------------------


def test_every_position_on_either_side_of_the_boundary_produces_exactly_one_row(con):
    market_with_a_split(con)
    market_with_a_rename(con)
    report = deltas.build(con, period=Q2)

    identities = con.execute(
        """
        SELECT count(*) FROM (
            SELECT DISTINCT cik, leg,
                   CASE WHEN cusip = ? THEN ? ELSE cusip END AS ident
            FROM norm.position WHERE period IN (?, ?)
        )
        """,
        [OLD, NEW, Q1, Q2],
    ).fetchone()[0]
    assert report.rows == identities
    assert sum(report.by_classification.values()) == report.rows


def test_shares_and_values_are_carried_through_unmodified_from_the_later_snapshot(con):
    market_with_a_split(con)
    deltas.build(con, period=Q2)
    row = one(con, cik="C0003", cusip=NVDA)
    assert row["shares"] == 10_000
    assert row["value_usd"] == 130_000
    assert row["prev_value_usd"] == 100_000
    assert row["value_delta_usd"] == 30_000
    assert row["prev_weight"] == pytest.approx(0.5)
    assert row["weight"] == pytest.approx(0.5)
    assert row["weight_delta"] == pytest.approx(0.0)


def test_build_all_covers_every_adjacent_boundary(con):
    market_with_a_split(con)
    for i in range(12):
        cik = f"C{i:04d}"
        add_manager(con, cik, Q3)
        add_position(con, cik, Q3, NVDA, 10_000, 1_400 * 100, weight=0.5)
        add_position(con, cik, Q3, FLAT, 500, 50_000, weight=0.5)
    reports = deltas.build_all(con)
    assert [(r.prev_period, r.period) for r in reports] == [(Q1, Q2), (Q2, Q3)]
    assert con.execute(
        "SELECT DISTINCT period, prev_period FROM mart.position_delta ORDER BY period"
    ).fetchall() == [(Q2, Q1), (Q3, Q2)]


def test_a_position_with_no_share_count_on_either_side_is_not_given_an_invented_delta(con):
    add_manager(con, "C1", Q1)
    add_manager(con, "C1", Q2)
    add_position(con, "C1", Q1, FLAT, None, 10_000)
    add_position(con, "C1", Q2, FLAT, None, 11_000)
    deltas.build(con, period=Q2)
    row = one(con, cik="C1", cusip=FLAT)
    assert row["classification"] == deltas.HELD
    assert row["share_delta"] is None
    assert row["share_delta_pct"] is None
    assert "no_share_count_on_either_side" in row["quality_flags"]
    assert row["value_delta_usd"] == 1_000


# ---------------------------------------------------------------------------
# Honesty
# ---------------------------------------------------------------------------


#: Verbs that assert a transaction was observed. A 13F records none: it is a
#: quarter-end snapshot, so the only defensible claim is that a position was
#: larger or smaller than it had been three months earlier.
TRADE_VERBS = ("bought", " sold", "purchas", "sell", " buy", "buying", "traded")


def test_the_module_never_describes_a_snapshot_difference_as_an_observed_trade():
    """Guarded in the source, not only in a docstring.

    The vocabulary is the product surface: every comment, flag name and
    classification here is read by whoever builds the page on top of it, and the
    fastest way for "position increased" to become "the fund bought" is for this
    file to have said it first.
    """
    source = Path(deltas.__file__).read_text("utf-8").lower()
    for word in TRADE_VERBS:
        assert word not in source, f"{word!r} claims a transaction 13F does not record"


def test_no_quality_flag_written_to_the_store_claims_a_transaction(con):
    market_with_a_split(con)
    market_with_a_rename(con)
    add_position(con, "C0000", Q1, FLAT, 100, 9_000, leg="PUT")
    add_position(con, "C0000", Q2, FLAT, 400, 9_500, leg="PUT")
    deltas.build(con, period=Q2)

    emitted = con.execute(
        "SELECT DISTINCT unnest(quality_flags) FROM mart.position_delta"
    ).fetchall()
    assert emitted, "the fixture must produce flags for this to prove anything"
    for (flag,) in emitted:
        for word in TRADE_VERBS:
            assert word not in flag.lower(), f"{flag!r} claims a transaction"


# ---------------------------------------------------------------------------
# The §8.6 confidence floor
# ---------------------------------------------------------------------------


def _action(cusip: str, before: date, after: date, num: int, den: int, confidence: float):
    return splits.CorporateAction(
        cusip=cusip,
        period_before=before,
        period_after=after,
        action_type=splits.SPLIT if num > den else splits.REVERSE_SPLIT,
        numerator=num,
        denominator=den,
        confidence=confidence,
        method="fixture",
        evidence=splits.SplitEvidence(
            holders=24,
            priced_holders=24,
            median_share_ratio=num / den,
            supporting_holders=4,
            support_share=0.167,
            unchanged_share=0.0,
            exact_multiple_share=0.1,
            median_price_ratio=den / num,
            adjusted_price_move=1.0,
            price_improvement=0.1,
        ),
    )


def test_a_weakly_supported_split_is_not_applied(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """A verdict the evidence does not more than half support must not rewrite
    a position.

    The real case: FEDERATED HERMES MDT LARGE CAP GROWTH ETF scored 0.394 on a
    9/8 shape with 16.7% support across 24 holders. Applied, it restated CIK
    0001848237's 9,314 shares as 10,478 and called an unchanged position
    TRIMMED — manufacturing a sale out of evidence that was split four ways to
    twenty.
    """
    calendar = splits.SplitCalendar(
        actions=(_action("WEAK00001", Q1, Q2, 9, 8, 0.394),), boundaries=((Q1, Q2),)
    )
    factors, declined = deltas.boundary_split_factors(calendar, Q1, Q2)

    assert factors == {}
    assert declined == ("WEAK00001",)


def test_a_well_supported_split_still_applies(con: duckdb.DuckDBPyConnection) -> None:
    calendar = splits.SplitCalendar(
        actions=(_action("STRONG001", Q1, Q2, 2, 1, 0.9),), boundaries=((Q1, Q2),)
    )
    factors, declined = deltas.boundary_split_factors(calendar, Q1, Q2)

    assert declined == ()
    assert factors["STRONG001"].ratio == 2


def test_a_declined_action_is_named_not_silently_absent(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """ "No action was found" and "an action was found and rejected" are
    different facts, and a caller has to be able to tell them apart."""
    calendar = splits.SplitCalendar(
        actions=(_action("WEAK00001", Q1, Q2, 9, 8, 0.394),), boundaries=((Q1, Q2),)
    )
    _factors, declined = deltas.boundary_split_factors(calendar, Q1, Q2)
    assert "WEAK00001" in declined

    empty = splits.SplitCalendar(actions=(), boundaries=((Q1, Q2),))
    _f2, declined_none = deltas.boundary_split_factors(empty, Q1, Q2)
    assert declined_none == ()


def test_the_floor_is_the_callers_policy(con: duckdb.DuckDBPyConnection) -> None:
    calendar = splits.SplitCalendar(
        actions=(_action("WEAK00001", Q1, Q2, 9, 8, 0.394),), boundaries=((Q1, Q2),)
    )
    factors, declined = deltas.boundary_split_factors(calendar, Q1, Q2, min_confidence=0.0)
    assert declined == ()
    assert "WEAK00001" in factors


# ---------------------------------------------------------------------------
# §8.5 scoping: later edges excluded, earlier edges retained
# ---------------------------------------------------------------------------


def _edge(old: str, new: str, from_period: date, to_period: date):
    return identifiers.CusipSuccession(
        old_cusip=old,
        new_cusip=new,
        from_period=from_period,
        to_period=to_period,
        confidence=0.9,
        evidence=identifiers.SuccessionEvidence(
            holders_before=40,
            holders_after=40,
            switching_managers=40,
            coexisting_holders=0,
            straggler_holders=0,
            precursor_holders=0,
            overlap_old=1.0,
            overlap_new=1.0,
            share_ratio=1.0,
            share_ratio_agreement=1.0,
            value_ratio=1.0,
            price_ratio=1.0,
            name_agreement=1.0,
            name_similarity=1.0,
            cins_prefix_changed=False,
            check_digits_ok=True,
            shares_one_for_one=True,
            conversion_factor=1.0,
            conversion_agreement=1.0,
        ),
    )


def test_a_rename_detected_earlier_still_applies_on_a_later_boundary() -> None:
    """Filers keep reporting a retired identifier for quarters afterwards.

    CIK 0000312069 was still filing Teekay's old CUSIP a year after the change.
    Scoping an edge to only the boundary it was detected on stranded every one
    of those stragglers, because each later boundary lost the match.
    """
    detected_at_q1_q2 = _edge("OLD000001", "NEW000001", Q1, Q2)

    on_its_own = deltas.boundary_successions([detected_at_q1_q2], Q1, Q2)
    assert [s.old_cusip for s in on_its_own] == ["OLD000001"]

    later = deltas.boundary_successions([detected_at_q1_q2], Q2, Q3)
    assert [s.old_cusip for s in later] == ["OLD000001"], (
        "an identifier retired in a past quarter is still retired now"
    )


def test_a_rename_detected_later_never_reaches_an_earlier_boundary() -> None:
    """The half of the scoping that keeps a published answer stable: a rename
    that had not happened yet must not re-express a delta already computed."""
    detected_at_q2_q3 = _edge("OLD000001", "NEW000001", Q2, Q3)

    assert deltas.boundary_successions([detected_at_q2_q3], Q1, Q2) == ()
    assert len(deltas.boundary_successions([detected_at_q2_q3], Q2, Q3)) == 1


def test_the_share_delta_identity_holds_after_rounding() -> None:
    """`share_delta = shares - prev_shares_adjusted`, exactly, as the schema says.

    Both derive from one unrounded number — a 3-for-2 on 73,299 shares gives
    109,948.5 — and rounding each independently leaves them a share apart. 147
    rows on the real 2026Q1 boundary did exactly that. A consumer recomputing
    the difference has to get the same answer the column reports.
    """
    from filingscope.normalize import splits

    verdict = splits.classify_delta(73_299, 341_855, factor=1.5, hold_band_pct=5.0)
    prev_adjusted = round(verdict.shares_before_adjusted)
    assert prev_adjusted == 109_948  # 109,948.5, rounded once

    # Rounding the unrounded delta separately is what produced the mismatch.
    independently_rounded = round(verdict.share_delta)
    derived = 341_855 - prev_adjusted
    assert independently_rounded != derived, "the two roundings really do disagree"
    assert derived == 231_907
