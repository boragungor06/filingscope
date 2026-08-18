from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pytest

from filingscope.parse.infotable import parse_infotable
from filingscope.parse.models import Filing, Holding, ParsedFiling
from filingscope.parse.primary_doc import parse_primary_doc
from filingscope.store.db import connect_memory, rebuild_derived
from filingscope.store.staging import check_filing, stage_filing, staged_accessions

FIXTURES = Path(__file__).parent / "fixtures"
ACC = "0001193125-26-352200"


@pytest.fixture
def con() -> duckdb.DuckDBPyConnection:
    c = connect_memory()
    yield c
    c.close()


@pytest.fixture(scope="module")
def berkshire() -> ParsedFiling:
    filing = parse_primary_doc(
        (FIXTURES / "berkshire_2026q2_primary_doc.xml").read_bytes(), accession=ACC
    )
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    return ParsedFiling(filing=filing, holdings=holdings)


def _filing(**kw) -> Filing:
    base = {
        "accession": "0000000000-00-000000",
        "cik": "0000012345",
        "submission_type": "13F-HR",
        "report_type": "13F HOLDINGS REPORT",
        "period_of_report": date(2026, 3, 31),
        "filing_manager_name": "Test Manager LP",
    }
    return Filing(**{**base, **kw})


def _holding(row_num: int = 1, value: int = 1000, shares: int = 100, **kw) -> Holding:
    base = {
        "row_num": row_num,
        "name_of_issuer": "ACME CORP",
        "title_of_class": "COM",
        "cusip": "037833100",
        "value_raw": value,
        "ssh_prnamt": shares,
        "ssh_prnamt_type": "SH",
    }
    return Holding(**{**base, **kw})


# --- checksum validation --------------------------------------------------


def test_checksums_pass_on_a_real_filing(berkshire: ParsedFiling) -> None:
    check = check_filing(berkshire.filing, berkshire.holdings)
    assert check.rows_parsed == 89
    assert check.entry_total_matches is True
    assert check.value_total_matches is True
    assert check.ok is True


def test_row_count_mismatch_is_caught() -> None:
    check = check_filing(_filing(table_entry_total=5), (_holding(),))
    assert check.entry_total_matches is False
    assert check.ok is False


def test_value_total_mismatch_is_caught() -> None:
    check = check_filing(_filing(table_value_total=999_999), (_holding(value=1000),))
    assert check.value_total_matches is False
    assert check.ok is False


def test_small_rounding_drift_is_tolerated() -> None:
    """Filers round declared totals; an exact-match rule would flag clean filings
    so often that the flag stops meaning anything."""
    check = check_filing(_filing(table_value_total=1_000_000), (_holding(value=1_000_400),))
    assert check.value_total_matches is True


def test_undeclared_totals_are_unknown_not_failed() -> None:
    check = check_filing(_filing(), (_holding(),))
    assert check.entry_total_matches is None
    assert check.value_total_matches is None
    assert check.ok is True


def test_confidential_treatment_warns() -> None:
    check = check_filing(_filing(is_confidential_omitted=True), (_holding(),))
    assert any("confidential_treatment" in w for w in check.warnings)


def test_notice_filing_warns() -> None:
    check = check_filing(_filing(submission_type="13F-NT"), ())
    assert any("notice_filing" in w for w in check.warnings)


def test_malformed_cusip_warns() -> None:
    check = check_filing(_filing(), (_holding(cusip="12345"),))
    assert any("malformed_cusip" in w for w in check.warnings)


def test_option_rows_are_reported_not_penalised() -> None:
    check = check_filing(_filing(), (_holding(put_call="Put"),))
    assert any("option_rows: 1" in w for w in check.warnings)
    assert check.ok is True


# --- staging writes -------------------------------------------------------


def test_stage_writes_filing_and_holdings(
    con: duckdb.DuckDBPyConnection, berkshire: ParsedFiling
) -> None:
    stage_filing(
        con, berkshire, source_url="https://example.invalid/p.xml", filed_at=date(2026, 8, 14)
    )

    filing_row = con.execute(
        "SELECT cik, filing_manager_name, period_of_report, filed_at, table_entry_total "
        "FROM staging.filing WHERE accession = ?",
        [ACC],
    ).fetchone()
    assert filing_row == (
        "0001067983",
        "Berkshire Hathaway Inc",
        date(2026, 6, 30),
        date(2026, 8, 14),
        89,
    )

    (rows,) = con.execute(
        "SELECT count(*) FROM staging.holding WHERE accession = ?", [ACC]
    ).fetchone()
    assert rows == 89

    (managers,) = con.execute(
        "SELECT count(*) FROM staging.other_manager WHERE accession = ?", [ACC]
    ).fetchone()
    assert managers == 14


def test_staged_values_sum_to_declared_total(
    con: duckdb.DuckDBPyConnection, berkshire: ParsedFiling
) -> None:
    stage_filing(con, berkshire)
    (total, declared) = con.execute(
        """
        SELECT sum(h.value_raw), any_value(f.table_value_total)
        FROM staging.holding h JOIN staging.filing f USING (accession)
        WHERE h.accession = ?
        """,
        [ACC],
    ).fetchone()
    assert total == declared == 299_253_556_246


def test_restaging_replaces_rather_than_appends(
    con: duckdb.DuckDBPyConnection, berkshire: ParsedFiling
) -> None:
    """Reparsing from the Layer 0 archive must be safe to repeat."""
    stage_filing(con, berkshire)
    stage_filing(con, berkshire)

    assert con.execute("SELECT count(*) FROM staging.filing").fetchone()[0] == 1
    assert con.execute("SELECT count(*) FROM staging.holding").fetchone()[0] == 89
    assert con.execute("SELECT count(*) FROM staging.other_manager").fetchone()[0] == 14
    assert con.execute("SELECT count(*) FROM staging.filing_check").fetchone()[0] == 1


def test_restaging_with_fewer_rows_removes_the_old_ones(con: duckdb.DuckDBPyConnection) -> None:
    acc = "0000000000-00-000001"
    big = ParsedFiling(_filing(accession=acc), tuple(_holding(i) for i in range(1, 6)))
    small = ParsedFiling(_filing(accession=acc), (_holding(1),))

    stage_filing(con, big)
    stage_filing(con, small)
    assert con.execute("SELECT count(*) FROM staging.holding").fetchone()[0] == 1


def test_check_result_is_persisted(con: duckdb.DuckDBPyConnection) -> None:
    stage_filing(con, ParsedFiling(_filing(table_entry_total=99), (_holding(),)))
    row = con.execute(
        "SELECT rows_parsed, entry_total_declared, entry_total_matches FROM staging.filing_check"
    ).fetchone()
    assert row == (1, 99, False)


def test_parsed_warnings_are_persisted_alongside_check_warnings(
    con: duckdb.DuckDBPyConnection,
) -> None:
    parsed = ParsedFiling(
        _filing(submission_type="13F-NT"), (), warnings=("notice_filing: reported by affiliate",)
    )
    stage_filing(con, parsed)
    (warnings,) = con.execute("SELECT warnings FROM staging.filing_check").fetchone()
    assert any("notice_filing" in w for w in warnings)


def test_notice_filing_stages_with_zero_holdings(con: duckdb.DuckDBPyConnection) -> None:
    """13F-NT must be present but hold nothing — filtering it out entirely would
    hide that the manager filed at all (§8.8)."""
    stage_filing(con, ParsedFiling(_filing(submission_type="13F-NT"), ()))
    assert con.execute("SELECT count(*) FROM staging.filing").fetchone()[0] == 1
    assert con.execute("SELECT count(*) FROM staging.holding").fetchone()[0] == 0


def test_staged_accessions_reports_what_is_already_done(
    con: duckdb.DuckDBPyConnection, berkshire: ParsedFiling
) -> None:
    assert staged_accessions(con) == set()
    stage_filing(con, berkshire)
    assert staged_accessions(con) == {ACC}


def test_duplicate_cusips_survive_staging(
    con: duckdb.DuckDBPyConnection, berkshire: ParsedFiling
) -> None:
    stage_filing(con, berkshire)
    (rows, cusips) = con.execute(
        "SELECT count(*), count(DISTINCT cusip) FROM staging.holding WHERE accession = ?", [ACC]
    ).fetchone()
    assert rows == 89
    assert cusips == 29


# --- rebuild ---------------------------------------------------------------


def test_rebuild_derived_leaves_staging_intact(
    con: duckdb.DuckDBPyConnection, berkshire: ParsedFiling
) -> None:
    stage_filing(con, berkshire)
    con.execute("CREATE TABLE norm.holding AS SELECT * FROM staging.holding")
    con.execute("CREATE TABLE mart.position AS SELECT * FROM staging.holding")

    rebuild_derived(con)

    assert con.execute("SELECT count(*) FROM staging.holding").fetchone()[0] == 89
    remaining = con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema IN ('norm','mart')"
    ).fetchone()[0]
    assert remaining == 0
