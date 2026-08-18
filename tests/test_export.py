"""Static snapshots — the integration path that needs no running service.

The load-bearing property here is not that files appear, but that a consumer
reading only those files cannot lose the caveats that make the numbers honest.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import duckdb
import pytest

from filingscope.export import snapshot
from filingscope.export.snapshot import DISCLOSURE, SNAPSHOT_VERSION, export_all, export_json
from filingscope.store.db import connect_memory

PERIOD = date(2026, 3, 31)
PREV = date(2025, 12, 31)


@pytest.fixture
def con() -> duckdb.DuckDBPyConnection:
    c = connect_memory()
    from filingscope.derive import aggregates

    aggregates.ensure_tables(c)
    yield c
    c.close()


def _manager(con, cik: str, name: str, value: int = 1_000_000_000) -> None:
    con.execute(
        "INSERT INTO norm.manager_period (cik, period, manager_name, equity_value_usd, "
        "equity_position_count, staleness_days_min, staleness_days_max) "
        "VALUES (?, ?, ?, ?, 2, 45, 134)",
        [cik, PERIOD, name, value],
    )


def _position(con, cik: str, cusip: str, value: int, leg: str = "EQUITY") -> None:
    con.execute(
        "INSERT INTO norm.position (cik, period, cusip, leg, display_name, shares, "
        "value_usd, weight) VALUES (?, ?, ?, ?, ?, 1000, ?, 0.5)",
        [cik, PERIOD, cusip, leg, f"NAME {cusip}", value],
    )


def _delta(con, cik: str, cusip: str) -> None:
    con.execute(
        "INSERT INTO mart.position_delta (cik, period, prev_period, cusip, leg, "
        "classification, value_delta_usd) VALUES (?, ?, ?, ?, 'EQUITY', 'ADDED', 500)",
        [cik, PERIOD, PREV, cusip],
    )


@pytest.fixture
def populated(con: duckdb.DuckDBPyConnection) -> duckdb.DuckDBPyConnection:
    _manager(con, "0000000001", "Big Manager LP", 9_000_000_000)
    _manager(con, "0000000002", "Small Manager LP", 1_000_000_000)
    for i in range(4):
        _position(con, "0000000001", f"AAA00000{i}", 1000 - i)
        _delta(con, "0000000001", f"AAA00000{i}")
    _position(con, "0000000002", "BBB000001", 500)
    return con


# --- Parquet --------------------------------------------------------------


def test_parquet_is_written_for_every_table(populated, tmp_path: Path) -> None:
    report = export_all(populated, tmp_path, period=PERIOD)
    for name in ("manager_period", "position", "security", "position_delta", "crowding"):
        assert (tmp_path / f"{name}.parquet").exists(), name
    assert report.parquet_files["position"] == 5


def test_parquet_round_trips_through_duckdb(populated, tmp_path: Path) -> None:
    """The format has to be readable by something other than this codebase —
    that is the whole reason for choosing it."""
    export_all(populated, tmp_path, period=PERIOD)
    fresh = duckdb.connect(":memory:")
    rows = fresh.execute(
        f"SELECT cik, display_name, value_usd FROM read_parquet('{tmp_path}/position.parquet') "
        "ORDER BY value_usd DESC LIMIT 1"
    ).fetchall()
    assert rows == [("0000000001", "NAME AAA000000", 1000)]


def test_export_is_scoped_to_one_period(populated, tmp_path: Path) -> None:
    populated.execute(
        "INSERT INTO norm.manager_period (cik, period, manager_name) VALUES (?, ?, ?)",
        ["0000000003", PREV, "Earlier Only LP"],
    )
    export_all(populated, tmp_path, period=PERIOD)
    fresh = duckdb.connect(":memory:")
    periods = fresh.execute(
        f"SELECT DISTINCT period FROM read_parquet('{tmp_path}/manager_period.parquet')"
    ).fetchall()
    assert periods == [(PERIOD,)]


def test_a_missing_layer_3_does_not_break_the_export(con, tmp_path: Path) -> None:
    """mart is droppable by design, so an export must survive its absence."""
    _manager(con, "0000000001", "Only Layer 2 LP")
    con.execute("DROP TABLE mart.position_delta")
    report = export_all(con, tmp_path, period=PERIOD)
    assert "position_delta" not in report.parquet_files
    assert (tmp_path / "manager_period.parquet").exists()


# --- JSON -----------------------------------------------------------------


def test_every_manager_gets_a_file_and_an_index(populated, tmp_path: Path) -> None:
    export_all(populated, tmp_path, period=PERIOD)
    assert (tmp_path / "managers" / "0000000001.json").exists()
    index = json.loads((tmp_path / "managers.json").read_text())
    assert index["count"] == 2
    assert [m["cik"] for m in index["managers"]] == ["0000000001", "0000000002"]


def test_the_disclosure_travels_with_every_payload(populated, tmp_path: Path) -> None:
    """A consumer reading one fund file must not have to know to look elsewhere
    for the caveats. This is the reason the block is duplicated."""
    export_all(populated, tmp_path, period=PERIOD)

    for path in [tmp_path / "managers.json", tmp_path / "managers" / "0000000001.json"]:
        payload = json.loads(path.read_text())
        assert payload["disclosure"] == DISCLOSURE
        blob = json.dumps(payload["disclosure"]).lower()
        assert "investment advice" in blob
        assert "no trade dates" in blob
        assert "long us equity" in blob


def test_a_truncated_list_reports_the_full_count(populated, tmp_path: Path) -> None:
    """A page showing the top N must be able to say so. Without the totals it
    would present a truncated book as the whole book."""
    export_json(populated, tmp_path, PERIOD, rows_per_manager=2)
    payload = json.loads((tmp_path / "managers" / "0000000001.json").read_text())

    assert len(payload["positions"]) == 2
    assert payload["totals"]["positions"] == 4
    assert payload["totals"]["rows_per_manager"] == 2


def test_json_limit_selects_the_largest_managers(populated, tmp_path: Path) -> None:
    export_json(populated, tmp_path, PERIOD, limit=1)
    assert (tmp_path / "managers" / "0000000001.json").exists()
    assert not (tmp_path / "managers" / "0000000002.json").exists()


def test_dates_serialise_rather_than_crashing(populated, tmp_path: Path) -> None:
    export_all(populated, tmp_path, period=PERIOD)
    payload = json.loads((tmp_path / "managers" / "0000000001.json").read_text())
    assert payload["period"] == "2026-03-31"
    assert payload["changes"][0]["prev_period"] == "2025-12-31"


# --- manifest -------------------------------------------------------------


def test_the_manifest_describes_what_was_written(populated, tmp_path: Path) -> None:
    export_all(populated, tmp_path, period=PERIOD)
    m = json.loads((tmp_path / "manifest.json").read_text())

    assert m["snapshot_version"] == SNAPSHOT_VERSION
    assert m["periods"] == ["2026-03-31"]
    assert m["delta_boundaries"] == [{"prev_period": "2025-12-31", "period": "2026-03-31"}]
    assert m["tables"]["position"] == 5
    assert m["manager_json_files"] == 2
    assert m["disclosure"] == DISCLOSURE


def test_the_manifest_carries_a_version_a_consumer_can_gate_on(populated, tmp_path: Path) -> None:
    """A renamed column must be able to fail a downstream build loudly rather
    than being read as a missing value."""
    export_all(populated, tmp_path, period=PERIOD)
    m = json.loads((tmp_path / "manifest.json").read_text())
    assert isinstance(m["snapshot_version"], int)
    assert m["filingscope_version"]
