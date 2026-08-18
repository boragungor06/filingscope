"""Layer 2 build — the §8 corrections applied together, in order.

These tests exist because the rules interact. Units inferred before amendment
replay would see a fragment of the portfolio; weights computed before option
segregation would be dominated by notional values; affiliate coverage resolved
per manager rather than per cohort would never fire at all.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pytest

from filingscope.normalize import pipeline
from filingscope.normalize.pipeline import build, staleness_bounds
from filingscope.parse.infotable import parse_infotable
from filingscope.parse.models import Filing, Holding, OtherManager, ParsedFiling
from filingscope.parse.primary_doc import parse_primary_doc
from filingscope.store.db import connect_memory
from filingscope.store.staging import stage_filing

FIXTURES = Path(__file__).parent / "fixtures"
PERIOD = date(2026, 3, 31)
FILED = date(2026, 5, 15)
AAPL = "037833100"
MSFT = "594918104"
GOOG_C = "02079K107"
GOOGL_A = "02079K305"


@pytest.fixture
def con() -> duckdb.DuckDBPyConnection:
    c = connect_memory()
    yield c
    c.close()


def _filing(accession: str, cik: str = "0000000001", **kw) -> Filing:
    base = {
        "accession": accession,
        "cik": cik,
        "submission_type": "13F-HR",
        "report_type": "13F HOLDINGS REPORT",
        "period_of_report": PERIOD,
        "filing_manager_name": f"Manager {cik}",
    }
    return Filing(**{**base, **kw})


def _row(row_num: int, cusip: str = AAPL, price: float = 250.0, shares: int = 100_000, **kw):
    base = {
        "name_of_issuer": "APPLE INC",
        "title_of_class": "COM",
        "cusip": cusip,
        "value_raw": round(price * shares),
        "ssh_prnamt": shares,
        "ssh_prnamt_type": "SH",
    }
    return Holding(row_num=row_num, **{**base, **kw})


def _stage(con, parsed: ParsedFiling, filed_at: date = FILED) -> None:
    stage_filing(con, parsed, filed_at=filed_at)


def _mp(con, cik: str = "0000000001", period: date = PERIOD) -> dict:
    """One manager_period row as plain Python values.

    Deliberately not `fetchdf()`: pandas hands back numpy scalars, so
    `row["is_notice_only"] is True` fails against `np.True_` even when the value
    is correct — an assertion that tests the adapter rather than the pipeline.
    """
    cur = con.execute(
        "SELECT * FROM norm.manager_period WHERE cik = ? AND period = ?", [cik, period]
    )
    names = [d[0] for d in cur.description]
    row = cur.fetchone()
    assert row is not None, f"no manager_period for {cik} {period}"
    return dict(zip(names, row, strict=True))


# --- staleness -------------------------------------------------------------


def test_staleness_bounds_span_the_whole_quarter() -> None:
    """A position could have been opened any day of the quarter and is disclosed
    on the filing date. Reporting only the filing date implies a trade happened
    then, which is the §16 dishonesty this field prevents."""
    lo, hi = staleness_bounds(date(2026, 3, 31), date(2026, 5, 15))
    assert lo == 45
    assert hi == 134


def test_staleness_bounds_of_unknown_dates() -> None:
    assert staleness_bounds(None, FILED) == (None, None)
    assert staleness_bounds(PERIOD, None) == (None, None)


# --- §8.1 units integrated -------------------------------------------------


def test_thousands_filing_is_scaled_to_dollars(con: duckdb.DuckDBPyConnection) -> None:
    rows = tuple(
        _row(i, cusip=f"00000000{i}", price=p, shares=100_000)
        for i, p in enumerate([250.0, 340.0, 80.0, 57.0, 154.0, 500.0], start=1)
    )
    thousands = tuple(
        Holding(
            row_num=h.row_num,
            name_of_issuer=h.name_of_issuer,
            title_of_class=h.title_of_class,
            cusip=h.cusip,
            value_raw=round((h.value_raw or 0) / 1000),
            ssh_prnamt=h.ssh_prnamt,
            ssh_prnamt_type="SH",
        )
        for h in rows
    )
    _stage(con, ParsedFiling(_filing("A"), thousands), filed_at=date(2022, 11, 14))
    build(con)

    row = _mp(con)
    assert row["value_scale"] == 1000
    # Recovered dollar value must match the true book, not the reported thousands.
    assert row["equity_value_usd"] == pytest.approx(sum(h.value_raw for h in rows), rel=1e-6)


def test_dollar_filing_is_not_rescaled(con: duckdb.DuckDBPyConnection) -> None:
    rows = tuple(_row(i, cusip=f"00000000{i}") for i in range(1, 7))
    _stage(con, ParsedFiling(_filing("A"), rows))
    build(con)
    assert _mp(con)["value_scale"] == 1


# --- §8.2 amendments integrated -------------------------------------------


def test_new_holdings_amendment_grows_the_resolved_book(con: duckdb.DuckDBPyConnection) -> None:
    original = ParsedFiling(
        _filing("A", table_entry_total=6), tuple(_row(i, cusip=f"00000000{i}") for i in range(1, 7))
    )
    amendment = ParsedFiling(
        _filing(
            "B",
            submission_type="13F-HR/A",
            is_amendment=True,
            amendment_no=1,
            amendment_type="NEW HOLDINGS",
        ),
        (_row(1, cusip=MSFT),),
    )
    _stage(con, original, filed_at=FILED)
    _stage(con, amendment, filed_at=date(2026, 6, 20))
    build(con)

    row = _mp(con)
    assert row["row_count"] == 7
    assert row["equity_position_count"] == 7
    assert row["effective_accession"] == "A"
    assert "A:base" in list(row["amendment_actions"])
    assert "B:append" in list(row["amendment_actions"])


def test_restatement_replaces_the_resolved_book(con: duckdb.DuckDBPyConnection) -> None:
    _stage(
        con, ParsedFiling(_filing("A"), tuple(_row(i, cusip=f"00000000{i}") for i in range(1, 7)))
    )
    _stage(
        con,
        ParsedFiling(
            _filing(
                "B", submission_type="13F-HR/A", is_amendment=True, amendment_type="RESTATEMENT"
            ),
            (_row(1, cusip=MSFT),),
        ),
        filed_at=date(2026, 6, 20),
    )
    build(con)

    row = _mp(con)
    assert row["row_count"] == 1
    assert row["effective_accession"] == "B"


# --- §8.3 aggregation and coverage integrated ------------------------------


def test_sub_adviser_lots_collapse_into_one_position(con: duckdb.DuckDBPyConnection) -> None:
    rows = (_row(1, shares=100_000), _row(2, shares=50_000), _row(3, cusip=MSFT))
    _stage(con, ParsedFiling(_filing("A"), rows))
    build(con)

    apple = con.execute(
        "SELECT shares, row_count FROM norm.position WHERE cusip = ? AND leg = 'EQUITY'", [AAPL]
    ).fetchone()
    assert apple == (150_000, 2)
    assert _mp(con)["row_count"] == 3
    assert _mp(con)["equity_position_count"] == 2


def test_affiliate_covered_filer_is_marked(con: duckdb.DuckDBPyConnection) -> None:
    """Cross-filing dedup needs the whole period cohort, so it can only be
    resolved after every manager in the period is built."""
    parent = _filing(
        "A",
        cik="0000000001",
        form_13f_file_number="028-00001",
        other_managers=(OtherManager(sequence_number=1, name="Sub", form_13f_file_number="28-2"),),
        other_included_managers_count=1,
        table_value_total=900,
    )
    sub = _filing("B", cik="0000000002", form_13f_file_number="028-00002", table_value_total=100)

    _stage(con, ParsedFiling(parent, (_row(1),)))
    _stage(con, ParsedFiling(sub, (_row(1),)))
    report = build(con)

    assert _mp(con, "0000000001")["is_covered_by_affiliate"] is False
    assert _mp(con, "0000000002")["is_covered_by_affiliate"] is True
    assert list(_mp(con, "0000000002")["covered_by"]) == ["A"]
    assert report.covered_manager_periods == 1


# --- §8.4 options integrated -----------------------------------------------


def test_options_become_their_own_leg_and_carry_no_weight(con: duckdb.DuckDBPyConnection) -> None:
    rows = (
        _row(1, shares=100_000),
        _row(2, cusip=AAPL, shares=40_000, put_call="Put"),
    )
    _stage(con, ParsedFiling(_filing("A"), rows))
    build(con)

    legs = dict(
        con.execute("SELECT leg, value_usd FROM norm.position WHERE cusip = ?", [AAPL]).fetchall()
    )
    assert set(legs) == {"EQUITY", "PUT"}

    weights = con.execute(
        "SELECT leg, weight FROM norm.position WHERE cusip = ?", [AAPL]
    ).fetchall()
    assert dict(weights)["PUT"] is None, "an option leg has no comparable weight"
    assert dict(weights)["EQUITY"] == pytest.approx(1.0)


def test_equity_and_option_value_are_reported_separately(con: duckdb.DuckDBPyConnection) -> None:
    rows = (_row(1, shares=100_000), _row(2, shares=100_000, put_call="Call"))
    _stage(con, ParsedFiling(_filing("A"), rows))
    build(con)

    row = _mp(con)
    assert row["equity_value_usd"] == 25_000_000
    assert row["option_value_usd"] == 25_000_000
    assert row["total_value_usd"] == 50_000_000


def test_option_value_basis_is_recorded(con: duckdb.DuckDBPyConnection) -> None:
    rows = (_row(1, shares=100_000), _row(2, shares=100_000, put_call="Put"))
    _stage(con, ParsedFiling(_filing("A"), rows))
    build(con)

    basis = con.execute(
        "SELECT option_value_basis FROM norm.position WHERE leg = 'PUT'"
    ).fetchone()[0]
    assert basis == "notional"


def test_puts_and_calls_are_distinct_legs(con: duckdb.DuckDBPyConnection) -> None:
    rows = (_row(1), _row(2, put_call="Put"), _row(3, put_call="Call"))
    _stage(con, ParsedFiling(_filing("A"), rows))
    build(con)
    legs = {
        r[0]
        for r in con.execute("SELECT leg FROM norm.position WHERE cusip = ?", [AAPL]).fetchall()
    }
    assert legs == {"EQUITY", "PUT", "CALL"}


# --- §8.7 issuer identity integrated ---------------------------------------


def test_share_classes_stay_separate_positions(con: duckdb.DuckDBPyConnection) -> None:
    rows = (
        Holding(1, "ALPHABET INC", "CAP STK CL C", GOOG_C, 10_000_000, 30_000, "SH"),
        Holding(2, "ALPHABET INC", "CAP STK CL A", GOOGL_A, 20_000_000, 55_000, "SH"),
    )
    _stage(con, ParsedFiling(_filing("A"), rows))
    build(con)

    positions = con.execute(
        "SELECT cusip, issuer_cusip6, title_of_class FROM norm.position ORDER BY cusip"
    ).fetchall()
    assert [p[0] for p in positions] == [GOOG_C, GOOGL_A]
    assert {p[1] for p in positions} == {"02079K"}, "one issuer"
    assert len({p[2] for p in positions}) == 2, "two securities"


def test_security_master_is_built(con: duckdb.DuckDBPyConnection) -> None:
    _stage(con, ParsedFiling(_filing("A"), (_row(1), _row(2, cusip=MSFT))))
    report = build(con)

    assert report.securities == 2
    row = con.execute(
        "SELECT display_name, check_digit_ok, holder_count FROM norm.security WHERE cusip = ?",
        [AAPL],
    ).fetchone()
    assert row == ("APPLE INC", True, 1)


def test_security_holder_count_spans_managers(con: duckdb.DuckDBPyConnection) -> None:
    _stage(con, ParsedFiling(_filing("A", cik="0000000001"), (_row(1),)))
    _stage(con, ParsedFiling(_filing("B", cik="0000000002"), (_row(1),)))
    build(con)
    assert (
        con.execute("SELECT holder_count FROM norm.security WHERE cusip = ?", [AAPL]).fetchone()[0]
        == 2
    )


# --- scale and streaming ---------------------------------------------------


def test_no_holdings_are_lost_across_the_write_batch_boundary(
    con: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression, and the nastiest bug this pipeline has had.

    The build streams a single ordered scan of staging while writing results as
    it goes. DuckDB ties a pending result to the connection that produced it, so
    issuing the write on that same connection silently truncated the scan: every
    manager after the first flush came out with zero holdings.

    Nothing failed. The build reported success, the whole suite passed, and the
    output looked plausible — on a real quarter it dropped 84% of 3.8M holdings
    and only a row-count reconciliation against staging revealed it. The reader
    now runs on its own cursor.
    """
    monkeypatch.setattr(pipeline, "_WRITE_BATCH", 2)

    managers = 7
    per_manager = 3
    for n in range(managers):
        cik = f"{n:010d}"
        rows = tuple(_row(i, cusip=f"00000{n:02d}{i:02d}") for i in range(1, per_manager + 1))
        _stage(con, ParsedFiling(_filing(f"ACC{n}", cik=cik), rows))

    build(con)

    staged = con.execute("SELECT count(*) FROM staging.holding").fetchone()[0]
    resolved = con.execute(
        "SELECT sum(row_count) FROM norm.manager_period WHERE period = ?", [PERIOD]
    ).fetchone()[0]
    positions = con.execute("SELECT count(*) FROM norm.position").fetchone()[0]

    assert staged == managers * per_manager
    assert resolved == staged, "every staged holding must reach Layer 2"
    assert positions == managers * per_manager

    empty = con.execute(
        "SELECT count(*) FROM norm.manager_period WHERE period = ? AND row_count = 0", [PERIOD]
    ).fetchone()[0]
    assert empty == 0


def test_every_manager_is_emitted_even_when_some_have_no_holdings(
    con: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Notices carry no rows, so the streaming scan skips them entirely. The
    lockstep between the filing list and the holdings scan has to tolerate that
    without falling out of alignment."""
    monkeypatch.setattr(pipeline, "_WRITE_BATCH", 2)

    for n in range(6):
        cik = f"{n:010d}"
        if n % 2:
            _stage(con, ParsedFiling(_filing(f"ACC{n}", cik=cik, submission_type="13F-NT"), ()))
        else:
            _stage(
                con, ParsedFiling(_filing(f"ACC{n}", cik=cik), (_row(1, cusip=f"0000000{n:02d}"),))
            )

    report = build(con)

    assert report.manager_periods == 6
    assert con.execute("SELECT count(*) FROM norm.position").fetchone()[0] == 3


def test_notice_only_manager_can_be_marked_affiliate_covered(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """Regression. A notice-only manager has no accession that replaced the book,
    so `effective_accession` is NULL. Keying the coverage UPDATE on it matched
    nothing — and notices are exactly the population most likely to be covered.
    """
    parent = _filing(
        "PARENT",
        cik="0000000001",
        form_13f_file_number="028-00001",
        table_value_total=900,
    )
    notice = _filing(
        "NOTICE",
        cik="0000000002",
        submission_type="13F-NT",
        other_managers=(OtherManager(sequence_number=1, name="Parent", cik="0000000001"),),
    )

    _stage(con, ParsedFiling(parent, (_row(1),)))
    _stage(con, ParsedFiling(notice, ()))
    report = build(con)

    assert _mp(con, "0000000002")["effective_accession"] is None
    assert _mp(con, "0000000002")["is_covered_by_affiliate"] is True
    assert _mp(con, "0000000001")["is_covered_by_affiliate"] is False
    assert report.covered_manager_periods == 1


def test_bulk_insert_handles_a_partial_final_chunk(con: duckdb.DuckDBPyConnection) -> None:
    """Rows are folded into multi-row VALUES clauses for speed (10x over
    executemany). The last chunk is almost never full, so it generates different
    SQL from every chunk before it — the one shape most likely to be wrong."""
    con.execute("CREATE TABLE norm.chunk_probe (a INTEGER, b VARCHAR)")
    rows = [[i, f"row-{i}"] for i in range(23)]

    pipeline._bulk_insert(con, "INSERT INTO norm.chunk_probe (a, b)", 2, rows, chunk=5)

    count, distinct, first, last = con.execute(
        "SELECT count(*), count(DISTINCT a), min(a), max(a) FROM norm.chunk_probe"
    ).fetchone()
    assert (count, distinct, first, last) == (23, 23, 0, 22)
    assert con.execute("SELECT b FROM norm.chunk_probe WHERE a = 22").fetchone()[0] == "row-22"


def test_bulk_insert_of_nothing_is_a_no_op(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("CREATE TABLE norm.chunk_probe (a INTEGER)")
    pipeline._bulk_insert(con, "INSERT INTO norm.chunk_probe (a)", 1, [])
    assert con.execute("SELECT count(*) FROM norm.chunk_probe").fetchone()[0] == 0


# --- rebuild semantics -----------------------------------------------------


def test_rebuild_is_idempotent(con: duckdb.DuckDBPyConnection) -> None:
    """Reprocessing is routine, not a migration — running it twice must not
    duplicate rows or change any number."""
    _stage(con, ParsedFiling(_filing("A"), (_row(1), _row(2, cusip=MSFT))))

    first = build(con)
    snapshot = con.execute("SELECT * FROM norm.position ORDER BY cusip").fetchall()
    second = build(con)

    assert con.execute("SELECT count(*) FROM norm.manager_period").fetchone()[0] == 1
    assert con.execute("SELECT * FROM norm.position ORDER BY cusip").fetchall() == snapshot
    assert (first.manager_periods, first.positions) == (second.manager_periods, second.positions)


def test_build_of_empty_staging_does_not_crash(con: duckdb.DuckDBPyConnection) -> None:
    report = build(con)
    assert report.manager_periods == 0
    assert report.positions == 0


def test_notice_only_manager_has_no_positions(con: duckdb.DuckDBPyConnection) -> None:
    """13F-NT means an affiliate reports these holdings. It must not read as a
    manager who liquidated (§8.8)."""
    _stage(con, ParsedFiling(_filing("A", submission_type="13F-NT"), ()))
    build(con)

    row = _mp(con)
    assert row["is_notice_only"] is True
    assert row["equity_position_count"] == 0
    assert con.execute("SELECT count(*) FROM norm.position").fetchone()[0] == 0


# --- against the real filing ----------------------------------------------


def test_real_berkshire_filing_reconciles_to_the_dollar(con: duckdb.DuckDBPyConnection) -> None:
    filing = parse_primary_doc(
        (FIXTURES / "berkshire_2026q2_primary_doc.xml").read_bytes(),
        accession="0001193125-26-352200",
    )
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    _stage(con, ParsedFiling(filing, holdings), filed_at=date(2026, 8, 14))
    build(con)

    row = _mp(con, "0001067983", date(2026, 6, 30))
    assert row["value_scale"] == 1
    assert row["equity_value_usd"] == 299_253_556_246
    assert row["equity_value_usd"] == row["declared_value_total"]
    assert row["row_count"] == 89
    assert row["equity_position_count"] == 29
    assert row["option_position_count"] == 0
    assert row["staleness_days_min"] == 45
    assert row["staleness_days_max"] == 135
    assert list(row["quality_flags"]) == []


def test_real_berkshire_weights_sum_to_one(con: duckdb.DuckDBPyConnection) -> None:
    filing = parse_primary_doc(
        (FIXTURES / "berkshire_2026q2_primary_doc.xml").read_bytes(),
        accession="0001193125-26-352200",
    )
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    _stage(con, ParsedFiling(filing, holdings), filed_at=date(2026, 8, 14))
    build(con)

    total_weight, top_weight, top_name = con.execute(
        """
        SELECT sum(weight), max(weight),
               arg_max(display_name, weight)
        FROM norm.position WHERE leg = 'EQUITY'
        """
    ).fetchone()
    assert total_weight == pytest.approx(1.0)
    assert top_name == "APPLE INC"
    assert top_weight == pytest.approx(0.2204, abs=0.001)


def test_real_berkshire_apple_aggregates_twelve_lots(con: duckdb.DuckDBPyConnection) -> None:
    filing = parse_primary_doc(
        (FIXTURES / "berkshire_2026q2_primary_doc.xml").read_bytes(),
        accession="0001193125-26-352200",
    )
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    _stage(con, ParsedFiling(filing, holdings), filed_at=date(2026, 8, 14))
    build(con)

    shares, value, lots, price = con.execute(
        "SELECT shares, value_usd, row_count, implied_price FROM norm.position "
        "WHERE cusip = ? AND leg = 'EQUITY'",
        [AAPL],
    ).fetchone()
    assert (shares, value, lots) == (227_917_808, 65_950_296_923, 12)
    assert price == pytest.approx(289.36, abs=0.01)
