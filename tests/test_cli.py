"""The Layer 3 CLI surface.

Two things are pinned here, and the second is not decoration.

**The wiring.** `deltas` builds a boundary, `changes` reads one manager's
quarter-over-quarter difference back, `screen` runs an aggregate, and `status`
and `manager` say whether Layer 3 exists for a quarter at all. Every test drives
the real modules against a real DuckDB file built in `tmp_path`. Nothing here
touches `data/filingscope.duckdb` — another process holds its write lock — and
nothing here touches the network.

**The disclosure.** A 13F is a quarter-end snapshot with no trade dates, so every
number these views print is a difference between two filings rather than an
observed trade, and it was disclosed 45-134 days after the fact. Saying so is a
correctness feature: a view that drops it asserts an immediacy and a certainty
the data does not support. So the text is asserted on every view, and
`test_no_view_claims_a_trade_was_observed` runs the aggregates module's own
`FORBIDDEN_TRADE_WORDS` over the output of all of them.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from filingscope.cli import app
from filingscope.derive import aggregates, deltas
from filingscope.derive.deltas import FIRST_FILING_FLAG
from filingscope.normalize import identifiers, splits
from filingscope.normalize.tickers import create_identifier_table
from filingscope.store.db import connect

runner = CliRunner()

EARLIEST = date(2025, 9, 30)
PREV = date(2025, 12, 31)
PERIOD = date(2026, 3, 31)

ALPHA = "0000000001"
BETA = "0000000002"
GAMMA = "0000000003"

MEGACHIP = "AAA111105"  # 10-for-1 split across the boundary
NEWCO = "BBB222206"  # NEW for alpha
OLDCO = "CCC333307"  # EXITED by alpha
STEADY = "DDD444408"  # HELD by alpha, ADDED by beta
TEEKAY_OLD = "Y8565N300"  # §8.5 succession, one-for-one
TEEKAY_NEW = "G8726X106"


# ---------------------------------------------------------------------------
# Fixture store
# ---------------------------------------------------------------------------


def _manager(
    con: duckdb.DuckDBPyConnection,
    cik: str,
    period: date,
    name: str,
    *,
    equity_value_usd: int,
    positions: int,
    covered: bool = False,
    staleness: tuple[int, int] = (45, 134),
    filed_at: date = date(2026, 5, 15),
) -> None:
    # `status` counts Layer 1, so a manager-quarter needs the filing it came
    # from to appear in that table at all.
    con.execute(
        """
        INSERT INTO staging.filing
            (accession, cik, submission_type, period_of_report, filed_at,
             filing_manager_name, is_amendment, parse_version)
        VALUES (?, ?, '13F-HR', ?, ?, ?, FALSE, 1)
        """,
        [f"{cik}-{period}", cik, period, filed_at, name],
    )
    con.execute(
        """
        INSERT INTO norm.manager_period
            (cik, period, manager_name, filed_at, equity_value_usd, option_value_usd,
             equity_position_count, option_position_count, value_scale,
             is_covered_by_affiliate, is_confidential_omitted, is_notice_only,
             staleness_days_min, staleness_days_max, quality_flags)
        VALUES (?, ?, ?, ?, ?, 0, ?, 0, 1, ?, FALSE, FALSE, ?, ?, [])
        """,
        [
            cik,
            period,
            name,
            filed_at,
            equity_value_usd,
            positions,
            covered,
            staleness[0],
            staleness[1],
        ],
    )


def _position(
    con: duckdb.DuckDBPyConnection,
    cik: str,
    period: date,
    cusip: str,
    name: str,
    shares: int,
    value_usd: int,
    weight: float | None,
    *,
    leg: str = "EQUITY",
    option_value_basis: str | None = None,
) -> None:
    con.execute(
        """
        INSERT INTO norm.position
            (cik, period, cusip, leg, issuer_cusip6, display_name, shares, value_usd,
             weight, option_value_basis, quality_flags)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, [])
        """,
        [cik, period, cusip, leg, cusip[:6], name, shares, value_usd, weight, option_value_basis],
    )


def _record_split(con: duckdb.DuckDBPyConnection) -> None:
    """A believed 10-for-1 on MEGACHIP, recorded as §8.6 evidence.

    Hand-built rather than detected: one holder cannot clear the consensus gates,
    and what is under test here is that the CLI *surfaces* a correction, not that
    the detector finds one — `tests/test_splits.py` owns that.
    """
    splits.record_actions(
        con,
        [
            splits.CorporateAction(
                cusip=MEGACHIP,
                period_before=PREV,
                period_after=PERIOD,
                action_type=splits.SPLIT,
                numerator=10,
                denominator=1,
                confidence=0.95,
                method="test-fixture",
                evidence=splits.SplitEvidence(
                    holders=100,
                    priced_holders=90,
                    median_share_ratio=10.0,
                    supporting_holders=95,
                    support_share=0.95,
                    unchanged_share=0.01,
                    exact_multiple_share=0.95,
                    median_price_ratio=0.1,
                    adjusted_price_move=0.0,
                    price_improvement=0.9,
                ),
            )
        ],
    )


def _record_succession(con: duckdb.DuckDBPyConnection) -> None:
    """TEEKAY TANKERS' redomiciliation, one-for-one, recorded as §8.5 evidence."""
    identifiers.store_successions(
        con,
        [
            identifiers.CusipSuccession(
                old_cusip=TEEKAY_OLD,
                new_cusip=TEEKAY_NEW,
                from_period=PREV,
                to_period=PERIOD,
                confidence=0.87,
                old_name="TEEKAY TANKERS LTD",
                new_name="TEEKAY TANKERS LTD",
                evidence=identifiers.SuccessionEvidence(
                    holders_before=157,
                    holders_after=195,
                    switching_managers=114,
                    coexisting_holders=3,
                    straggler_holders=0,
                    precursor_holders=0,
                    overlap_old=0.73,
                    overlap_new=0.58,
                    share_ratio=1.0,
                    share_ratio_agreement=0.98,
                    value_ratio=1.0,
                    price_ratio=1.0,
                    name_agreement=1.0,
                    name_similarity=1.0,
                    cins_prefix_changed=True,
                    check_digits_ok=True,
                    shares_one_for_one=True,
                    conversion_factor=1.0,
                    conversion_agreement=0.98,
                ),
            )
        ],
    )


@pytest.fixture
def store(tmp_path: Path) -> Path:
    """A two-period store holding every case the Layer 3 views have to render."""
    path = tmp_path / "store.duckdb"
    con = connect(path)
    deltas.ensure_schema(con)

    _manager(con, ALPHA, PREV, "ALPHA CAPITAL LLC", equity_value_usd=20_000_000, positions=4)
    _manager(con, ALPHA, PERIOD, "ALPHA CAPITAL LLC", equity_value_usd=26_000_000, positions=4)
    _manager(con, BETA, PREV, "BETA PARTNERS LP", equity_value_usd=1_000_000, positions=1)
    _manager(
        con,
        BETA,
        PERIOD,
        "BETA PARTNERS LP",
        equity_value_usd=2_000_000,
        positions=1,
        staleness=(52, 141),
    )
    _manager(
        con,
        GAMMA,
        PREV,
        "GAMMA SUB-ADVISER INC",
        equity_value_usd=9_000_000,
        positions=1,
        covered=True,
    )
    _manager(
        con,
        GAMMA,
        PERIOD,
        "GAMMA SUB-ADVISER INC",
        equity_value_usd=9_000_000,
        positions=1,
        covered=True,
    )

    # Alpha, earlier snapshot.
    _position(con, ALPHA, PREV, MEGACHIP, "MEGACHIP CORP", 100_000, 10_000_000, 0.50)
    _position(con, ALPHA, PREV, OLDCO, "OLDCO INDUSTRIES", 50_000, 5_000_000, 0.25)
    _position(con, ALPHA, PREV, STEADY, "STEADY UTILITIES", 20_000, 4_000_000, 0.20)
    _position(con, ALPHA, PREV, TEEKAY_OLD, "TEEKAY TANKERS LTD", 10_000, 1_000_000, 0.05)

    # Alpha, later snapshot. MEGACHIP's share count is x10 with no economic
    # change; OLDCO is gone; NEWCO is new and is the largest value move.
    _position(con, ALPHA, PERIOD, MEGACHIP, "MEGACHIP CORP", 1_000_000, 12_000_000, 0.4615)
    _position(con, ALPHA, PERIOD, STEADY, "STEADY UTILITIES", 20_000, 4_000_000, 0.1538)
    _position(con, ALPHA, PERIOD, TEEKAY_NEW, "TEEKAY TANKERS LTD", 10_000, 1_000_000, 0.0385)
    _position(con, ALPHA, PERIOD, NEWCO, "NEWCO HOLDINGS", 200_000, 9_000_000, 0.3462)
    _position(
        con,
        ALPHA,
        PERIOD,
        NEWCO,
        "NEWCO HOLDINGS",
        5_000,
        500_000,
        None,
        leg="PUT",
        option_value_basis="unknown",
    )

    _position(con, BETA, PREV, STEADY, "STEADY UTILITIES", 5_000, 1_000_000, 1.0)
    _position(con, BETA, PERIOD, STEADY, "STEADY UTILITIES", 10_000, 2_000_000, 1.0)

    _position(con, GAMMA, PREV, STEADY, "STEADY UTILITIES", 40_000, 9_000_000, 1.0)
    _position(con, GAMMA, PERIOD, STEADY, "STEADY UTILITIES", 40_000, 9_000_000, 1.0)

    _record_split(con)
    _record_succession(con)
    con.close()
    return path


@pytest.fixture
def built(store: Path) -> Path:
    """The same store with Layer 3 built through the CLI itself."""
    result = runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)])
    assert result.exit_code == 0, result.output
    return store


@pytest.fixture
def deep_store(store: Path) -> Path:
    """Three built periods, so a boundary option has more than one thing to pick.

    With two periods, `--prev` can only ever name the value it already defaults
    to, and a test asserting the default output proves nothing about the flag.
    A third snapshot gives every boundary option a wrong answer available to it.
    """
    con = connect(store)
    try:
        _manager(
            con, ALPHA, EARLIEST, "ALPHA CAPITAL LLC", equity_value_usd=17_000_000, positions=3
        )
        _position(con, ALPHA, EARLIEST, MEGACHIP, "MEGACHIP CORP", 100_000, 10_000_000, 0.588)
        _position(con, ALPHA, EARLIEST, OLDCO, "OLDCO INDUSTRIES", 50_000, 5_000_000, 0.294)
        _position(con, ALPHA, EARLIEST, STEADY, "STEADY UTILITIES", 10_000, 2_000_000, 0.118)
    finally:
        con.close()
    return store


def _prev_periods(path: Path, period: date) -> set[date]:
    con = connect(path, read_only=True)
    try:
        return {
            row[0]
            for row in con.execute(
                "SELECT DISTINCT prev_period FROM mart.position_delta WHERE period = ?", [period]
            ).fetchall()
        }
    finally:
        con.close()


def _securities(output: str) -> list[str]:
    """The security column of a `changes` body row, in printed order."""
    known = {"MEGACHIP", "NEWCO", "OLDCO", "STEADY", "TEEKAY"}
    return [
        ln.split()[0] for ln in output.splitlines() if ln[:1].isalpha() and ln.split()[0] in known
    ]


# ---------------------------------------------------------------------------
# deltas
# ---------------------------------------------------------------------------


def test_deltas_builds_the_boundary_and_reports_every_classification(store: Path) -> None:
    result = runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 0, result.output
    assert f"{PREV} -> {PERIOD}" in result.output
    for name in aggregates.CLASSIFICATIONS:
        assert name in result.output

    con = connect(store, read_only=True)
    try:
        rows = con.execute(
            "SELECT classification, count(*) FROM mart.position_delta WHERE period = ? GROUP BY 1",
            [PERIOD],
        ).fetchall()
    finally:
        con.close()
    counts = dict(rows)
    # Alpha: MEGACHIP HELD (split-adjusted), STEADY HELD, TEEKAY HELD (renamed),
    # NEWCO NEW + its PUT leg NEW, OLDCO EXITED. Beta: STEADY ADDED.
    # Gamma: STEADY HELD.
    assert counts["NEW"] == 2
    assert counts["EXITED"] == 1
    assert counts["ADDED"] == 1
    assert counts["HELD"] == 4


def test_deltas_reports_how_many_rows_each_correction_changed(store: Path) -> None:
    result = runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 0, result.output
    assert "§8.6 splits" in result.output
    assert "whose classification the split correction changed" in result.output
    assert "§8.5 successions" in result.output
    assert "rescued from a false EXIT + NEW pair" in result.output

    con = connect(store, read_only=True)
    try:
        corrupted, identity = con.execute(
            "SELECT count(*) FILTER (WHERE is_split_corrupted), "
            "       count(*) FILTER (WHERE is_identity_change) "
            "FROM mart.position_delta WHERE period = ?",
            [PERIOD],
        ).fetchone()
    finally:
        con.close()
    # MEGACHIP would have read as a 900% increase without §8.6; TEEKAY would have
    # read as an EXIT next to a NEW without §8.5.
    assert corrupted == 1
    assert identity == 1


def test_deltas_also_builds_the_aggregates(store: Path) -> None:
    result = runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)])

    assert "manager_change" in result.output
    assert "crowding" in result.output
    con = connect(store, read_only=True)
    try:
        managers = con.execute(
            "SELECT count(*) FROM mart.manager_change WHERE period = ?", [PERIOD]
        ).fetchone()[0]
        crowding = con.execute(
            "SELECT count(*) FROM mart.crowding WHERE period = ?", [PERIOD]
        ).fetchone()[0]
    finally:
        con.close()
    assert managers == 3
    assert crowding > 0


def test_deltas_no_aggregates_leaves_the_aggregate_tables_alone(store: Path) -> None:
    result = runner.invoke(
        app, ["deltas", "--period", str(PERIOD), "--no-aggregates", "--db", str(store)]
    )

    assert result.exit_code == 0, result.output
    con = connect(store, read_only=True)
    try:
        assert (
            con.execute(
                "SELECT count(*) FROM mart.manager_change WHERE period = ?", [PERIOD]
            ).fetchone()[0]
            == 0
        )
    finally:
        con.close()


def test_deltas_refuses_a_boundary_with_no_earlier_snapshot(store: Path) -> None:
    result = runner.invoke(app, ["deltas", "--period", str(PREV), "--db", str(store)])

    assert result.exit_code == 1
    assert "a delta needs two snapshots" in result.output


def test_deltas_differences_against_the_nearest_built_predecessor_by_default(
    deep_store: Path,
) -> None:
    result = runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(deep_store)])

    assert result.exit_code == 0, result.output
    assert f"{PREV} -> {PERIOD}" in result.output
    assert f"{EARLIEST} -> {PERIOD}" not in result.output
    assert _prev_periods(deep_store, PERIOD) == {PREV}


def test_deltas_honours_an_explicit_prev(deep_store: Path) -> None:
    """`--prev` must pick the boundary, not merely agree with the default.

    Asserted against a store holding a *third* snapshot: with only two periods
    the flag can only name the value it would have chosen anyway, so the
    assertion would hold with the option entirely unwired.
    """
    result = runner.invoke(
        app,
        ["deltas", "--period", str(PERIOD), "--prev", str(EARLIEST), "--db", str(deep_store)],
    )

    assert result.exit_code == 0, result.output
    assert f"{EARLIEST} -> {PERIOD}" in result.output
    assert f"{PREV} -> {PERIOD}" not in result.output
    # A period carries one predecessor at a time, so the stored boundary must be
    # the requested one and nothing else.
    assert _prev_periods(deep_store, PERIOD) == {EARLIEST}


def _corrections(path: Path, period: date) -> tuple[int, int]:
    con = connect(path, read_only=True)
    try:
        row = con.execute(
            "SELECT count(*) FILTER (WHERE is_split_corrupted), "
            "       count(*) FILTER (WHERE is_identity_change) "
            "FROM mart.position_delta WHERE period = ?",
            [period],
        ).fetchone()
    finally:
        con.close()
    return (int(row[0]), int(row[1]))


def test_deltas_no_detect_reuses_the_recorded_evidence_and_says_so(store: Path) -> None:
    """The reproducible-rebuild mode, and the label that keeps it honest.

    `--no-detect` skips the §8.5/§8.6 scans and applies whatever `ref.*` already
    holds. Both counts have to be labelled as read rather than found: reporting
    a rebuild as having detected nothing, while it silently applies evidence an
    earlier run detected, misstates where the correction came from.

    The scan count is asserted alongside the label because the label alone is
    just a string the command chooses — it is the "0 securities scanned" that
    shows the scans really were skipped.
    """
    result = runner.invoke(
        app, ["deltas", "--period", str(PERIOD), "--no-detect", "--db", str(store)]
    )

    assert result.exit_code == 0, result.output
    assert "read from ref.*" in result.output
    assert "found by this scan" not in result.output
    assert "0 securities scanned" in result.output
    # The corrections still fire — the evidence was already on record.
    assert _corrections(store, PERIOD) == (1, 1)


def test_deltas_detect_scans_and_labels_the_counts_as_this_scans_own(store: Path) -> None:
    result = runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 0, result.output
    assert "found by this scan" in result.output
    assert "read from ref.*" not in result.output
    assert "0 securities scanned" not in result.output
    assert _corrections(store, PERIOD) == (1, 1)


def test_deltas_states_the_band_that_separates_held_from_a_change(store: Path) -> None:
    result = runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)])

    assert "HELD means the split-adjusted share change was within" in result.output
    assert "delta_hold_band_pct" in result.output


# ---------------------------------------------------------------------------
# changes
# ---------------------------------------------------------------------------


def test_changes_sorts_by_absolute_value_change(built: Path) -> None:
    result = runner.invoke(app, ["changes", ALPHA, "--period", str(PERIOD), "--db", str(built)])

    assert result.exit_code == 0, result.output
    order = [
        line.split()[0]
        for line in result.output.splitlines()
        if line[:1].isalpha() and line.split()[0] in {"NEWCO", "MEGACHIP", "OLDCO", "STEADY"}
    ]
    # NEWCO enters at +$9m, OLDCO leaves at -$5m, MEGACHIP is +$2m, STEADY flat.
    # A NEW row has no earlier value and an EXITED row no later one, so both are
    # only ranked at all because the value-change expression reads the absent
    # side as zero.
    assert order[:3] == ["NEWCO", "OLDCO", "MEGACHIP"]


def test_changes_marks_the_row_the_split_correction_rescued(built: Path) -> None:
    result = runner.invoke(app, ["changes", ALPHA, "--period", str(PERIOD), "--db", str(built)])

    assert (
        "[split x10 adjusted, confidence 0.95: reading the filed share counts "
        "would have said ADDED]"
    ) in result.output
    megachip = next(ln for ln in result.output.splitlines() if ln.startswith("MEGACHIP"))
    assert " HELD " in megachip


def test_changes_marks_the_row_the_succession_correction_rescued(built: Path) -> None:
    result = runner.invoke(app, ["changes", ALPHA, "--period", str(PERIOD), "--db", str(built)])

    assert (
        f"[was CUSIP {TEEKAY_OLD} in the earlier filing, §8.5 succession, confidence 0.87]"
    ) in result.output
    assert "changed CUSIP between the two filings" in result.output


def test_a_rewritten_row_carries_the_confidence_of_the_rule_that_rewrote_it(
    built: Path,
) -> None:
    """Neither §8.5 nor §8.6 is certain, so a rewritten row must say how sure it is.

    `docs/KNOWN-ISSUES.md` records two successions accepted at ~0.67 that are
    provably wrong. Rendering a marginal call and an unambiguous 10-for-1 with
    identical authority hides the only signal a reader has for telling them
    apart, so the stored confidence travels with the note.
    """
    result = runner.invoke(app, ["changes", ALPHA, "--period", str(PERIOD), "--db", str(built)])

    con = connect(built, read_only=True)
    try:
        split_conf, succession_conf = con.execute(
            "SELECT max(split_confidence), max(succession_confidence) "
            "FROM mart.position_delta WHERE cik = ? AND period = ?",
            [ALPHA, PERIOD],
        ).fetchone()
    finally:
        con.close()
    # The fixture recorded 0.95 and 0.87; read them back rather than restating
    # them, so the view is pinned to the store and not to a literal.
    assert f"confidence {split_conf:.2f}" in result.output
    assert f"confidence {succession_conf:.2f}" in result.output


def test_changes_hides_option_legs_until_asked_and_then_warns_about_their_value(
    built: Path,
) -> None:
    plain = runner.invoke(app, ["changes", ALPHA, "--period", str(PERIOD), "--db", str(built)])
    assert "[PUT]" not in plain.output
    assert "premium or notional" not in plain.output

    with_options = runner.invoke(
        app, ["changes", ALPHA, "--period", str(PERIOD), "--options", "--db", str(built)]
    )
    assert "[PUT]" in with_options.output
    assert "inconsistently\npremium or notional" in with_options.output
    assert "not comparable with an equity one" in with_options.output


def test_changes_top_limits_the_rows_to_the_largest_value_changes(built: Path) -> None:
    everything = runner.invoke(app, ["changes", ALPHA, "--period", str(PERIOD), "--db", str(built)])
    assert len(_securities(everything.output)) == 5

    result = runner.invoke(
        app, ["changes", ALPHA, "--period", str(PERIOD), "--top", "2", "--db", str(built)]
    )

    assert result.exit_code == 0, result.output
    assert _securities(result.output) == ["NEWCO", "OLDCO"]


@pytest.fixture
def two_boundaries(deep_store: Path) -> Path:
    """Layer 3 for both `EARLIEST -> PREV` and `PREV -> PERIOD`."""
    for later in (PREV, PERIOD):
        result = runner.invoke(app, ["deltas", "--period", str(later), "--db", str(deep_store)])
        assert result.exit_code == 0, result.output
    return deep_store


def test_changes_defaults_to_the_latest_boundary_for_that_manager(two_boundaries: Path) -> None:
    result = runner.invoke(app, ["changes", ALPHA, "--db", str(two_boundaries)])

    assert result.exit_code == 0, result.output
    assert f"{PREV} snapshot -> {PERIOD} snapshot" in result.output


def test_changes_honours_an_explicit_period(two_boundaries: Path) -> None:
    """`--period` must select the quarter, not agree with the latest one.

    Two boundaries are built here for the same manager precisely so the option
    has a wrong answer available: against a single-boundary store the assertion
    would pass with the option unwired.
    """
    result = runner.invoke(
        app, ["changes", ALPHA, "--period", str(PREV), "--db", str(two_boundaries)]
    )

    assert result.exit_code == 0, result.output
    assert f"{EARLIEST} snapshot -> {PREV} snapshot" in result.output
    assert str(PERIOD) not in result.output


def test_changes_states_the_snapshot_caveat_and_this_managers_real_staleness(
    built: Path,
) -> None:
    result = runner.invoke(app, ["changes", BETA, "--period", str(PERIOD), "--db", str(built)])

    assert "carries no trade dates" in result.output
    assert "not an observed trade" in result.output
    # Beta's own staleness, not alpha's and not a hardcoded 45-134.
    assert "disclosed 52-141 days after the quarter they describe" in result.output
    assert "norm.manager_period.staleness_days_min/max" in result.output
    assert "Not investment advice." in result.output


def test_changes_without_layer3_says_so_instead_of_showing_an_empty_table(store: Path) -> None:
    result = runner.invoke(app, ["changes", ALPHA, "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 1
    assert "no deltas built" in result.output


def test_changes_carries_the_aggregate_sentence_verbatim(built: Path) -> None:
    result = runner.invoke(app, ["changes", ALPHA, "--period", str(PERIOD), "--db", str(built)])

    con = connect(built, read_only=True)
    try:
        row = aggregates.manager_change_rows(con, PERIOD, ciks=[ALPHA])[0]
    finally:
        con.close()
    assert aggregates.describe_change(row) in result.output


# ---------------------------------------------------------------------------
# screen
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["most-increased", "most-decreased", "new-consensus", "highest-conviction"]
)
def test_every_screen_runs_and_discloses(built: Path, name: str) -> None:
    result = runner.invoke(
        app, ["screen", name, "--period", str(PERIOD), "--min-holders", "1", "--db", str(built)]
    )

    assert result.exit_code == 0, result.output
    assert "quarter-end snapshot and carries no trade dates" in result.output
    # A whole-period view reports the MEDIAN lag rather than quoting the two most
    # extreme filers as though they were the range, so the exact figures are the
    # cohort's, not the endpoints'. What must always be present is the lag itself
    # and the column it came from.
    assert "days after the quarter they describe" in result.output
    assert "norm.manager_period.staleness_days_min/max" in result.output
    assert "Not investment advice." in result.output


def test_most_increased_ranks_a_security_whose_holder_base_grew(built: Path) -> None:
    result = runner.invoke(
        app, ["screen", "most-increased", "--period", str(PERIOD), "--db", str(built)]
    )

    assert "NEWCO HOLDINGS" in result.output
    assert "incr = holders whose reported position was larger" in result.output


def test_crowding_screens_say_affiliate_covered_filers_are_excluded(built: Path) -> None:
    result = runner.invoke(
        app, ["screen", "most-increased", "--period", str(PERIOD), "--db", str(built)]
    )

    assert "exclude affiliate-covered filers (§8.3)" in result.output
    con = connect(built, read_only=True)
    try:
        holders = con.execute(
            "SELECT holder_count FROM mart.crowding WHERE cusip = ? AND period = ?",
            [STEADY, PERIOD],
        ).fetchone()[0]
    finally:
        con.close()
    # Alpha and beta, never the covered sub-adviser.
    assert holders == 2


def test_highest_conviction_names_the_thresholds_it_applied(built: Path) -> None:
    permissive = runner.invoke(
        app, ["screen", "highest-conviction", "--period", str(PERIOD), "--db", str(built)]
    )
    assert "index complexes are NOT excluded" in permissive.output
    assert "ALPHA CAPITAL LLC" in permissive.output

    strict = runner.invoke(
        app,
        [
            "screen",
            "highest-conviction",
            "--period",
            str(PERIOD),
            "--anti-index",
            "--db",
            str(built),
        ],
    )
    assert "min_top10_weight=0.5" in strict.output
    assert "min_equity_value_usd=1,000,000,000" in strict.output
    # Alpha is a $26m book, far under the $1bn floor the anti-index screen sets.
    assert "ALPHA CAPITAL LLC" not in strict.output
    assert "(no managers met the screen)" in strict.output


def test_screen_min_holders_reaches_the_screen(built: Path) -> None:
    """`--min-holders` has to reach the aggregate, not just be accepted.

    `new-consensus` defaults to 20 independent holders, which nothing in a
    three-manager fixture can reach — so the default run finding nothing and the
    relaxed run finding something is the only evidence that the option is wired.
    """
    default = runner.invoke(
        app, ["screen", "new-consensus", "--period", str(PERIOD), "--db", str(built)]
    )
    assert default.exit_code == 0, default.output
    assert "(no securities met the screen)" in default.output

    relaxed = runner.invoke(
        app,
        [
            "screen",
            "new-consensus",
            "--period",
            str(PERIOD),
            "--min-holders",
            "1",
            "--db",
            str(built),
        ],
    )

    assert relaxed.exit_code == 0, relaxed.output
    assert "NEWCO HOLDINGS" in relaxed.output


def test_screen_limit_is_honoured(built: Path) -> None:
    result = runner.invoke(
        app,
        ["screen", "most-increased", "--period", str(PERIOD), "--limit", "1", "--db", str(built)],
    )

    body = [ln for ln in result.output.splitlines() if ln.startswith(("NEWCO", "STEADY", "OLDCO"))]
    assert len(body) == 1


def test_screen_without_layer3_says_so(store: Path) -> None:
    result = runner.invoke(
        app, ["screen", "most-increased", "--period", str(PERIOD), "--db", str(store)]
    )

    assert result.exit_code == 1
    assert "filingscope deltas" in result.output


def test_screen_rejects_an_unknown_name(built: Path) -> None:
    result = runner.invoke(app, ["screen", "best-ideas", "--db", str(built)])

    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# status and manager
# ---------------------------------------------------------------------------


def test_status_shows_a_period_with_no_layer3_as_zero(store: Path) -> None:
    result = runner.invoke(app, ["status", "--db", str(store)])

    assert result.exit_code == 0, result.output
    assert "deltas" in result.output
    assert "A period with 0 deltas has no Layer 3" in result.output


def test_status_shows_which_boundary_a_built_period_was_differenced_across(
    built: Path,
) -> None:
    result = runner.invoke(app, ["status", "--db", str(built)])

    assert result.exit_code == 0, result.output
    assert "differenced from" in result.output
    line = next(ln for ln in result.output.splitlines() if ln.startswith(str(PERIOD)))
    assert str(PREV) in line
    # The earlier period is an endpoint, not a boundary: it has no predecessor.
    earlier = next(ln for ln in result.output.splitlines() if ln.startswith(str(PREV)))
    assert earlier.rstrip().endswith("-")


def test_manager_says_deltas_are_available_and_how_to_see_them(built: Path) -> None:
    result = runner.invoke(app, ["manager", ALPHA, "--period", str(PERIOD), "--db", str(built)])

    assert result.exit_code == 0, result.output
    assert f"differenced against the {PREV} snapshot" in result.output
    assert f"filingscope changes {ALPHA}" in result.output
    assert "not an observed trade" in result.output


def test_manager_says_when_no_deltas_exist_for_that_quarter(store: Path) -> None:
    result = runner.invoke(app, ["manager", ALPHA, "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 0, result.output
    assert "no deltas built for this quarter" in result.output
    assert "filingscope deltas --period" in result.output


# ---------------------------------------------------------------------------
# The honesty gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["deltas", "--period", str(PERIOD)],
        ["changes", ALPHA, "--period", str(PERIOD)],
        ["changes", ALPHA, "--period", str(PERIOD), "--options"],
        ["screen", "most-increased", "--period", str(PERIOD)],
        ["screen", "most-decreased", "--period", str(PERIOD)],
        ["screen", "new-consensus", "--period", str(PERIOD), "--min-holders", "1"],
        ["screen", "highest-conviction", "--period", str(PERIOD)],
        ["status"],
        ["manager", ALPHA, "--period", str(PERIOD)],
    ],
)
def test_no_view_claims_a_trade_was_observed(built: Path, argv: list[str]) -> None:
    result = runner.invoke(app, [*argv, "--db", str(built)])

    assert result.exit_code == 0, result.output
    lowered = result.output.lower()
    found = sorted(w for w in aggregates.FORBIDDEN_TRADE_WORDS if w in lowered)
    assert not found, f"`{' '.join(argv)}` asserts an observed transaction: {found}"


@pytest.mark.parametrize(
    "argv",
    [
        ["deltas", "--period", str(PERIOD)],
        ["changes", ALPHA, "--period", str(PERIOD)],
        ["screen", "most-increased", "--period", str(PERIOD)],
        ["screen", "highest-conviction", "--period", str(PERIOD)],
    ],
)
def test_every_change_view_states_the_snapshot_caveat_the_lag_and_the_scope(
    built: Path, argv: list[str]
) -> None:
    result = runner.invoke(app, [*argv, "--db", str(built)])

    assert result.exit_code == 0, result.output
    assert "quarter-end snapshot and carries no trade dates" in result.output
    assert "difference between two filings, not an observed trade" in result.output
    assert "days after the quarter they describe" in result.output
    assert "norm.manager_period.staleness_days_min/max" in result.output
    assert "no shorts, cash, leverage, bonds, or non-US listings" in result.output
    assert "Not investment advice." in result.output


def test_the_lag_comes_from_the_store_and_is_not_a_constant(store: Path) -> None:
    """Blank the staleness columns and the views must admit they do not know it."""
    con = connect(store)
    try:
        con.execute(
            "UPDATE norm.manager_period SET staleness_days_min = NULL, staleness_days_max = NULL"
        )
    finally:
        con.close()
    assert (
        runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)]).exit_code == 0
    )

    result = runner.invoke(app, ["changes", ALPHA, "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 0, result.output
    assert "the real disclosure lag is unknown" in result.output
    assert "45-134" not in result.output


def test_a_population_view_reports_typical_lag_not_two_outliers(built: Path) -> None:
    """`min(min)..max(max)` describes the two most extreme filers in a cohort.

    On the real 2026Q1 store that reads 0-148 days: the 0 is one manager who
    filed on the quarter end, and the median sits at 41-130. Quoting the extremes
    as the range makes the data look both fresher and staler than it is, so a
    whole-period view reports the median and names the full span separately.
    """
    result = runner.invoke(app, ["screen", "most-increased", "--db", str(built)])

    assert result.exit_code == 0, result.output
    assert "typically disclosed" in result.output
    assert "median" in result.output
    assert "full span across all filers" in result.output


def test_backfill_refresh_bypasses_the_layer0_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`--refresh` must reach the network for BOTH the listing and the ZIP.

    Layer 0 is keyed on URL and never re-fetches, which is what makes rebuilds
    free. The dataset listing is a URL too, so without an escape hatch a
    scheduled refresh consults the listing as it looked on the first run: a newly
    published quarter stays invisible and an already-loaded quarter never sees
    the amendments the SEC folds in for months. Regression guard for that.
    """
    from filingscope import cli as cli_mod

    seen: dict[str, object] = {}

    class _Client:
        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

    def fake_discover(client: object, *, force: bool = False) -> tuple[()]:
        seen["discover_force"] = force
        return ()

    def fake_download(client: object, name: str, **kw: object) -> None:  # pragma: no cover
        raise AssertionError("no dataset should resolve from an empty listing")

    monkeypatch.setattr(cli_mod, "SecClient", _Client)
    monkeypatch.setattr(cli_mod.bulk_13f, "discover_datasets", fake_discover)
    monkeypatch.setattr(cli_mod.bulk_13f, "download_dataset", fake_download)

    store = tmp_path / "s.duckdb"
    for flag, expected in (("--refresh", True), ("--no-refresh", False)):
        seen.clear()
        result = runner.invoke(
            app, ["backfill", "--period", "2026-03-31", "--db", str(store), flag]
        )
        assert result.exit_code == 0, result.output
        assert seen["discover_force"] is expected, flag


def test_backfill_refresh_forces_reextraction_not_just_refetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Refetching alone is not enough.

    Extraction skips a member whose on-disk size already matches what the ZIP
    declares, so fresh bytes whose member size happens to be unchanged would be
    silently ignored. `reextract` has to ride along with `refetch`.
    """
    from filingscope import cli as cli_mod

    calls: dict[str, object] = {}

    class _Client:
        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

    monkeypatch.setattr(cli_mod, "SecClient", _Client)
    monkeypatch.setattr(
        cli_mod.bulk_13f, "download_dataset", lambda c, n, **kw: calls.update(kw) or _Boom()
    )
    monkeypatch.setattr(cli_mod.bulk_13f, "ingest_dataset", lambda con, ex, **kw: _Result())

    store = tmp_path / "s.duckdb"
    result = runner.invoke(app, ["backfill", "--slug", "2026q1", "--db", str(store), "--refresh"])
    assert result.exit_code == 0, result.output
    assert calls == {"refetch": True, "reextract": True}


class _Boom:
    pass


class _Result:
    notes: tuple[()] = ()

    def __str__(self) -> str:
        return "ok"


def test_holders_finds_a_security_by_cusip(store: Path) -> None:
    """CUSIP always works: it is the only identifier a 13F actually contains."""
    result = runner.invoke(app, ["holders", STEADY, "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 0, result.output
    assert "STEADY UTILITIES" in result.output
    assert "ALPHA CAPITAL LLC" in result.output
    assert "BETA PARTNERS LP" in result.output
    # A holder count is not an ownership register, and saying so is not optional.
    assert "13F filers only" in result.output
    assert "$100m threshold" in result.output


def test_holders_resolves_a_ticker_once_one_is_known(store: Path) -> None:
    con = connect(store)
    try:
        create_identifier_table(con)
        con.execute(
            "INSERT INTO ref.security_identifier "
            "(cusip, ticker, exch_code, name, security_type, figi, source, resolved) "
            "VALUES (?, 'STDY', 'US', 'STEADY UTILITIES', 'Common Stock', 'BBG1', 'test', TRUE)",
            [STEADY],
        )
    finally:
        con.close()

    result = runner.invoke(app, ["holders", "stdy", "--period", str(PERIOD), "--db", str(store)])
    assert result.exit_code == 0, result.output
    assert "STEADY UTILITIES" in result.output
    assert "[STDY]" in result.output


def test_holders_refuses_an_unresolved_ticker_rather_than_guessing(store: Path) -> None:
    """The failure has to name the cause, or it reads as "this stock is not held"."""
    result = runner.invoke(app, ["holders", "AAPL", "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 1
    assert "no CUSIP is mapped to ticker AAPL" in result.output
    assert "tickers" in result.output
    assert "CUSIP always works" in result.output


def test_holders_shows_the_quarter_over_quarter_classification(store: Path) -> None:
    runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)])
    result = runner.invoke(app, ["holders", STEADY, "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 0, result.output
    # Alpha holds it flat, Beta added to it: both must be visible as such.
    assert "HELD" in result.output
    assert "ADDED" in result.output


def test_holders_distinguishes_a_new_filer_from_a_new_position(store: Path) -> None:
    """NEW means two different things and they must not render alike.

    A manager that bought, versus a manager that filed no book at all last
    quarter so every line it reports is NEW by construction. Vanguard
    reorganised its filing entities into 2026-03-31 and three new CIKs account
    for 68.5% of every NEW dollar at that boundary without trading a share.
    Unmarked, that reads as the largest buying in the file.
    """
    runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)])
    con = connect(store)
    try:
        # The constant, not a copy of the string: a rename must break this test
        # rather than silently disable the feature it guards.
        con.execute(
            "UPDATE mart.position_delta SET classification = 'NEW', quality_flags = [?] "
            "WHERE cik = ? AND cusip = ?",
            [FIRST_FILING_FLAG, BETA, STEADY],
        )
    finally:
        con.close()

    result = runner.invoke(app, ["holders", STEADY, "--period", str(PERIOD), "--db", str(store)])
    assert result.exit_code == 0, result.output
    assert "NEW*" in result.output
    assert "filed no book at all last quarter" in result.output
    assert "rather than newly bought" in result.output


def test_holders_omits_the_footnote_when_nothing_is_starred(store: Path) -> None:
    """An unconditional footnote is noise, and noise gets skimmed past."""
    runner.invoke(app, ["deltas", "--period", str(PERIOD), "--db", str(store)])
    result = runner.invoke(app, ["holders", STEADY, "--period", str(PERIOD), "--db", str(store)])

    assert result.exit_code == 0, result.output
    assert "filed no book at all" not in result.output
