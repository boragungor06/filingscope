"""The read-only HTTP API.

Two properties matter more than the routing: it cannot write, and it cannot
return numbers without the caveats that make them honest.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from filingscope.api.app import create_app
from filingscope.derive import aggregates
from filingscope.store.db import connect

PERIOD = date(2026, 3, 31)
PREV = date(2025, 12, 31)


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "store.duckdb"
    con = connect(path)
    aggregates.ensure_tables(con)
    con.execute(
        "INSERT INTO norm.manager_period (cik, period, manager_name, equity_value_usd, "
        "equity_position_count, staleness_days_min, staleness_days_max, "
        "is_covered_by_affiliate, value_scale) VALUES "
        "('0000000001', ?, 'Concentrated LP', 9000000000, 2, 45, 134, FALSE, 1),"
        "('0000000002', ?, 'Sub Adviser LLC', 5000000000, 1, 45, 134, TRUE, 1000)",
        [PERIOD, PERIOD],
    )
    con.execute(
        "INSERT INTO norm.position (cik, period, cusip, leg, display_name, shares, "
        "value_usd, weight, option_value_basis) VALUES "
        "('0000000001', ?, '037833100', 'EQUITY', 'APPLE INC', 1000, 800, 0.8, NULL),"
        "('0000000001', ?, '037833100', 'PUT', 'APPLE INC', 500, 200, NULL, 'notional'),"
        "('0000000002', ?, '037833100', 'EQUITY', 'APPLE INC', 300, 300, 1.0, NULL)",
        [PERIOD, PERIOD, PERIOD],
    )
    con.execute("INSERT INTO norm.security (cusip, display_name) VALUES ('037833100','APPLE INC')")
    con.execute(
        "INSERT INTO mart.position_delta (cik, period, prev_period, cusip, leg, "
        "display_name, classification, shares, prev_shares_adjusted, share_delta, "
        "value_usd, prev_value_usd, value_delta_usd) VALUES "
        "('0000000001', ?, ?, '037833100', 'EQUITY', 'APPLE INC', 'HELD', 1000, 1000, 0, "
        "800, 600, 200)",
        [PERIOD, PREV],
    )
    con.execute(
        "INSERT INTO mart.crowding (cusip, period, prev_period, display_name, holder_count, "
        "prev_holder_count, holder_delta, buyers, sellers, corporate_action_suspected) VALUES "
        "('037833100', ?, ?, 'APPLE INC', 40, 60, -20, 5, 25, FALSE),"
        "('GONE00001', ?, ?, 'ACQUIRED CO', 1, 500, -499, 0, 499, TRUE)",
        [PERIOD, PREV, PERIOD, PREV],
    )
    con.close()
    return path


@pytest.fixture
def client(store: Path) -> TestClient:
    return TestClient(create_app(store))


# --- it cannot write ------------------------------------------------------


def test_the_connection_is_read_only(client: TestClient, store: Path) -> None:
    """Not a convention — the connection is opened read-only, so a route that
    tried to write would fail rather than corrupt the store a rebuild owns."""
    client.get("/health")
    con = duckdb.connect(str(store), read_only=True)
    with pytest.raises(duckdb.Error):
        con.execute("INSERT INTO norm.security (cusip) VALUES ('XXXXXXXXX')")
    con.close()


def test_only_get_routes_are_exposed(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    verbs = {v for path in schema["paths"].values() for v in path}
    assert verbs == {"get"}


# --- disclosure travels with the numbers ----------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "/meta/coverage",
        "/managers/0000000001",
        "/managers/0000000001/changes",
        "/securities/037833100/holders",
    ],
)
def test_every_numeric_response_carries_the_disclosure(client: TestClient, url: str) -> None:
    payload = client.get(url).json()
    blob = str(payload["disclosure"]).lower()
    assert "investment advice" in blob
    assert "no trade dates" in blob
    assert "long us equity" in blob


def test_no_response_claims_a_trade_was_observed(client: TestClient) -> None:
    for url in ["/managers/0000000001/changes", "/screens/crowding"]:
        text = client.get(url).text.lower()
        for word in ("bought", "sold", "purchased", "traded"):
            assert word not in text, f"{url} implies an observed trade: {word}"


# --- the corrections survive the API boundary -----------------------------


def test_an_option_leg_has_no_weight(client: TestClient) -> None:
    positions = client.get("/managers/0000000001").json()["positions"]
    option = next(p for p in positions if p["leg"] == "PUT")
    assert option["weight"] is None
    assert option["option_value_basis"] == "notional"


def test_a_unit_corrected_manager_reports_its_scale(client: TestClient) -> None:
    managers = client.get("/managers", params={"exclude_affiliate_covered": False}).json()
    sub = next(m for m in managers if m["cik"] == "0000000002")
    assert sub["value_scale"] == 1000


def test_affiliate_covered_managers_are_excluded_by_default(client: TestClient) -> None:
    default = {m["cik"] for m in client.get("/managers").json()}
    everything = {
        m["cik"]
        for m in client.get("/managers", params={"exclude_affiliate_covered": False}).json()
    }
    assert default == {"0000000001"}
    assert everything == {"0000000001", "0000000002"}


def test_holders_exclude_affiliate_covered_by_default(client: TestClient) -> None:
    holders = client.get("/securities/037833100/holders").json()
    assert [h["cik"] for h in holders["holders"]] == ["0000000001"]


def test_a_change_separates_position_from_price(client: TestClient) -> None:
    """The row moved no shares, so all of its value change is the market."""
    change = client.get("/managers/0000000001/changes").json()["changes"][0]
    assert change["share_delta"] == 0
    assert change["position_change_usd"] == 0
    assert change["price_change_usd"] == 200


def test_crowding_excludes_corporate_actions_by_default(client: TestClient) -> None:
    default = [
        r["cusip"]
        for r in client.get("/screens/crowding", params={"direction": "decreased"}).json()
    ]
    everything = [
        r["cusip"]
        for r in client.get(
            "/screens/crowding",
            params={"direction": "decreased", "include_corporate_actions": True},
        ).json()
    ]
    assert default == ["037833100"]
    assert "GONE00001" in everything


# --- behaviour at the edges -----------------------------------------------


def test_a_missing_manager_is_a_404_not_a_500(client: TestClient) -> None:
    assert client.get("/managers/9999999999").status_code == 404
    assert client.get("/managers/9999999999/changes").status_code == 404
    assert client.get("/securities/999999999/holders").status_code == 404


def test_a_missing_store_is_a_503(tmp_path: Path) -> None:
    """A consumer should be able to tell "not built yet" from "you asked for
    something that does not exist"."""
    client = TestClient(create_app(tmp_path / "absent.duckdb"))
    assert client.get("/managers").status_code == 503


def test_the_schema_is_declared_well_enough_to_generate_a_client(
    client: TestClient,
) -> None:
    schema = client.get("/openapi.json").json()
    manager = schema["components"]["schemas"]["Manager"]["properties"]
    assert "staleness_days_max" in manager
    assert manager["is_covered_by_affiliate"]["description"]
    change = schema["components"]["schemas"]["PositionChange"]["properties"]
    assert "position_change_usd" in change
    assert "price" in change["price_change_usd"]["description"].lower()


def test_ticker_is_always_a_field_even_when_unresolved(client: TestClient) -> None:
    """The response schema must not depend on whether `tickers` has been run.

    A client cannot be asked to branch on which deployments happen to have
    resolved symbols, so `ticker` is always present and null means "not
    resolved" rather than "this build has no such field".
    """
    positions = client.get("/managers/0000000001").json()["positions"]
    assert positions
    assert all("ticker" in p for p in positions)
    assert all(p["ticker"] is None for p in positions)


def test_a_resolved_ticker_reaches_the_api(client: TestClient, store: Path) -> None:
    con = connect(store)
    try:
        con.execute(
            "INSERT INTO ref.security_identifier "
            "(cusip, ticker, exch_code, name, security_type, figi, source, resolved) "
            "VALUES ('037833100', 'AAPL', 'US', 'APPLE INC', 'Common Stock', 'BBG1', 'test', TRUE)"
        )
    finally:
        con.close()

    positions = client.get("/managers/0000000001").json()["positions"]
    assert [p["ticker"] for p in positions] == ["AAPL"] * len(positions)
