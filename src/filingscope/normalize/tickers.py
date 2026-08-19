"""`ref.security_identifier` -- CUSIP -> ticker, for search and display only.

A 13F names securities by CUSIP and nothing else, so without this table nobody
can look up "AAPL". That is the single largest usability gap in the raw data.

Three properties this table deliberately has:

* **A miss is a recorded answer.** A CUSIP that OpenFIGI does not know is
  written back with `resolved = FALSE`, not skipped. Otherwise every run retries
  the same dead identifiers forever and never reaches the resolvable tail.
* **Resolution is resumable.** The table *is* the cache, so an interrupted run
  costs nothing: the next one picks up where it stopped. At the anonymous rate
  ceiling a full pass takes over an hour, so this is not optional.
* **Most-held first.** Work is ordered by holder count, so a partial run is
  still a useful one -- the first 500 securities cover three quarters of all
  reported dollars.

`cusip` stays the join key everywhere. See `sources/openfigi.py` for why a
ticker is never allowed to become an identity.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

import duckdb

from filingscope.sources.openfigi import Identifier, OpenFigiClient

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS ref;

CREATE TABLE IF NOT EXISTS ref.security_identifier (
    cusip          VARCHAR NOT NULL,
    ticker         VARCHAR,          -- NULL when looked up and not found
    exch_code      VARCHAR,
    name           VARCHAR,          -- the vendor's name, NOT the filer's
    security_type  VARCHAR,
    figi           VARCHAR,
    source         VARCHAR NOT NULL,
    -- FALSE records a completed lookup that found nothing, which is why the
    -- column exists at all: `ticker IS NULL` alone cannot distinguish "no match"
    -- from "not tried yet", and the difference decides whether to retry.
    resolved       BOOLEAN NOT NULL,
    resolved_at    TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (cusip)
);
"""


def create_identifier_table(con: duckdb.DuckDBPyConnection) -> None:
    """Create `ref.security_identifier` if it is not already there."""
    con.execute(SCHEMA)


def _table_exists(con: duckdb.DuckDBPyConnection) -> bool:
    """Whether the table is there, without trying to create it.

    The read paths below must work on a read-only connection -- a reader
    inspecting coverage, or a process reading the store while another writes.
    Calling `create_identifier_table` from a read path raised on exactly that.
    """
    return bool(
        con.execute(
            "SELECT count(*) FROM duckdb_tables() "
            "WHERE schema_name = 'ref' AND table_name = 'security_identifier'"
        ).fetchone()[0]
    )


def ticker_join(con: duckdb.DuckDBPyConnection, alias: str = "i") -> str:
    """A LEFT JOIN onto `ref.security_identifier`, or a NULL stand-in for it.

    One implementation, because there were four -- in the CLI, the API, the
    exporter and the MCP server -- and they did not agree: three queried
    `duckdb_tables()` inline while the fourth used an `information_schema`
    helper, so two callers could reach opposite conclusions about the same
    store.

    The stand-in keeps the surrounding SQL and the response shape identical on a
    store where ticker resolution never ran: `ticker` is always a column, and
    null means "not resolved" rather than "this build has no such field". A
    client must not have to branch on which deployment it is talking to.
    """
    if _table_exists(con):
        return f"LEFT JOIN ref.security_identifier {alias} USING (cusip)"
    return f"LEFT JOIN (SELECT NULL AS cusip, NULL AS ticker) {alias} USING (cusip)"


def pending_cusips(
    con: duckdb.DuckDBPyConnection,
    *,
    limit: int | None = None,
    period: str | None = None,
    include_misses: bool = False,
) -> list[str]:
    """CUSIPs with no recorded lookup, most-widely-held first.

    `include_misses` re-queues identifiers previously recorded as unresolvable.
    Off by default: they are stable answers, and re-running them burns the rate
    ceiling that the unresolved tail needs.
    """
    exists = _table_exists(con)
    where = ["p.leg = 'EQUITY'"]
    params: list[object] = []
    if period:
        where.append("p.period = ?")
        params.append(period)
    if exists:
        if not include_misses:
            where.append("i.cusip IS NULL")
        else:
            where.append("(i.cusip IS NULL OR i.resolved = FALSE)")
    join = "LEFT JOIN ref.security_identifier i USING (cusip)" if exists else ""

    sql = f"""
        SELECT p.cusip
        FROM norm.position p
        {join}
        WHERE {" AND ".join(where)}
        GROUP BY p.cusip
        ORDER BY count(DISTINCT p.cik) DESC, p.cusip
    """
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [r[0] for r in con.execute(sql, params).fetchall()]


def record(
    con: duckdb.DuckDBPyConnection, identifiers: Sequence[Identifier], *, source: str = "openfigi"
) -> int:
    """Upsert resolved identifiers. Returns the number of rows written."""
    if not identifiers:
        return 0
    create_identifier_table(con)
    rows = [
        [i.cusip, i.ticker, i.exch_code, i.name, i.security_type, i.figi, source, i.resolved]
        for i in identifiers
    ]
    con.executemany(
        """
        INSERT INTO ref.security_identifier
            (cusip, ticker, exch_code, name, security_type, figi, source, resolved)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (cusip) DO UPDATE SET
            ticker = excluded.ticker, exch_code = excluded.exch_code,
            name = excluded.name, security_type = excluded.security_type,
            figi = excluded.figi, source = excluded.source,
            resolved = excluded.resolved, resolved_at = now()
        """,
        rows,
    )
    return len(rows)


def resolve(
    con: duckdb.DuckDBPyConnection,
    client: OpenFigiClient,
    cusips: Iterable[str],
    *,
    on_batch: object = None,
    checkpoint_every: int = 50,
) -> tuple[int, int]:
    """Resolve `cusips` and write them back. Returns (resolved, missed).

    Results are committed every `checkpoint_every` identifiers rather than at the
    end. A full pass runs for over an hour at the anonymous ceiling; losing all
    of it to one transient error would make the command unusable.
    """
    buffer: list[Identifier] = []
    resolved = missed = 0
    try:
        for identifier in client.resolve(cusips):
            buffer.append(identifier)
            if identifier.resolved:
                resolved += 1
            else:
                missed += 1
            if len(buffer) >= checkpoint_every:
                record(con, buffer)
                if callable(on_batch):
                    on_batch(resolved, missed)
                buffer = []
    finally:
        # `finally`, not the happy path only. An error raised mid-run otherwise
        # discards up to `checkpoint_every - 1` identifiers that were already
        # paid for, while the CLI prints "progress so far is saved" -- and the
        # next run re-queues and re-fetches every one of them.
        if buffer:
            record(con, buffer)
            if callable(on_batch):
                on_batch(resolved, missed)
    return resolved, missed


def coverage(con: duckdb.DuckDBPyConnection, *, period: str | None = None) -> dict[str, int]:
    """How much of the held universe currently carries a ticker."""
    if not _table_exists(con):
        row = con.execute(
            "SELECT count(DISTINCT cusip), count(*) FROM norm.position WHERE leg = 'EQUITY'"
            + (" AND period = ?" if period else ""),
            [period] if period else [],
        ).fetchone()
        return {
            "securities": row[0],
            "with_ticker": 0,
            "confirmed_missing": 0,
            "position_rows": row[1],
            "rows_with_ticker": 0,
        }
    where = "WHERE p.leg = 'EQUITY'" + (" AND p.period = ?" if period else "")
    params = [period] if period else []
    row = con.execute(
        f"""
        SELECT count(DISTINCT p.cusip),
               count(DISTINCT CASE WHEN i.ticker IS NOT NULL THEN p.cusip END),
               count(DISTINCT CASE WHEN i.resolved = FALSE THEN p.cusip END),
               count(*),
               count(CASE WHEN i.ticker IS NOT NULL THEN 1 END)
        FROM norm.position p
        LEFT JOIN ref.security_identifier i USING (cusip)
        {where}
        """,
        params,
    ).fetchone()
    return {
        "securities": row[0],
        "with_ticker": row[1],
        "confirmed_missing": row[2],
        "position_rows": row[3],
        "rows_with_ticker": row[4],
    }
