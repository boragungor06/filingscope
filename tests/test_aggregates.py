"""Layer 3 aggregates: per-manager change summaries and per-security crowding.

`mart.position_delta` is filled by a separate module, so every fixture here
inserts delta rows directly against the schema. That is deliberate: these tests
pin what the aggregates do with a given delta table, not how the delta table
came to be.
"""

from __future__ import annotations

from datetime import date

import duckdb
import pytest

from filingscope.derive import aggregates as ag
from filingscope.store.db import connect_memory

PERIOD = date(2026, 3, 31)
PREV = date(2025, 12, 31)


@pytest.fixture
def con() -> duckdb.DuckDBPyConnection:
    connection = connect_memory()
    ag.ensure_tables(connection)
    return connection


def add_manager(
    con: duckdb.DuckDBPyConnection,
    cik: str,
    period: date = PERIOD,
    *,
    name: str | None = None,
    equity_value_usd: int = 1_000,
    covered: bool | None = False,
    staleness: tuple[int, int] | None = (45, 134),
    filed_at: date | None = date(2026, 5, 15),
) -> None:
    con.execute(
        """
        INSERT INTO norm.manager_period
            (cik, period, manager_name, filed_at, equity_value_usd,
             is_covered_by_affiliate, staleness_days_min, staleness_days_max)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            cik,
            period,
            name or f"Manager {cik}",
            filed_at,
            equity_value_usd,
            covered,
            None if staleness is None else staleness[0],
            None if staleness is None else staleness[1],
        ],
    )


def add_position(
    con: duckdb.DuckDBPyConnection,
    cik: str,
    cusip: str,
    weight: float | None,
    *,
    period: date = PERIOD,
    leg: str = "EQUITY",
    value_usd: int = 100,
    shares: int = 10,
) -> None:
    con.execute(
        """
        INSERT INTO norm.position (cik, period, cusip, leg, weight, value_usd, shares)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [cik, period, cusip, leg, weight, value_usd, shares],
    )


def add_delta(
    con: duckdb.DuckDBPyConnection,
    cik: str,
    cusip: str,
    classification: str,
    *,
    leg: str = "EQUITY",
    period: date = PERIOD,
    prev_period: date = PREV,
    value_usd: int | None = 0,
    prev_value_usd: int | None = 0,
    value_delta_usd: int | None = 0,
    share_delta: int | None = 0,
    shares: int | None = 0,
    prev_shares_adjusted: int | None = 0,
    prev_cusip: str | None = None,
    is_identity_change: bool = False,
    is_split_corrupted: bool = False,
    display_name: str | None = None,
    issuer_cusip6: str | None = None,
) -> None:
    con.execute(
        """
        INSERT INTO mart.position_delta
            (cik, period, prev_period, cusip, leg, issuer_cusip6, display_name,
             prev_cusip, is_identity_change, value_usd, prev_value_usd,
             value_delta_usd, share_delta, shares, prev_shares_adjusted,
             classification, is_split_corrupted)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            cik,
            period,
            prev_period,
            cusip,
            leg,
            issuer_cusip6 or cusip[:6],
            display_name or f"ISSUER {cusip}",
            prev_cusip,
            is_identity_change,
            value_usd,
            prev_value_usd,
            value_delta_usd,
            share_delta,
            shares,
            prev_shares_adjusted,
            classification,
            is_split_corrupted,
        ],
    )


def one(con: duckdb.DuckDBPyConnection, cik: str = "A") -> ag.ManagerChangeRow:
    rows = ag.manager_change_rows(con, PERIOD, ciks=[cik])
    assert len(rows) == 1
    return rows[0]


# ---------------------------------------------------------------------------
# mart.manager_change — counts and value change
# ---------------------------------------------------------------------------


def test_each_classification_lands_in_its_own_counter(con: duckdb.DuckDBPyConnection) -> None:
    add_manager(con, "A")
    for i, klass in enumerate(ag.CLASSIFICATIONS):
        add_delta(con, "A", f"C{i:08d}", klass)
    # Two extra ADDED rows so a transposed pair of counters cannot pass.
    add_delta(con, "A", "EXTRA0001", "ADDED")
    add_delta(con, "A", "EXTRA0002", "ADDED")

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert (row.new_count, row.added_count, row.held_count) == (1, 3, 1)
    assert (row.trimmed_count, row.exited_count) == (1, 1)


def test_value_increase_and_decrease_are_separate_non_negative_magnitudes(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """The schema calls these bought/sold; they are sums of signed value change.

    Both are reported as positive magnitudes so a consumer never has to guess a
    sign convention, and neither is netted into the other.
    """
    add_manager(con, "A")
    add_delta(con, "A", "UP000001", "ADDED", value_delta_usd=300)
    add_delta(con, "A", "UP000002", "NEW", value_delta_usd=700)
    add_delta(con, "A", "DN000001", "TRIMMED", value_delta_usd=-250)
    add_delta(con, "A", "DN000002", "EXITED", value_delta_usd=-50)

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.value_increased_usd == 1_000
    assert row.value_decreased_usd == 300


def test_a_new_position_counts_as_an_increase_even_with_no_delta_column(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """The delta build leaves `value_delta_usd` NULL wherever a side is absent.

    A NEW row has no `prev_value_usd` to subtract, so the column is NULL on every
    position entering a book — 383,624 of them on the real 2025Q4->2026Q1
    boundary. Summing the column as filed would report a manager that opened a
    whole portfolio as having changed nothing.
    """
    add_manager(con, "A")
    add_delta(con, "A", "EQ000001", "NEW", value_usd=500, prev_value_usd=None, value_delta_usd=None)

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.value_increased_usd == 500
    assert row.value_decreased_usd == 0
    assert "value_delta_incomplete" not in row.quality_flags


def test_an_exited_position_counts_as_a_decrease_even_with_no_delta_column(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A")
    add_delta(
        con, "A", "EQ000001", "EXITED", value_usd=None, prev_value_usd=800, value_delta_usd=None
    )

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.value_decreased_usd == 800
    assert row.value_increased_usd == 0


def test_a_missing_value_on_a_continuing_position_is_not_imputed_as_zero(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """The zero substitution is definitional only where the position was absent.

    A HELD row with no reported value is a value the *filer* omitted, not a
    position that was not there. Reading it as zero would fabricate a change the
    size of the whole position, so it stays unknown and the row is flagged.
    """
    add_manager(con, "A")
    add_delta(
        con, "A", "EQ000001", "HELD", value_usd=900, prev_value_usd=None, value_delta_usd=None
    )

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.value_increased_usd == 0
    assert row.value_decreased_usd == 0
    assert "value_delta_incomplete" in row.quality_flags


def test_turnover_counts_the_book_that_entered_and_the_book_that_left(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """A manager that replaced its portfolio must not score as static.

    This is the §13.2 signal's failure mode: if entries and exits contribute
    nothing, the most active book in the store reads as the least active.
    """
    add_manager(con, "A", PERIOD, equity_value_usd=1_000)
    add_manager(con, "A", PREV, equity_value_usd=1_000)
    add_delta(
        con, "A", "OUT00001", "EXITED", value_usd=None, prev_value_usd=1_000, value_delta_usd=None
    )
    add_delta(
        con, "A", "IN000001", "NEW", value_usd=1_000, prev_value_usd=None, value_delta_usd=None
    )

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.turnover_proxy == pytest.approx(2.0)


def test_crowding_value_delta_includes_the_holders_that_entered_and_left(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "IN")
    add_manager(con, "OUT")
    add_delta(
        con, "IN", "EQ000001", "NEW", value_usd=300, prev_value_usd=None, value_delta_usd=None
    )
    add_delta(
        con, "OUT", "EQ000001", "EXITED", value_usd=None, prev_value_usd=100, value_delta_usd=None
    )

    ag.build_crowding(con, PERIOD)
    row = ag.most_increased(con, PERIOD)[0]
    assert row.value_delta_usd == 200
    assert row.value_usd == 300


def test_turnover_is_absolute_value_change_over_the_two_period_average(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A", PERIOD, equity_value_usd=1_200)
    add_manager(con, "A", PREV, equity_value_usd=800)
    add_delta(con, "A", "UP000001", "ADDED", value_delta_usd=300)
    add_delta(con, "A", "DN000001", "TRIMMED", value_delta_usd=-100)

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    # 400 of gross change over a mean book of 1,000.
    assert row.turnover_proxy == pytest.approx(0.4)


def test_an_index_like_book_scores_near_zero_turnover(con: duckdb.DuckDBPyConnection) -> None:
    """§13.2 Tier B: the proxy has to separate a static book from an active one."""
    add_manager(con, "INDEX", PERIOD, equity_value_usd=1_000_000)
    add_manager(con, "INDEX", PREV, equity_value_usd=1_000_000)
    add_manager(con, "ACTIVE", PERIOD, equity_value_usd=1_000_000)
    add_manager(con, "ACTIVE", PREV, equity_value_usd=1_000_000)
    for i in range(20):
        add_delta(con, "INDEX", f"IDX{i:06d}", "HELD", value_delta_usd=50)
        add_delta(con, "ACTIVE", f"ACT{i:06d}", "ADDED", value_delta_usd=25_000)

    ag.build_manager_change(con, PERIOD)
    index_row = one(con, "INDEX")
    active_row = one(con, "ACTIVE")
    assert index_row.turnover_proxy == pytest.approx(0.001)
    assert active_row.turnover_proxy == pytest.approx(0.5)


def test_turnover_is_null_when_the_earlier_snapshot_was_never_observed(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """A missing prior quarter must not read as a manager that replaced its book.

    Without this guard every manager whose earlier period is simply not loaded
    scores 2.0 — sum |change| equals the whole book over half of it — and tops
    any turnover ranking.
    """
    add_manager(con, "A", PERIOD, equity_value_usd=1_000)
    add_delta(con, "A", "C0000001", "NEW", value_delta_usd=1_000)

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.turnover_proxy is None
    assert row.value_increased_usd == 1_000


def test_turnover_is_null_when_both_books_are_empty(con: duckdb.DuckDBPyConnection) -> None:
    add_manager(con, "A", PERIOD, equity_value_usd=0)
    add_manager(con, "A", PREV, equity_value_usd=0)
    add_delta(con, "A", "C0000001", "HELD", value_delta_usd=0)

    ag.build_manager_change(con, PERIOD)
    assert one(con).turnover_proxy is None


def test_a_null_value_delta_is_flagged_rather_than_silently_dropped(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A", PERIOD, equity_value_usd=1_000)
    add_manager(con, "A", PREV, equity_value_usd=1_000)
    add_delta(con, "A", "C0000001", "ADDED", value_delta_usd=100)
    add_delta(con, "A", "C0000002", "ADDED", value_delta_usd=None)

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert "value_delta_incomplete" in row.quality_flags
    assert row.turnover_proxy == pytest.approx(0.1)


# ---------------------------------------------------------------------------
# mart.manager_change — concentration
# ---------------------------------------------------------------------------


def test_top10_weight_sums_only_the_ten_largest_positions(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A")
    # Twelve positions: ten at 9% and two at 5%. Top ten is 0.90, not 1.00.
    for i in range(10):
        add_position(con, "A", f"BIG{i:06d}", 0.09)
    for i in range(2):
        add_position(con, "A", f"SML{i:06d}", 0.05)

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.position_count == 12
    assert row.top10_weight == pytest.approx(0.90)


def test_hhi_and_effective_positions_invert_each_other(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A")
    for i in range(4):
        add_position(con, "A", f"EQ{i:07d}", 0.25)

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.hhi == pytest.approx(0.25)
    assert row.effective_positions == pytest.approx(4.0)


def test_a_concentrated_book_and_an_index_book_separate_on_concentration(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "CONC")
    add_manager(con, "INDEX")
    for i in range(8):
        add_position(con, "CONC", f"CN{i:07d}", 0.125)
    for i in range(500):
        add_position(con, "INDEX", f"IX{i:07d}", 1 / 500)

    ag.build_manager_change(con, PERIOD)
    conc = one(con, "CONC")
    index = one(con, "INDEX")
    assert conc.top10_weight == pytest.approx(1.0)
    assert index.top10_weight == pytest.approx(0.02)
    assert conc.effective_positions == pytest.approx(8.0)
    assert index.effective_positions == pytest.approx(500.0)


def test_option_legs_never_enter_the_concentration_metrics(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """§8.4 — an option row's value is premium or notional, inconsistently.

    A weight built from it is not comparable to an equity weight, so option legs
    are excluded even if a weight somehow got written onto one.
    """
    add_manager(con, "A")
    add_position(con, "A", "EQ000001", 0.6)
    add_position(con, "A", "EQ000002", 0.4)
    add_position(con, "A", "EQ000001", 0.95, leg="PUT")
    add_position(con, "A", "EQ000002", None, leg="CALL")

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.position_count == 2
    assert row.top10_weight == pytest.approx(1.0)
    assert row.hhi == pytest.approx(0.52)


def test_a_notice_only_manager_gets_a_row_flagged_as_holding_nothing(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A", equity_value_usd=0)

    assert ag.build_manager_change(con, PERIOD) == 1
    row = one(con)
    assert row.position_count == 0
    assert row.top10_weight is None
    assert row.hhi is None
    assert row.effective_positions is None
    assert "no_equity_positions" in row.quality_flags
    assert "no_prior_period_comparison" in row.quality_flags


# ---------------------------------------------------------------------------
# mart.manager_change — leg selection, corrections, population
# ---------------------------------------------------------------------------


def test_option_delta_legs_are_excluded_by_default_and_the_row_says_so(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A", PERIOD, equity_value_usd=1_000)
    add_manager(con, "A", PREV, equity_value_usd=1_000)
    add_delta(con, "A", "EQ000001", "ADDED", value_delta_usd=100)
    add_delta(con, "A", "EQ000001", "NEW", leg="PUT", value_delta_usd=9_000_000)

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert (row.new_count, row.added_count) == (0, 1)
    assert row.value_increased_usd == 100
    assert "option_legs_excluded" in row.quality_flags


def test_option_delta_legs_are_included_on_explicit_opt_in(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A", PERIOD, equity_value_usd=1_000)
    add_manager(con, "A", PREV, equity_value_usd=1_000)
    add_delta(con, "A", "EQ000001", "ADDED", value_delta_usd=100)
    add_delta(con, "A", "EQ000001", "NEW", leg="PUT", value_delta_usd=900)

    ag.build_manager_change(con, PERIOD, legs=ag.ALL_LEGS)
    row = one(con)
    assert (row.new_count, row.added_count) == (1, 1)
    assert row.value_increased_usd == 1_000
    assert "option_legs_excluded" not in row.quality_flags


def test_split_and_identity_corrections_are_carried_up_from_the_delta_rows(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A")
    add_delta(con, "A", "SPL00001", "HELD", is_split_corrupted=True)
    add_delta(con, "A", "SPL00002", "HELD", is_split_corrupted=True)
    add_delta(con, "A", "G8726X106", "HELD", prev_cusip="Y8565N300", is_identity_change=True)

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert row.split_corrupted_count == 2
    assert row.identity_change_count == 1
    assert "split_corrected_delta" in row.quality_flags
    assert "identity_change_resolved" in row.quality_flags


def test_a_manager_that_stopped_filing_still_gets_a_change_row(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """Only EXITED rows and no current manager-period: a whole book left.

    Dropping it would hide the largest kind of change the table can express.
    """
    add_manager(con, "GONE", PREV, equity_value_usd=5_000)
    add_delta(con, "GONE", "EQ000001", "EXITED", value_delta_usd=-5_000)

    ag.build_manager_change(con, PERIOD)
    row = one(con, "GONE")
    assert row.exited_count == 1
    assert row.value_decreased_usd == 5_000
    assert row.position_count == 0


def test_prev_period_is_recorded_from_the_delta_rows(con: duckdb.DuckDBPyConnection) -> None:
    add_manager(con, "A")
    add_manager(con, "B")
    add_delta(con, "A", "EQ000001", "HELD")

    ag.build_manager_change(con, PERIOD)
    assert one(con, "A").prev_period == PREV
    assert one(con, "B").prev_period is None


def test_rebuilding_a_period_replaces_rather_than_duplicates(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A")
    add_delta(con, "A", "EQ000001", "ADDED", value_delta_usd=100)

    first = ag.build_manager_change(con, PERIOD)
    second = ag.build_manager_change(con, PERIOD)
    assert first == second == 1


def test_an_unbuilt_period_produces_no_rows(con: duckdb.DuckDBPyConnection) -> None:
    add_manager(con, "A")
    assert ag.build_manager_change(con, date(2024, 6, 30)) == 0
    assert ag.build_crowding(con, date(2024, 6, 30)) == 0


# ---------------------------------------------------------------------------
# mart.crowding
# ---------------------------------------------------------------------------


def test_crowding_counts_holders_at_both_ends_of_the_boundary(
    con: duckdb.DuckDBPyConnection,
) -> None:
    for cik in ("A", "B", "C", "D"):
        add_manager(con, cik)
    add_delta(con, "A", "EQ000001", "NEW", value_usd=100, value_delta_usd=100, share_delta=10)
    add_delta(con, "B", "EQ000001", "ADDED", value_usd=200, value_delta_usd=50, share_delta=5)
    add_delta(con, "C", "EQ000001", "TRIMMED", value_usd=50, value_delta_usd=-20, share_delta=-2)
    # D left: whatever sits in its `value_usd` is a stale earlier-quarter figure
    # and must not be added to the period's total.
    add_delta(con, "D", "EQ000001", "EXITED", value_usd=999, value_delta_usd=-80, share_delta=-8)

    ag.build_crowding(con, PERIOD)
    row = ag.most_increased(con, PERIOD)[0]
    assert row.cusip == "EQ000001"
    assert row.holder_count == 3  # A, B, C hold it now
    assert row.prev_holder_count == 3  # B, C, D held it before
    assert row.holder_delta == 0
    assert (row.buyers, row.sellers) == (2, 2)
    assert (row.new_holders, row.exiting_holders) == (1, 1)
    assert row.value_usd == 350
    assert row.value_delta_usd == 50
    assert row.shares_delta == 5


def test_buyers_and_sellers_are_counted_from_different_classifications(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """A security can be crowding in while a minority steps back.

    Buyers are NEW + ADDED and sellers are TRIMMED + EXITED, so the two counts
    have to be able to disagree. Neither word means a trade was observed: they
    are the managers whose reported position was larger, or smaller, than in the
    previous filing.
    """
    for cik in ("A", "B", "C", "D", "E"):
        add_manager(con, cik)
    add_delta(con, "A", "EQ000001", "NEW", value_usd=100, value_delta_usd=100)
    add_delta(con, "B", "EQ000001", "ADDED", value_usd=200, value_delta_usd=50)
    add_delta(con, "C", "EQ000001", "ADDED", value_usd=300, value_delta_usd=60)
    add_delta(con, "D", "EQ000001", "TRIMMED", value_usd=50, value_delta_usd=-20)
    add_delta(con, "E", "EQ000001", "HELD", value_usd=10)

    ag.build_crowding(con, PERIOD)
    row = ag.most_increased(con, PERIOD)[0]
    assert row.buyers == 3
    assert row.sellers == 1
    assert row.holder_count == 5


def test_a_renamed_security_keeps_its_prior_holders_instead_of_churning(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """§8.5 — Teekay Tankers Y8565N300 -> G8726X106 on redomiciliation.

    Read naively this is every holder exiting one CUSIP and a brand-new
    consensus forming in another. The delta rows carry the succession, so the
    crowding row must show a stable holder base under the new identity.
    """
    for cik in ("A", "B", "C"):
        add_manager(con, cik)
        add_delta(
            con,
            cik,
            "G8726X106",
            "HELD",
            prev_cusip="Y8565N300",
            is_identity_change=True,
            value_usd=100,
        )

    ag.build_crowding(con, PERIOD)
    row = ag.most_increased(con, PERIOD)[0]
    assert row.cusip == "G8726X106"
    assert (row.holder_count, row.prev_holder_count, row.holder_delta) == (3, 3, 0)
    assert (row.new_holders, row.exiting_holders) == (0, 0)


def test_affiliate_covered_managers_are_excluded_from_crowding(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """§8.3 — a parent and its sub-advisers report the same shares.

    FMR LLC files alongside eleven sub-adviser notices. Counting each as an
    independent holder is the double-count that inflates every crowding number,
    and it is the failure this exclusion exists to prevent.
    """
    add_manager(con, "PARENT", covered=False)
    add_manager(con, "SUB1", covered=True)
    add_manager(con, "SUB2", covered=True)
    add_manager(con, "PEER", covered=False)
    for cik in ("PARENT", "SUB1", "SUB2", "PEER"):
        add_delta(con, cik, "EQ000001", "HELD", value_usd=1_000, value_delta_usd=10)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=True)
    excluded = ag.most_increased(con, PERIOD)[0]

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    included = ag.most_increased(con, PERIOD)[0]

    assert excluded.holder_count == 2
    assert included.holder_count == 4
    assert excluded.holder_count != included.holder_count
    # The value total moves with it: the sub-advisers' shares are the parent's.
    assert excluded.value_usd == 2_000
    assert included.value_usd == 4_000


def test_coverage_in_the_earlier_period_also_excludes_the_manager(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """Otherwise holder_delta moves when a reporting structure changes.

    A sub-adviser that stopped being covered did not become an independent
    holder of anything; only its filing arrangement changed.
    """
    add_manager(con, "SUB", PREV, covered=True)
    add_manager(con, "SUB", PERIOD, covered=False)
    add_manager(con, "PEER", PREV, covered=False)
    add_manager(con, "PEER", PERIOD, covered=False)
    for cik in ("SUB", "PEER"):
        add_delta(con, cik, "EQ000001", "HELD", value_usd=100)

    ag.build_crowding(con, PERIOD, prev_period=PREV)
    row = ag.most_increased(con, PERIOD)[0]
    assert row.holder_count == 1
    assert row.prev_holder_count == 1
    assert row.holder_delta == 0


def test_a_null_coverage_flag_does_not_exclude_every_manager(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """`cik NOT IN (subquery yielding NULL)` is never true — the §8.3 filter
    would then quietly drop the whole universe and report an empty table as a
    success. The exclusion is written as NOT EXISTS for exactly this reason.
    """
    add_manager(con, "A", covered=None)
    add_manager(con, "B", covered=False)
    add_delta(con, "A", "EQ000001", "HELD", value_usd=100)
    add_delta(con, "B", "EQ000001", "HELD", value_usd=100)

    assert ag.build_crowding(con, PERIOD) == 1
    assert ag.most_increased(con, PERIOD)[0].holder_count == 2


def test_covered_managers_keep_their_own_manager_change_row(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """Per-manager metrics are not a cross-manager aggregate: the covered
    filer's own book is real, it just must not be added to anyone else's."""
    add_manager(con, "SUB", covered=True)
    add_position(con, "SUB", "EQ000001", 1.0)
    add_delta(con, "SUB", "EQ000001", "HELD")

    ag.build_manager_change(con, PERIOD)
    row = one(con, "SUB")
    assert row.is_covered_by_affiliate is True
    assert row.top10_weight == pytest.approx(1.0)
    assert "affiliate_covered" in row.quality_flags


def test_one_manager_holding_two_legs_is_still_one_holder(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """Holder counts are counts of managers, not of rows.

    With options opted in, a manager holding the stock and a call on it has two
    delta rows for the same security; counting rows would report it twice.
    """
    add_manager(con, "A")
    add_manager(con, "B")
    add_delta(con, "A", "EQ000001", "HELD", value_usd=100)
    add_delta(con, "A", "EQ000001", "NEW", leg="CALL", value_usd=10)
    add_delta(con, "B", "EQ000001", "HELD", value_usd=100)

    ag.build_crowding(con, PERIOD, legs=ag.ALL_LEGS)
    row = ag.most_increased(con, PERIOD)[0]
    assert row.holder_count == 2
    assert row.new_holders == 1


def test_option_legs_are_excluded_from_crowding_by_default(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A")
    add_manager(con, "B")
    add_delta(con, "A", "EQ000001", "HELD", value_usd=100)
    add_delta(con, "B", "EQ000001", "NEW", leg="PUT", value_usd=1_000_000)

    ag.build_crowding(con, PERIOD)
    equity_only = ag.most_increased(con, PERIOD)[0]
    ag.build_crowding(con, PERIOD, legs=ag.ALL_LEGS)
    with_options = ag.most_increased(con, PERIOD)[0]

    assert equity_only.holder_count == 1
    assert with_options.holder_count == 2


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------


def _crowd(con: duckdb.DuckDBPyConnection, cusip: str, *, now: int, before: int) -> None:
    """Give `cusip` `before` holders in the earlier snapshot and `now` today."""
    kept = min(now, before)
    for i in range(kept):
        add_delta(con, f"K{cusip}{i}", cusip, "HELD", value_usd=100)
    for i in range(now - kept):
        add_delta(con, f"N{cusip}{i}", cusip, "NEW", value_usd=100, value_delta_usd=100)
    for i in range(before - kept):
        add_delta(con, f"X{cusip}{i}", cusip, "EXITED", value_delta_usd=-100)


def test_most_increased_ranks_by_rise_in_holder_count(con: duckdb.DuckDBPyConnection) -> None:
    _crowd(con, "AAA00001", now=30, before=10)
    _crowd(con, "BBB00001", now=25, before=20)
    _crowd(con, "CCC00001", now=5, before=25)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    ranked = ag.most_increased(con, PERIOD, limit=3, min_holders=1)
    assert [r.cusip for r in ranked] == ["AAA00001", "BBB00001", "CCC00001"]
    assert [r.holder_delta for r in ranked] == [20, 5, -20]


def test_most_decreased_ranks_by_fall_in_holder_count(con: duckdb.DuckDBPyConnection) -> None:
    _crowd(con, "AAA00001", now=30, before=10)
    _crowd(con, "CCC00001", now=5, before=25)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    ranked = ag.most_decreased(con, PERIOD, limit=2, min_holders=1)
    assert [r.cusip for r in ranked] == ["CCC00001", "AAA00001"]


def test_min_holders_drops_names_too_small_to_mean_anything(
    con: duckdb.DuckDBPyConnection,
) -> None:
    _crowd(con, "BIG00001", now=30, before=10)
    _crowd(con, "TINY0001", now=3, before=1)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    assert {r.cusip for r in ag.most_increased(con, PERIOD, min_holders=1)} == {
        "BIG00001",
        "TINY0001",
    }
    assert {r.cusip for r in ag.most_increased(con, PERIOD, min_holders=10)} == {"BIG00001"}


def test_min_holders_keeps_a_name_that_was_big_in_the_earlier_snapshot(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """The threshold reads the larger of the two snapshots, not just the later one.

    A name 40 managers reported and 2 still report is the most interesting row
    `most_decreased` can return. Testing only the later count would hide exactly
    the abandonments the screen exists to surface.
    """
    _crowd(con, "GONE0001", now=2, before=40)
    _crowd(con, "NOISE001", now=2, before=3)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    ranked = ag.most_decreased(con, PERIOD, min_holders=10)
    assert [r.cusip for r in ranked] == ["GONE0001"]
    assert (ranked[0].holder_count, ranked[0].prev_holder_count) == (2, 40)


def test_limit_bounds_the_result_set(con: duckdb.DuckDBPyConnection) -> None:
    for i in range(5):
        _crowd(con, f"CU{i:06d}", now=10 + i, before=1)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    assert len(ag.most_increased(con, PERIOD, limit=2, min_holders=1)) == 2


def test_new_consensus_wants_many_holders_now_and_few_before(
    con: duckdb.DuckDBPyConnection,
) -> None:
    _crowd(con, "FRESH001", now=40, before=2)  # qualifies
    _crowd(con, "OLD00001", now=45, before=40)  # crowded, but not new
    _crowd(con, "SMALL001", now=6, before=1)  # new, but not consensus

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    found = ag.new_consensus(con, PERIOD, limit=10, min_holders=20, max_prev_holders=5)
    assert [r.cusip for r in found] == ["FRESH001"]


def test_new_consensus_thresholds_are_the_callers_policy(
    con: duckdb.DuckDBPyConnection,
) -> None:
    _crowd(con, "SMALL001", now=6, before=1)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    assert ag.new_consensus(con, PERIOD, min_holders=20, max_prev_holders=5) == []
    loosened = ag.new_consensus(con, PERIOD, min_holders=5, max_prev_holders=1)
    assert [r.cusip for r in loosened] == ["SMALL001"]


def _book(
    con: duckdb.DuckDBPyConnection,
    cik: str,
    *,
    positions: int,
    covered: bool = False,
    equity_value_usd: int = 1_000_000_000,
    gross_change: int = 0,
) -> None:
    add_manager(con, cik, PERIOD, covered=covered, equity_value_usd=equity_value_usd)
    add_manager(con, cik, PREV, covered=covered, equity_value_usd=equity_value_usd)
    for i in range(positions):
        add_position(con, cik, f"{cik[:2]}{i:06d}"[:9], 1 / positions)
    if gross_change:
        # §13.2 turnover reads share counts, not value, so the fixture has to
        # carry them: a book of 1,000,000 shares whose count moves by
        # gross_change/1000 gives turnover_shares == gross_change / 1e9, mirroring
        # the value-based ratio these tests were originally written against.
        add_delta(
            con,
            cik,
            f"{cik[:2]}000000"[:9],
            "ADDED",
            value_delta_usd=gross_change,
            share_delta=gross_change // 1000,
            prev_shares_adjusted=1_000_000,
            shares=1_000_000 + gross_change // 1000,
        )


def test_highest_conviction_ranks_concentration_and_takes_filters_as_parameters(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """The §14.1 failure is a ranking dominated by index complexes.

    A 3,000-name book has a top-10 weight of a fraction of a percent; a
    concentrated fund's is most of its portfolio. With no filters the caller
    gets everything, ordered; with the thresholds set the index book is gone.
    """
    _book(con, "CONCENTRATED", positions=8, gross_change=200_000_000)
    _book(con, "INDEXCOMPLEX", positions=3_000, gross_change=1_000_000)

    ag.build_manager_change(con, PERIOD)
    unfiltered = ag.highest_conviction(con, PERIOD)
    assert [r.cik for r in unfiltered] == ["CONCENTRATED", "INDEXCOMPLEX"]

    screened = ag.highest_conviction(
        con, PERIOD, min_top10_weight=0.5, max_positions=100, min_turnover=0.05
    )
    assert [r.cik for r in screened] == ["CONCENTRATED"]
    assert screened[0].top10_weight == pytest.approx(1.0)
    assert screened[0].turnover_proxy == pytest.approx(0.2)


def test_min_top10_weight_alone_removes_the_diffuse_book(
    con: duckdb.DuckDBPyConnection,
) -> None:
    _book(con, "CONCENTRATED", positions=8)
    _book(con, "DIFFUSE", positions=200)

    ag.build_manager_change(con, PERIOD)
    assert {r.cik for r in ag.highest_conviction(con, PERIOD)} == {"CONCENTRATED", "DIFFUSE"}
    kept = ag.highest_conviction(con, PERIOD, min_top10_weight=0.5)
    assert [r.cik for r in kept] == ["CONCENTRATED"]


def test_max_positions_alone_removes_the_thousand_name_book(
    con: duckdb.DuckDBPyConnection,
) -> None:
    _book(con, "FEWNAMES", positions=5)
    _book(con, "MANYNAMES", positions=200)

    ag.build_manager_change(con, PERIOD)
    assert {r.cik for r in ag.highest_conviction(con, PERIOD)} == {"FEWNAMES", "MANYNAMES"}
    kept = ag.highest_conviction(con, PERIOD, max_positions=50)
    assert [r.cik for r in kept] == ["FEWNAMES"]


def test_min_turnover_alone_removes_the_static_book(con: duckdb.DuckDBPyConnection) -> None:
    """A book that barely moves between two snapshots is the index tell (§13.2)."""
    _book(con, "STATICBOOK", positions=5, gross_change=1_000_000)
    _book(con, "ACTIVEBOOK", positions=5, gross_change=300_000_000)

    ag.build_manager_change(con, PERIOD)
    assert {r.cik for r in ag.highest_conviction(con, PERIOD)} == {
        "STATICBOOK",
        "ACTIVEBOOK",
    }
    kept = ag.highest_conviction(con, PERIOD, min_turnover=0.05)
    assert [r.cik for r in kept] == ["ACTIVEBOOK"]


def test_highest_conviction_excludes_affiliate_covered_filers_by_default(
    con: duckdb.DuckDBPyConnection,
) -> None:
    _book(con, "SUBADVISER", positions=5, covered=True)
    _book(con, "INDEPENDENT", positions=5, covered=False)

    ag.build_manager_change(con, PERIOD)
    assert [r.cik for r in ag.highest_conviction(con, PERIOD)] == ["INDEPENDENT"]
    both = ag.highest_conviction(con, PERIOD, exclude_affiliate_covered=False)
    assert {r.cik for r in both} == {"SUBADVISER", "INDEPENDENT"}


def test_highest_conviction_can_screen_out_the_smallest_books(
    con: duckdb.DuckDBPyConnection,
) -> None:
    _book(con, "TINY", positions=2, equity_value_usd=1_000)
    _book(con, "REAL", positions=6, equity_value_usd=5_000_000_000)

    ag.build_manager_change(con, PERIOD)
    assert {r.cik for r in ag.highest_conviction(con, PERIOD)} == {"TINY", "REAL"}
    filtered = ag.highest_conviction(con, PERIOD, min_equity_value_usd=100_000_000)
    assert [r.cik for r in filtered] == ["REAL"]


def test_max_turnover_screens_out_the_hyperactive(con: duckdb.DuckDBPyConnection) -> None:
    _book(con, "STEADY", positions=5, gross_change=1_000_000)
    _book(con, "FRANTIC", positions=5, gross_change=900_000_000)

    ag.build_manager_change(con, PERIOD)
    kept = ag.highest_conviction(con, PERIOD, max_turnover=0.1)
    assert [r.cik for r in kept] == ["STEADY"]


# ---------------------------------------------------------------------------
# Honesty: staleness survives the aggregate, and no text asserts a trade
# ---------------------------------------------------------------------------


def test_staleness_survives_the_aggregate(con: duckdb.DuckDBPyConnection) -> None:
    """§16 — disclosure lag is a first-class field and an aggregate must not
    eat it. `mart.manager_change` has no staleness columns, so the readers
    re-join `norm.manager_period` to carry them through."""
    add_manager(con, "A", staleness=(45, 134), filed_at=date(2026, 5, 15))
    add_delta(con, "A", "EQ000001", "HELD")

    ag.build_manager_change(con, PERIOD)
    row = one(con)
    assert (row.staleness_days_min, row.staleness_days_max) == (45, 134)
    assert row.filed_at == date(2026, 5, 15)
    assert row.disclosure_lag == ("disclosed 45-134 days after the position could have existed")


def test_unknown_staleness_says_so_rather_than_inventing_a_number(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A", staleness=None, filed_at=None)
    add_delta(con, "A", "EQ000001", "HELD")

    ag.build_manager_change(con, PERIOD)
    assert one(con).disclosure_lag == "disclosure lag unknown"


def test_generated_text_never_claims_an_observed_trade(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """A 13F has no trade dates. "Bought" and "sold" assert something the data
    cannot support, whatever the schema's inherited column names say."""
    add_manager(con, "A", PERIOD, name="Alpha Capital", equity_value_usd=1_000)
    add_manager(con, "A", PREV, name="Alpha Capital", equity_value_usd=1_000)
    add_delta(con, "A", "EQ000001", "ADDED", value_delta_usd=400, is_split_corrupted=True)
    add_delta(con, "A", "EQ000002", "EXITED", value_delta_usd=-100, is_identity_change=True)

    ag.build_manager_change(con, PERIOD)
    text = ag.describe_change(one(con)).lower()

    for word in ag.FORBIDDEN_TRADE_WORDS:
        assert word not in text, f"{word!r} asserts a transaction 13F never observes"
    assert "increased by $400" in text
    assert "decreased by $100" in text
    assert "not observed transactions" in text
    assert "45-134 days" in text


def test_text_for_a_manager_with_no_earlier_snapshot_states_no_change(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A", name="Alpha Capital")
    add_position(con, "A", "EQ000001", 1.0)

    ag.build_manager_change(con, PERIOD)
    text = ag.describe_change(one(con))
    assert "no earlier snapshot is loaded, so no change can be stated." in text.lower()
    for word in ag.FORBIDDEN_TRADE_WORDS:
        assert word not in text.lower()


# ---------------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------------


def test_previous_period_prefers_the_boundary_the_deltas_were_built_across(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "A")
    add_delta(con, "A", "EQ000001", "HELD", prev_period=date(2025, 9, 30))
    add_position(con, "A", "EQ000001", 1.0, period=PREV)

    assert ag.previous_period(con, PERIOD) == date(2025, 9, 30)
    assert ag.previous_period(con, PERIOD, date(2024, 3, 31)) == date(2024, 3, 31)


def test_previous_period_falls_back_to_the_last_built_snapshot(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_position(con, "A", "EQ000001", 1.0, period=PREV)
    assert ag.previous_period(con, PERIOD) == PREV
    assert ag.previous_period(con, PREV) is None


def test_no_legs_is_rejected_rather_than_silently_aggregating_nothing(
    con: duckdb.DuckDBPyConnection,
) -> None:
    with pytest.raises(ValueError, match="at least one leg"):
        ag.build_manager_change(con, PERIOD, legs=())
    with pytest.raises(ValueError, match="at least one leg"):
        ag.build_crowding(con, PERIOD, legs=())


def test_build_fills_both_tables(con: duckdb.DuckDBPyConnection) -> None:
    add_manager(con, "A")
    add_position(con, "A", "EQ000001", 1.0)
    add_delta(con, "A", "EQ000001", "ADDED", value_usd=100, value_delta_usd=10)

    managers, securities = ag.build(con, PERIOD)
    assert (managers, securities) == (1, 1)


# ---------------------------------------------------------------------------
# Corporate actions are not changes of conviction (§8.5 + delistings)
# ---------------------------------------------------------------------------


def test_a_retired_identifier_is_flagged_and_kept_out_of_the_screens(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """A rename puts the same event on both screens in opposite directions.

    On the real 2026Q1 boundary AstraZeneca was -281 holders under the retired
    046353108 and +221 under its successor G0593M107, simultaneously, from one
    corporate action. Neither side is anybody changing their mind.
    """
    con.execute(
        "INSERT INTO ref.cusip_succession (old_cusip, new_cusip, from_period, to_period, "
        "confidence) VALUES ('OLD000001', 'NEW000001', ?, ?, 0.79)",
        [PREV, PERIOD],
    )
    _crowd(con, "OLD000001", now=0, before=60)
    _crowd(con, "NEW000001", now=90, before=30)
    _crowd(con, "REALMOVE1", now=40, before=70)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)

    flags = dict(
        con.execute(
            "SELECT cusip, corporate_action_suspected FROM mart.crowding WHERE period = ?",
            [PERIOD],
        ).fetchall()
    )
    assert flags["OLD000001"] is True
    assert flags["NEW000001"] is True
    assert flags["REALMOVE1"] is False

    assert [r.cusip for r in ag.most_decreased(con, PERIOD)] == ["REALMOVE1"]
    assert [r.cusip for r in ag.most_increased(con, PERIOD)] == ["REALMOVE1"]


def test_the_retirement_records_which_identifier_it_became(
    con: duckdb.DuckDBPyConnection,
) -> None:
    con.execute(
        "INSERT INTO ref.cusip_succession (old_cusip, new_cusip, from_period, to_period, "
        "confidence) VALUES ('OLD000001', 'NEW000001', ?, ?, 0.79)",
        [PREV, PERIOD],
    )
    _crowd(con, "OLD000001", now=0, before=60)
    _crowd(con, "NEW000001", now=90, before=30)
    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)

    rows = dict(
        con.execute(
            "SELECT cusip, retired_into FROM mart.crowding WHERE period = ?", [PERIOD]
        ).fetchall()
    )
    assert rows["OLD000001"] == "NEW000001"
    assert rows["NEW000001"] is None


def test_a_security_that_left_the_universe_is_flagged_but_abandonment_is_not() -> None:
    """The tell is that no value remains, not that the ratio is extreme.

    On 2026Q1 every mass exit — EXACT SCIENCES 509 -> 4, CYBERARK 482 -> 3,
    COMERICA 394 -> 4 — was worth billions the quarter before and exactly $0
    after: the security was acquired or taken private. A book that 40 managers
    reported and 2 still report, with real value behind those 2, is genuine
    abandonment and must survive the filter.
    """
    from filingscope.store.db import connect_memory

    con = connect_memory()
    ag.ensure_tables(con)
    for i in range(40):
        add_delta(con, f"G{i}", "GONE00001", "EXITED", prev_value_usd=1_000_000)
    for i in range(30):
        add_delta(con, f"A{i}", "ABANDON01", "EXITED", prev_value_usd=1_000_000)
    for i in range(2):
        add_delta(con, f"K{i}", "ABANDON01", "HELD", value_usd=1_000_000)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    flags = dict(
        con.execute(
            "SELECT cusip, corporate_action_suspected FROM mart.crowding WHERE period = ?",
            [PERIOD],
        ).fetchall()
    )
    assert flags["GONE00001"] is True, "no value remains: the security is gone"
    assert flags["ABANDON01"] is False, "value remains: managers left, the security did not"
    con.close()


def test_a_negligible_residue_still_counts_as_gone() -> None:
    """The residue after an acquisition is never exactly zero.

    A handful of stale or late filings linger, so an equality test misses every
    real case: on 2026Q1 SYNOVUS went from $5.85bn to $4,020, CYBERARK from
    $21.3bn to $376k, EXACT SCIENCES from $17.9bn to $4.7m. What marks them is
    that under 1% of the value remains, not that none does.
    """
    from filingscope.store.db import connect_memory

    con = connect_memory()
    ag.ensure_tables(con)
    for i in range(40):
        add_delta(con, f"E{i}", "RESIDUE01", "EXITED", prev_value_usd=1_000_000)
    # Two stragglers still reporting a rounding error of the old book.
    add_delta(con, "S1", "RESIDUE01", "HELD", value_usd=2_000, prev_value_usd=2_000)

    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)
    flagged, reason = con.execute(
        "SELECT corporate_action_suspected, corporate_action_reason "
        "FROM mart.crowding WHERE cusip = ?",
        ["RESIDUE01"],
    ).fetchone()
    assert flagged is True
    assert "1%" in reason
    con.close()


def test_including_corporate_actions_is_available_for_audit(
    con: duckdb.DuckDBPyConnection,
) -> None:
    con.execute(
        "INSERT INTO ref.cusip_succession (old_cusip, new_cusip, from_period, to_period, "
        "confidence) VALUES ('OLD000001', 'NEW000001', ?, ?, 0.79)",
        [PREV, PERIOD],
    )
    _crowd(con, "OLD000001", now=0, before=60)
    _crowd(con, "REALMOVE1", now=40, before=70)
    ag.build_crowding(con, PERIOD, exclude_affiliate_covered=False)

    assert len(ag.most_decreased(con, PERIOD)) == 1
    assert len(ag.most_decreased(con, PERIOD, include_corporate_actions=True)) == 2


def test_the_affiliate_exclusion_reports_how_much_it_removed(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """§8.3 removes 26.6% of holder relationships on the real boundary. A
    correction that large must be visible, not inferred."""
    add_manager(con, "PARENT001", PERIOD, covered=True)
    add_manager(con, "PARENT001", PREV, covered=True)
    add_manager(con, "INDEP0001", PERIOD, covered=False)
    add_manager(con, "INDEP0001", PREV, covered=False)
    add_delta(con, "PARENT001", "SHARED001", "HELD", value_usd=100)
    add_delta(con, "INDEP0001", "SHARED001", "HELD", value_usd=100)

    ag.build_crowding(con, PERIOD)
    row = con.execute(
        "SELECT holder_count, excluded_holder_count FROM mart.crowding WHERE cusip = ?",
        ["SHARED001"],
    ).fetchone()
    assert row == (1, 1)


# ---------------------------------------------------------------------------
# Turnover: §13.2 counts shares, §11 counts value
# ---------------------------------------------------------------------------


def test_share_turnover_ignores_a_pure_price_move(con: duckdb.DuckDBPyConnection) -> None:
    """The distinction the whole metric exists for.

    A manager whose share count did not move has done nothing, however far the
    market re-marked the book. The §11 value measure scores that as activity;
    §13.2's share measure is the one an index-fund filter can actually use.
    """
    add_manager(con, "PRICEONLY", PERIOD, equity_value_usd=1_500_000_000)
    add_manager(con, "PRICEONLY", PREV, equity_value_usd=1_000_000_000)
    add_position(con, "PRICEONLY", "AAA000001", 1.0)
    add_delta(
        con,
        "PRICEONLY",
        "AAA000001",
        "HELD",
        value_usd=1_500_000_000,
        prev_value_usd=1_000_000_000,
        value_delta_usd=500_000_000,
        share_delta=0,
        shares=1_000_000,
        prev_shares_adjusted=1_000_000,
    )
    ag.build_manager_change(con, PERIOD)

    row = con.execute(
        "SELECT turnover_proxy, turnover_shares FROM mart.manager_change WHERE cik = ?",
        ["PRICEONLY"],
    ).fetchone()
    assert row[0] > 0.3, "the value measure calls a pure re-mark 'turnover'"
    assert row[1] == pytest.approx(0.0), "the share measure correctly reports no activity"


def test_the_anti_index_filter_reads_share_turnover(con: duckdb.DuckDBPyConnection) -> None:
    """The two measures are constructed here to disagree completely.

    PRICEMOVER did not change a single share count; the market re-marked its
    book upward. ACTIVETRADER changed a fifth of its share count into a flat
    price. On the value measure (§11) the first looks like the active one and
    the second looks inert — exactly backwards. Filtering on §13.2's share
    measure returns ACTIVETRADER; filtering on the value measure would return
    PRICEMOVER instead, so this test fails if the filter is repointed.
    """
    add_manager(con, "PRICEMOVER", PERIOD, equity_value_usd=1_500_000_000)
    add_manager(con, "PRICEMOVER", PREV, equity_value_usd=1_000_000_000)
    add_position(con, "PRICEMOVER", "AAA000001", 1.0)
    add_delta(
        con,
        "PRICEMOVER",
        "AAA000001",
        "HELD",
        value_usd=1_500_000_000,
        prev_value_usd=1_000_000_000,
        value_delta_usd=500_000_000,
        share_delta=0,
        shares=1_000_000,
        prev_shares_adjusted=1_000_000,
    )

    add_manager(con, "ACTIVETRADR", PERIOD, equity_value_usd=1_000_000_000)
    add_manager(con, "ACTIVETRADR", PREV, equity_value_usd=1_000_000_000)
    add_position(con, "ACTIVETRADR", "BBB000001", 1.0)
    add_delta(
        con,
        "ACTIVETRADR",
        "BBB000001",
        "ADDED",
        value_usd=1_000_000_000,
        prev_value_usd=1_000_000_000,
        value_delta_usd=0,
        share_delta=200_000,
        shares=1_200_000,
        prev_shares_adjusted=1_000_000,
    )
    ag.build_manager_change(con, PERIOD)

    measures = dict(
        con.execute(
            "SELECT cik, turnover_proxy FROM mart.manager_change WHERE period = ?", [PERIOD]
        ).fetchall()
    )
    assert measures["PRICEMOVER"] > 0.05, "the value measure would keep the static book"
    assert measures["ACTIVETRADR"] < 0.05, "and would drop the active one"

    kept = ag.highest_conviction(con, PERIOD, min_turnover=0.05, min_top10_weight=0.5)
    assert [r.cik for r in kept] == ["ACTIVETRADR"]

    # The ceiling has to read the same column, and inverts on the same fixture:
    # on shares it keeps the static book, on value it would keep the active one.
    quiet = ag.highest_conviction(con, PERIOD, max_turnover=0.05, min_top10_weight=0.5)
    assert [r.cik for r in quiet] == ["PRICEMOVER"]


# ---------------------------------------------------------------------------
# A book can leave for reporting reasons rather than market ones
# ---------------------------------------------------------------------------


def test_a_notice_filing_explains_a_whole_book_disappearing(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """VANGUARD GROUP INC shows a $6.9tn decrease on the real boundary because it
    filed a 13F-NT, not because it sold anything."""
    add_manager(con, "STOPPED01", PREV, equity_value_usd=1_000_000_000)
    con.execute(
        "INSERT INTO norm.manager_period (cik, period, is_notice_only, equity_value_usd) "
        "VALUES (?, ?, TRUE, 0)",
        ["STOPPED01", PERIOD],
    )
    add_delta(con, "STOPPED01", "AAA000001", "EXITED", prev_value_usd=1_000_000_000)
    ag.build_manager_change(con, PERIOD)

    reason = con.execute(
        "SELECT book_disappeared_reason FROM mart.manager_change WHERE cik = ?",
        ["STOPPED01"],
    ).fetchone()[0]
    assert reason is not None
    assert "13F-NT" in reason


def test_a_genuine_decrease_carries_no_disappearance_reason(
    con: duckdb.DuckDBPyConnection,
) -> None:
    add_manager(con, "REALSELL1", PERIOD, equity_value_usd=500_000_000)
    add_manager(con, "REALSELL1", PREV, equity_value_usd=1_000_000_000)
    add_delta(con, "REALSELL1", "AAA000001", "EXITED", prev_value_usd=500_000_000)
    ag.build_manager_change(con, PERIOD)

    reason = con.execute(
        "SELECT book_disappeared_reason FROM mart.manager_change WHERE cik = ?",
        ["REALSELL1"],
    ).fetchone()[0]
    assert reason is None
