"""The MCP surface.

An agent quotes what it is handed, so a payload that omits the coverage limit or
the staleness window turns into a confident wrong sentence somewhere downstream.
These tests are mostly about what travels with the numbers.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from filingscope.derive import aggregates
from filingscope.mcp_server import server
from filingscope.store.db import connect

PERIOD = date(2026, 3, 31)
PREV = date(2025, 12, 31)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "store.duckdb"
    con = connect(path)
    aggregates.ensure_tables(con)
    con.execute(
        "INSERT INTO norm.manager_period (cik, period, manager_name, equity_value_usd, "
        "option_value_usd, equity_position_count, option_position_count, "
        "staleness_days_min, staleness_days_max, value_scale, is_covered_by_affiliate) "
        "VALUES ('0000000001', ?, 'Concentrated LP', 9000000000, 200, 1, 1, 45, 134, 1000, FALSE)",
        [PERIOD],
    )
    con.execute(
        "INSERT INTO norm.position (cik, period, cusip, leg, display_name, shares, "
        "value_usd, weight, option_value_basis) VALUES "
        "('0000000001', ?, '037833100', 'EQUITY', 'APPLE INC', 1000, 800, 1.0, NULL),"
        "('0000000001', ?, '037833100', 'PUT', 'APPLE INC', 500, 200, NULL, 'notional')",
        [PERIOD, PERIOD],
    )
    con.execute("INSERT INTO norm.security (cusip, display_name) VALUES ('037833100','APPLE INC')")
    con.execute(
        "INSERT INTO mart.position_delta (cik, period, prev_period, cusip, leg, display_name, "
        "classification, shares, prev_shares_adjusted, share_delta, share_delta_pct, "
        "value_usd, prev_value_usd, value_delta_usd, prev_cusip, is_identity_change) VALUES "
        "('0000000001', ?, ?, '037833100', 'EQUITY', 'APPLE INC', 'ADDED', 1000, 800, 200, "
        "25.0, 800, 600, 200, '037833209', TRUE)",
        [PERIOD, PREV],
    )
    con.close()
    monkeypatch.setenv("FILINGSCOPE_DB", str(path))
    return path


def test_every_tool_carries_the_scope_note(store: Path) -> None:
    for text in (
        server.coverage(),
        server.get_manager("1"),
        server.get_changes("1"),
        server.get_security_holders("037833100"),
    ):
        assert "not investment advice" in text.lower()
        assert "no trade dates" in text.lower()
        assert "long us equity" in text.lower()


def test_no_tool_claims_a_trade_was_observed(store: Path) -> None:
    for text in (server.get_changes("1"), server.get_manager("1")):
        lowered = text.lower()
        for word in ("bought", "sold", "purchased", "traded"):
            assert word not in lowered, f"implies an observed trade: {word}"


def test_changes_reports_the_previous_period_not_a_cusip(store: Path) -> None:
    """Regression: the header read `prev_cusip` where `prev_period` belonged, so
    it rendered an identifier where a date goes — plausible-looking nonsense."""
    header = server.get_changes("1").splitlines()[0]
    assert "2025-12-31 snapshot -> 2026-03-31 snapshot" in header
    assert "037833209" not in header


def test_a_unit_corrected_manager_says_so(store: Path) -> None:
    assert "reported values in thousands" in server.get_manager("1")


def test_an_option_leg_is_labelled_with_its_value_basis(store: Path) -> None:
    text = server.get_manager("1")
    assert "[PUT, value basis: notional]" in text
    assert "not comparable with an equity value" in text


def test_a_renamed_security_is_marked(store: Path) -> None:
    assert "was CUSIP 037833209" in server.get_changes("1")


def test_a_cik_is_accepted_in_any_form(store: Path) -> None:
    for cik in ("1", "0000000001", "CIK0000000001"):
        assert "Concentrated LP" in server.get_manager(cik)


def test_a_missing_manager_answers_plainly(store: Path) -> None:
    assert "No 13F" in server.get_manager("9999999999")
    assert "No change data" in server.get_changes("9999999999")


def test_a_missing_store_explains_how_to_build_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FILINGSCOPE_DB", str(tmp_path / "absent.duckdb"))
    with pytest.raises(FileNotFoundError, match="filingscope backfill"):
        server.coverage()


def test_the_tool_registry_is_what_the_server_exposes() -> None:
    assert set(server.TOOLS) == {
        "search_managers",
        "get_manager",
        "get_changes",
        "get_security_holders",
        "coverage",
    }
    for fn in server.TOOLS.values():
        assert fn.__doc__, "every tool needs a description an agent can select on"
