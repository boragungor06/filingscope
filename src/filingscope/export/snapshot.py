"""Write the store out as files a consumer can read without running anything."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb

from filingscope import __version__

#: Bumped when the shape of an exported file changes in a way a consumer would
#: have to react to. Carried in the manifest so a downstream build can fail loudly
#: on an unexpected version rather than silently mis-reading a renamed column.
SNAPSHOT_VERSION = 1

#: Repeated into every JSON payload. A consumer reading a single fund file must
#: not have to know to look elsewhere for the caveats that make the numbers
#: honest — see docs/INTEGRATION.md, "required UI elements".
DISCLOSURE = {
    "instrument": "SEC Form 13F",
    "covers": (
        "Long US equity positions only. No short positions, cash, leverage, bonds, "
        "FX, swaps, non-US listings, or private holdings. Roughly 30-60% of a "
        "typical hedge fund's actual risk."
    ),
    "timing": (
        "A quarter-end snapshot with no trade dates. A position could have been "
        "established on any day of the quarter, and one opened and closed inside a "
        "single quarter never appears at all."
    ),
    "change": (
        "Any change here is a difference between two filings, never an observed "
        "transaction. `position_change_usd` is the share-count change valued at the "
        "later price; `price_change_usd` is the shares already reported re-marked to "
        "a new price. They sum to the reported value change."
    ),
    "options": (
        "Option legs are separate rows and never enter an equity weight. Their "
        "reported value is inconsistently the option premium or the notional value "
        "of the underlying; `option_value_basis` says which, where it can be "
        "determined."
    ),
    "advice": "Nothing here is investment advice.",
}

TABLES = {
    "manager_period": "norm.manager_period",
    "position": "norm.position",
    "security": "norm.security",
    "position_delta": "mart.position_delta",
    "manager_change": "mart.manager_change",
    "crowding": "mart.crowding",
    "security_identifier": "ref.security_identifier",
}

#: Tables partitioned by period on export. `norm.security` and
#: `ref.security_identifier` are single masters spanning every period, so both
#: are written whole. `_exists` already skips a table that was never built, so
#: a store where ticker resolution never ran simply omits the file.
PERIOD_SCOPED = frozenset(TABLES) - {"security", "security_identifier"}


@dataclass
class ExportReport:
    root: Path
    period: date | None = None
    parquet_files: dict[str, int] = field(default_factory=dict)
    json_files: int = 0
    bytes_written: int = 0

    def summary(self) -> str:
        tables = ", ".join(f"{k} {v:,}" for k, v in sorted(self.parquet_files.items()))
        return (
            f"{self.root}: {tables}"
            + (f"; {self.json_files:,} manager JSON files" if self.json_files else "")
            + f"; {self.bytes_written / 1e6:,.1f} MB"
        )


def _exists(con: duckdb.DuckDBPyConnection, qualified: str) -> bool:
    schema, name = qualified.split(".", 1)
    row = con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
        [schema, name],
    ).fetchone()
    return bool(row and row[0])


def _size(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


def _count(con: duckdb.DuckDBPyConnection, table: str, cik: str, period: date) -> int:
    row = con.execute(
        f"SELECT count(*) FROM {table} WHERE cik = ? AND period = ?", [cik, period]
    ).fetchone()
    return int(row[0]) if row else 0


def export_parquet(
    con: duckdb.DuckDBPyConnection, root: Path, *, period: date | None = None
) -> ExportReport:
    """Write each table to Parquet, partitioned by period where that applies.

    DuckDB writes these directly, so nothing is materialised in Python and the
    export stays flat in memory regardless of how many rows a period holds.
    """
    report = ExportReport(root=root, period=period)
    root.mkdir(parents=True, exist_ok=True)

    for name, qualified in TABLES.items():
        if not _exists(con, qualified):
            continue
        scoped = name in PERIOD_SCOPED and period is not None
        target = root / f"{name}.parquet"
        where = "WHERE period = ?" if scoped else ""
        params = [period] if scoped else []
        con.execute(
            f"COPY (SELECT * FROM {qualified} {where}) TO '{target}' (FORMAT parquet)",
            params,
        )
        count = con.execute(f"SELECT count(*) FROM {qualified} {where}", params).fetchone()[0]
        report.parquet_files[name] = count
        report.bytes_written += _size(target)

    return report


def _ticker_join(con: duckdb.DuckDBPyConnection) -> str:
    """LEFT JOIN onto the identifier table, or a NULL stand-in when absent.

    Ticker resolution is opt-in, so the table may not exist. Standing in a NULL
    keeps the payload shape identical either way: consumers always see a
    `ticker` key, and its being null means "not resolved", never "no such field".
    """
    exists = con.execute(
        "SELECT count(*) FROM duckdb_tables() "
        "WHERE schema_name = 'ref' AND table_name = 'security_identifier'"
    ).fetchone()[0]
    if exists:
        return "LEFT JOIN ref.security_identifier i USING (cusip)"
    return "LEFT JOIN (SELECT NULL AS cusip, NULL AS ticker) i USING (cusip)"


def _rows(con: duckdb.DuckDBPyConnection, sql: str, params: list) -> list[dict]:
    cur = con.execute(sql, params)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def _jsonable(value):
    if isinstance(value, date | datetime):
        return value.isoformat()
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, int | float | str | bool) or value is None:
        return value
    return str(value)


#: Rows per manager in a JSON payload. These files are page payloads, not
#: archives: a fund page renders a table, and BlackRock's 5,606 positions in one
#: uncompressed file is 5 MB that a browser has to parse before painting
#: anything. The full counts travel alongside, so a page can honestly say it is
#: showing the top N of however many. Anyone who wants every row reads the
#: Parquet, which is what it is for.
JSON_ROW_LIMIT = 250


def export_json(
    con: duckdb.DuckDBPyConnection,
    root: Path,
    period: date,
    *,
    limit: int | None = None,
    rows_per_manager: int = JSON_ROW_LIMIT,
) -> ExportReport:
    """One JSON file per manager, plus an index. Each carries its own disclosure."""
    report = ExportReport(root=root, period=period)
    managers_dir = root / "managers"
    managers_dir.mkdir(parents=True, exist_ok=True)

    ciks = [
        r[0]
        for r in con.execute(
            "SELECT cik FROM norm.manager_period WHERE period = ? "
            "ORDER BY equity_value_usd DESC NULLS LAST" + (" LIMIT ?" if limit else ""),
            [period, limit] if limit else [period],
        ).fetchall()
    ]

    index = []
    has_deltas = _exists(con, "mart.position_delta")
    for cik in ciks:
        profile = _rows(
            con, "SELECT * FROM norm.manager_period WHERE cik = ? AND period = ?", [cik, period]
        )
        if not profile:
            continue
        payload = {
            "snapshot_version": SNAPSHOT_VERSION,
            "period": period.isoformat(),
            "manager": _jsonable(profile[0]),
            "positions": _jsonable(
                _rows(
                    con,
                    "SELECT p.*, i.ticker FROM norm.position p "
                    f"{_ticker_join(con)} "
                    "WHERE p.cik = ? AND p.period = ? "
                    "ORDER BY p.value_usd DESC LIMIT ?",
                    [cik, period, rows_per_manager],
                )
            ),
            "changes": _jsonable(
                _rows(
                    con,
                    "SELECT d.*, i.ticker FROM mart.position_delta d "
                    f"{_ticker_join(con)} "
                    "WHERE d.cik = ? AND d.period = ? "
                    "ORDER BY abs(coalesce(d.value_delta_usd, 0)) DESC LIMIT ?",
                    [cik, period, rows_per_manager],
                )
            )
            if has_deltas
            else [],
            # Counts of the whole set, so a page never implies the truncated list
            # is the entire book.
            "totals": {
                "positions": _count(con, "norm.position", cik, period),
                "changes": _count(con, "mart.position_delta", cik, period) if has_deltas else 0,
                "rows_per_manager": rows_per_manager,
            },
            "disclosure": DISCLOSURE,
        }
        target = managers_dir / f"{cik}.json"
        target.write_text(json.dumps(payload, separators=(",", ":")))
        report.json_files += 1
        report.bytes_written += _size(target)
        index.append(
            {
                "cik": cik,
                "name": profile[0].get("manager_name"),
                "equity_value_usd": _jsonable(profile[0].get("equity_value_usd")),
                "positions": profile[0].get("equity_position_count"),
                "covered_by_affiliate": profile[0].get("is_covered_by_affiliate"),
            }
        )

    index_file = root / "managers.json"
    index_file.write_text(
        json.dumps(
            {
                "snapshot_version": SNAPSHOT_VERSION,
                "period": period.isoformat(),
                "count": len(index),
                "managers": index,
                "disclosure": DISCLOSURE,
            },
            separators=(",", ":"),
        )
    )
    report.bytes_written += _size(index_file)
    return report


def manifest(con: duckdb.DuckDBPyConnection, root: Path, reports: list[ExportReport]) -> dict:
    """Describe the export, so a downstream build can verify what it received."""
    periods = [
        r[0].isoformat()
        for r in con.execute(
            "SELECT DISTINCT period FROM norm.manager_period ORDER BY period"
        ).fetchall()
    ]
    boundaries = (
        [
            {"prev_period": r[0].isoformat(), "period": r[1].isoformat()}
            for r in con.execute(
                "SELECT DISTINCT prev_period, period FROM mart.position_delta ORDER BY period"
            ).fetchall()
        ]
        if _exists(con, "mart.position_delta")
        else []
    )
    payload = {
        "snapshot_version": SNAPSHOT_VERSION,
        "filingscope_version": __version__,
        "built_at": datetime.now(UTC).isoformat(),
        "periods": periods,
        "delta_boundaries": boundaries,
        "tables": {k: v for r in reports for k, v in r.parquet_files.items()},
        "manager_json_files": sum(r.json_files for r in reports),
        "disclosure": DISCLOSURE,
    }
    (root / "manifest.json").write_text(json.dumps(payload, indent=2))
    return payload


def export_all(
    con: duckdb.DuckDBPyConnection,
    root: Path,
    *,
    period: date | None = None,
    json_managers: int | None = None,
) -> ExportReport:
    """Parquet tables, per-manager JSON, and a manifest describing both."""
    root = Path(root)
    reports = [export_parquet(con, root, period=period)]
    if period is not None and json_managers != 0:
        reports.append(export_json(con, root, period, limit=json_managers))
    manifest(con, root, reports)

    combined = ExportReport(root=root, period=period)
    for r in reports:
        combined.parquet_files.update(r.parquet_files)
        combined.json_files += r.json_files
        combined.bytes_written += r.bytes_written
    combined.bytes_written += _size(root / "manifest.json")
    return combined


def report_as_dict(report: ExportReport) -> dict:
    return asdict(report) | {"root": str(report.root)}
