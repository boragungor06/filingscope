"""Command line interface.

Two ingest paths, deliberately kept separate because they answer different
questions:

    backfill   bulk quarterly datasets — the whole ~11,800-filer universe at once
    fetch      live EDGAR per CIK — the freshest view, and the only way to see
               filings made since the last bulk dataset was published

Both land in the same Layer 1 tables, so `build` does not care which produced a
row.

Layer 3 — `deltas`, `changes`, `screen` — shows differences between two
quarter-end snapshots. **No view here observes a transaction.** Form 13F carries
no trade dates, so a position whose reported size grew could have grown on any
day between the two quarter ends, and one opened and closed inside a single
quarter never appears at all. The vocabulary is "increased" and "decreased", and
every view that shows a change states the snapshot caveat and the real
disclosure lag in days from `norm.manager_period.staleness_days_min/max` (§16).
That text is a correctness feature, not decoration: `tests/test_cli.py` asserts
it is present so a silent regression cannot drop it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import duckdb
import typer

from filingscope.config import get_settings
from filingscope.derive import aggregates
from filingscope.derive import deltas as delta_layer
from filingscope.derive.deltas import FIRST_FILING_FLAG
from filingscope.export import export_all
from filingscope.normalize import tickers as ticker_layer
from filingscope.normalize.pipeline import build as build_norm
from filingscope.normalize.splits import default_hold_band_pct
from filingscope.sources import bulk_13f
from filingscope.sources.live_edgar import fetch_filing, iter_filings, pad_cik
from filingscope.sources.openfigi import OpenFigiClient, OpenFigiError
from filingscope.sources.sec_client import SecClient, SecClientError
from filingscope.store.db import connect, rebuild_derived
from filingscope.store.staging import stage_filing

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="SEC EDGAR institutional holdings engine. Not investment advice.",
)

# ---------------------------------------------------------------------------
# Disclosure. Every view that shows a change prints all of this.
# ---------------------------------------------------------------------------

SNAPSHOT_DISCLOSURE = (
    "A 13F is a quarter-end snapshot and carries no trade dates. Every change below is a\n"
    "difference between two filings, not an observed trade: the position could have moved on\n"
    "any day between the two quarter ends, and one opened and closed inside a single quarter\n"
    "never appears at all."
)

PRICE_DISCLOSURE = (
    "A reported value change is two separate things summed together, and the columns keep\n"
    "them apart: 'position $' is the share-count change valued at the later price, and\n"
    "'price $' is the shares already reported re-marked from the earlier price to the later\n"
    "one. They sum exactly to the reported value change. Rows are ordered by 'position $',\n"
    "because ordering on the sum ranks a quarter by market movement rather than by how the\n"
    "reported book differs. A HELD row shows no share-count change at all."
)

OPTION_DISCLOSURE = (
    "Option legs are kept out of the equity book: an option row's value is inconsistently\n"
    "premium or notional, so its value change is not comparable with an equity one."
)

SCOPE_DISCLOSURE = (
    "Long US equity only: no shorts, cash, leverage, bonds, or non-US listings. "
    "Not investment advice."
)

#: The signed value change for one delta row, taken verbatim from
#: `derive.aggregates` so a number this CLI prints cannot disagree with the same
#: number in `mart.manager_change`. A NEW row has no earlier value and an EXITED
#: row has no later one, so ordering on `value_delta_usd` as filed would sink
#: every position that entered or left the book to the bottom of the list.
_VALUE_CHANGE_SQL = aggregates._VALUE_CHANGE

#: A reported value change is two different things added together, and only one of
#: them is a decision:
#:
#:     value change  =  share change x later price  +  shares held x price move
#:                      ------------------------       ------------------------
#:                      the reported book differs      the market re-marked it
#:
#: The identity is exact — verified residual 0.0 across all 2,741,561 rows of the
#: 2026Q1 boundary. Ranking on the sum ranks a quarter by price, because price
#: dominates: Berkshire's largest reported change is American Express at -$10.2bn
#: across a share count that did not move, and four of its top eight rows show no
#: share-count change at all. Across the boundary, 378,666 rows carry $0.40tn of
#: pure re-marking. Ordering on the first term instead surfaces the positions whose
#: reported size actually differs, and leaves re-marking in its own labelled column.
_POSITION_CHANGE_SQL = aggregates._POSITION_CHANGE_TMPL.format(p="d.")


#: Shown under every holder list. A 13F holder count is not a holder count: it
#: counts *filers of 13F*, which excludes anyone below the $100m threshold, any
#: non-US manager, and every holder whose stake is not long US equity. Presenting
#: it as "who owns this" is the single easiest way to mislead with this data.
_HOLDER_CAVEAT = (
    "Counts 13F filers only: managers over the $100m threshold reporting long US "
    "equity. Not a register of ownership — no shorts, no non-US or sub-threshold "
    "holders, and affiliate-covered filers are deduplicated (§8.3)."
)


def _parse_date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise typer.BadParameter(f"expected YYYY-MM-DD, got {value!r}") from exc


def _db(path: Path | None) -> Path:
    return path or get_settings().db_path


def _open_reader(path: Path) -> duckdb.DuckDBPyConnection:
    """Open the store read-only, or fail with a sentence instead of a traceback."""
    if not path.exists():
        typer.echo(f"no store at {path}", err=True)
        raise typer.Exit(1)
    return connect(path, read_only=True)


def _has_table(con: duckdb.DuckDBPyConnection, schema: str, name: str) -> bool:
    """Layer 3 is droppable, so every reader has to cope with it not being there."""
    row = con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
        [schema, name],
    ).fetchone()
    return bool(row and row[0])


def _ticker_join(con: duckdb.DuckDBPyConnection, alias: str = "i") -> str:
    """A LEFT JOIN onto `ref.security_identifier`, or a NULL stand-in for it.

    Ticker resolution is an opt-in command, so any store predating it -- or one
    where it was simply never run -- has no such table, and a bare LEFT JOIN
    raises a CatalogException on a query that has nothing to do with tickers.
    Standing in a NULL keeps the surrounding SQL identical and renders exactly
    like a store whose lookups all missed.
    """
    if _has_table(con, "ref", "security_identifier"):
        return f"LEFT JOIN ref.security_identifier {alias} USING (cusip)"
    return f"LEFT JOIN (SELECT NULL AS cusip, NULL AS ticker) {alias} USING (cusip)"


def _staleness(
    con: duckdb.DuckDBPyConnection, period: date, cik: str | None = None
) -> tuple[int | None, int | None]:
    """The §16 disclosure lag, straight from `norm.manager_period`.

    Never estimated and never a constant: the statutory window is 45 days after
    the quarter end, but a manager who files on the last permitted day for a
    position established on the first day of the quarter is 134 days stale, and
    the only honest source for which it was is the manager-quarter row itself.
    """
    if not _has_table(con, "norm", "manager_period"):
        return (None, None)
    sql = (
        "SELECT min(staleness_days_min), max(staleness_days_max) "
        "FROM norm.manager_period WHERE period = ?"
    )
    params: list[object] = [period]
    if cik is not None:
        sql += " AND cik = ?"
        params.append(cik)
    row = con.execute(sql, params).fetchone()
    return (row[0], row[1]) if row else (None, None)


def _population_staleness(
    con: duckdb.DuckDBPyConnection, period: date
) -> tuple[int | None, int | None, int | None, int | None]:
    """Typical and extreme disclosure lag across a whole period.

    `min(min)..max(max)` describes two outliers, not a population: on 2026Q1 it
    reads 0-148 days, where the 0 is a single filer who filed on the quarter end
    and the median manager sits at 41-130. Quoting the extremes as though they
    were the range makes the data look both fresher and staler than it is.
    """
    if not _has_table(con, "norm", "manager_period"):
        return (None, None, None, None)
    row = con.execute(
        "SELECT median(staleness_days_min), median(staleness_days_max), "
        "min(staleness_days_min), max(staleness_days_max) "
        "FROM norm.manager_period WHERE period = ? AND staleness_days_min IS NOT NULL",
        [period],
    ).fetchone()
    if not row or row[0] is None:
        return (None, None, None, None)
    return (round(row[0]), round(row[1]), row[2], row[3])


def _population_staleness_line(
    con: duckdb.DuckDBPyConnection, period: date, *, subject: str
) -> str:
    lo, hi, floor, ceiling = _population_staleness(con, period)
    if lo is None:
        return (
            f"{subject} carry no staleness in norm.manager_period, so the real disclosure "
            "lag is unknown."
        )
    span = (
        ""
        if (lo, hi) == (floor, ceiling)
        else (f"; the full span across all filers is {floor}-{ceiling}")
    )
    return (
        f"{subject} were typically disclosed {lo}-{hi} days after the quarter they "
        f"describe (median of norm.manager_period.staleness_days_min/max{span})."
    )


def _staleness_line(lo: int | None, hi: int | None, *, subject: str) -> str:
    if lo is None or hi is None:
        return (
            f"{subject} carry no staleness in norm.manager_period, so the real disclosure "
            "lag is unknown."
        )
    return (
        f"{subject} were disclosed {lo}-{hi} days after the quarter they describe "
        "(norm.manager_period.staleness_days_min/max)."
    )


def _echo_disclosure(
    lo: int | None,
    hi: int | None,
    *,
    subject: str,
    options: bool = False,
    price: bool = False,
    subject_is_sentence: bool = False,
) -> None:
    typer.echo("")
    typer.echo(SNAPSHOT_DISCLOSURE)
    if price:
        typer.echo(PRICE_DISCLOSURE)
    # A population-wide view passes a finished sentence, because summarising a
    # cohort's lag needs a median rather than two outliers.
    typer.echo(subject if subject_is_sentence else _staleness_line(lo, hi, subject=subject))
    if options:
        typer.echo(OPTION_DISCLOSURE)
    typer.echo(SCOPE_DISCLOSURE)


def _latest(con: duckdb.DuckDBPyConnection, sql: str, params: list[object]) -> date | None:
    row = con.execute(sql, params).fetchone()
    return row[0] if row and row[0] is not None else None


def _signed_shares(value: int | None) -> str:
    return "n/a" if value is None else f"{value:+,}"


def _usd_cell(value: int | None) -> str:
    """A signed dollar amount as one right-alignable token, or an honest `n/a`."""
    return "n/a" if value is None else f"${int(value):+,}"


def _confidence(value: float | None) -> str:
    """How sure the §8.5/§8.6 correction that rewrote this row actually is.

    Neither detector is certain, and `docs/KNOWN-ISSUES.md` records two real
    successions accepted at ~0.67 that are provably wrong. A row silently
    rewritten by a marginal call must not read with the same authority as one
    rewritten by an unambiguous 10-for-1, so the number travels with the note.
    """
    if value is None:
        return ", confidence not recorded"
    return f", confidence {value:.2f}"


def _pct_points(value: float | None) -> str:
    """`share_delta_pct` is already in percentage points (-100.0 == gone)."""
    return "" if value is None else f" ({value:+.1f}%)"


def _weight_change(value: float | None) -> str:
    """`weight` is a fraction of the equity book; show its change in points."""
    return "n/a" if value is None else f"{value * 100:+.2f}pp"


# ---------------------------------------------------------------------------


@app.command()
def datasets(
    limit: Annotated[int, typer.Option(help="How many of the most recent to show.")] = 12,
) -> None:
    """List the bulk 13F datasets the SEC currently publishes.

    Their slugs are not stable — the SEC has used both `2023q1` and
    `01mar2026-31may2026` forms — so they are discovered, never hardcoded.
    """
    with SecClient() as client:
        found = bulk_13f.discover_datasets(client)

    typer.echo(f"{len(found)} dataset(s) published\n")
    for dataset in list(found)[:limit]:
        start, end = bulk_13f.parse_slug(dataset.slug)
        window = f"{start} .. {end}" if start and end else "unknown window"
        typer.echo(f"  {dataset.slug:24s}  filings received {window}")
    typer.echo(
        "\nNote: these are keyed by FILING window, not period. One window holds mostly "
        "one quarter plus a tail of late filings and amendments for older ones."
    )


@app.command()
def backfill(
    period: Annotated[
        list[str] | None,
        typer.Option("--period", help="Quarter end to backfill, YYYY-MM-DD. Repeatable."),
    ] = None,
    slug: Annotated[
        list[str] | None,
        typer.Option("--slug", help="Bulk dataset slug to ingest directly. Repeatable."),
    ] = None,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
    only_missing: Annotated[
        bool, typer.Option(help="Leave accessions already staged alone.")
    ] = False,
    refresh: Annotated[
        bool,
        typer.Option(
            help="Re-read the SEC dataset listing and re-download the ZIP instead "
            "of serving both from the Layer 0 archive. Required to pick up a newly "
            "published quarter, or amendments added to a quarter already loaded."
        ),
    ] = False,
) -> None:
    """Download and ingest bulk quarterly datasets into Layer 1.

    Downloads are archived in Layer 0 and extraction skips files already present,
    so re-running is cheap.

    That archive is also why `--refresh` exists. Layer 0 is keyed on URL and never
    re-fetches, which is what makes rebuilds free -- but the dataset listing is a
    URL too. Without `--refresh` a second run consults the listing as it looked on
    the first run, so a quarter published since then is invisible, and a quarter
    already loaded never picks up the amendments the SEC folds in for months
    afterwards. Scheduled refreshes want `--refresh`; rebuilds do not.
    """
    if not period and not slug:
        raise typer.BadParameter("give at least one --period or --slug")

    con = connect(_db(db))
    try:
        with SecClient() as client:
            slugs: list[str] = list(slug or [])
            if period:
                available = bulk_13f.discover_datasets(client, force=refresh)
                for value in period:
                    wanted = _parse_date(value)
                    matches = bulk_13f.datasets_for_period(available, wanted)
                    if not matches:
                        typer.echo(f"no dataset covers period {wanted}", err=True)
                    slugs.extend(d.slug for d in matches)

            for name in dict.fromkeys(slugs):
                typer.echo(f"downloading {name} ...")
                # `reextract` rides with `refetch`: extraction skips a member whose
                # size already matches, so new bytes with an unchanged member size
                # would otherwise be silently ignored.
                extracted = bulk_13f.download_dataset(
                    client, name, refetch=refresh, reextract=refresh
                )
                result = bulk_13f.ingest_dataset(con, extracted, only_missing=only_missing)
                typer.echo(f"  {result}")
                for note in result.notes:
                    typer.echo(f"  note: {note}")
    finally:
        con.close()


@app.command()
def fetch(
    cik: Annotated[list[str], typer.Argument(help="One or more CIKs.")],
    since: Annotated[
        str | None, typer.Option(help="Only filings on/after this date, YYYY-MM-DD.")
    ] = None,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
    refresh: Annotated[
        bool,
        typer.Option(
            help="Re-read the EDGAR index rather than the Layer 0 archive. "
            "Required to see filings and amendments published since the last run."
        ),
    ] = False,
) -> None:
    """Fetch a manager's 13F filings from live EDGAR into Layer 1."""
    cutoff = _parse_date(since) if since else None
    con = connect(_db(db))
    try:
        with SecClient() as client:
            for raw in cik:
                padded = pad_cik(raw)
                staged = 0
                for ref in iter_filings(client, padded, since=cutoff, force=refresh):
                    try:
                        parsed = fetch_filing(client, ref)
                    except SecClientError as exc:
                        typer.echo(f"  {ref.accession}: {exc}", err=True)
                        continue
                    check = stage_filing(con, parsed, filed_at=ref.filed_at)
                    staged += 1
                    flag = "" if check.ok else "  [CHECKSUM MISMATCH]"
                    typer.echo(
                        f"  {ref.accession} {ref.form:9s} {ref.period} "
                        f"rows={check.rows_parsed:5,}{flag}"
                    )
                    for warning in check.warnings:
                        typer.echo(f"      warn: {warning}")
                typer.echo(f"{padded}: staged {staged} filing(s)")
    finally:
        con.close()


@app.command()
def tickers(
    limit: Annotated[
        int | None, typer.Option(help="Stop after this many lookups. Default: all pending.")
    ] = None,
    period: Annotated[
        str | None, typer.Option(help="Only securities held in this quarter, YYYY-MM-DD.")
    ] = None,
    retry_missing: Annotated[
        bool, typer.Option(help="Also re-try CUSIPs previously recorded as unresolvable.")
    ] = False,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
) -> None:
    """Resolve CUSIP -> ticker so securities can be searched by symbol.

    A 13F names securities by CUSIP only, so nothing here can be looked up as
    "AAPL" until this has run. Identifiers come from OpenFIGI; no holdings data
    leaves or enters through it. See `sources/openfigi.py`.

    Resumable and safe to interrupt -- results are checkpointed as they arrive,
    and re-running continues rather than restarting. Anonymously this is paced at
    10 CUSIPs per request and 20 requests a minute, so a full pass over a loaded
    quarter runs about two hours; an API key takes the same work to roughly a
    minute. Work is ordered most-widely-held first, so stopping early still
    leaves the names anyone would search for covered.
    """
    con = connect(_db(db))
    try:
        pending = ticker_layer.pending_cusips(
            con, limit=limit, period=period, include_misses=retry_missing
        )
        if not pending:
            typer.echo("nothing pending; every held CUSIP has a recorded lookup")
            raise typer.Exit()

        with OpenFigiClient() as client:
            requests = -(-len(pending) // client.batch_size)  # ceil
            minutes = requests / (client.requests_per_sec * 60)
            typer.echo(
                f"resolving {len(pending):,} CUSIP(s) at {client.batch_size}/request"
                f"{'' if client.api_key else ' (no API key)'} — about {minutes:.0f} min"
            )
            try:

                def progress(found_so_far: int, missed_so_far: int) -> None:
                    done = found_so_far + missed_so_far
                    typer.echo(f"  {done:>6,}/{len(pending):,}  {found_so_far:,} named")

                found, missed = ticker_layer.resolve(con, client, pending, on_batch=progress)
            except OpenFigiError as exc:
                typer.echo(f"stopped: {exc}", err=True)
                typer.echo("progress so far is saved; re-run to continue.", err=True)
                raise typer.Exit(code=1) from exc

        typer.echo(f"resolved {found:,}, no match {missed:,}")
        cov = ticker_layer.coverage(con, period=period)
        if cov["securities"]:
            typer.echo(
                f"coverage: {cov['with_ticker']:,}/{cov['securities']:,} securities "
                f"({cov['with_ticker'] / cov['securities'] * 100:.1f}%), "
                f"{cov['rows_with_ticker']:,}/{cov['position_rows']:,} position rows "
                f"({cov['rows_with_ticker'] / cov['position_rows'] * 100:.1f}%)"
            )
    finally:
        con.close()


@app.command()
def build(
    period: Annotated[
        list[str] | None,
        typer.Option("--period", help="Quarter end to build, YYYY-MM-DD. Default: all staged."),
    ] = None,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
    rebuild: Annotated[
        bool, typer.Option(help="Drop Layers 2 and 3 first and recompute from scratch.")
    ] = False,
) -> None:
    """Apply the correctness rules and build Layer 2 from Layer 1.

    Safe to re-run: this is a routine operation, not a migration. Layer 0 and
    Layer 1 are never touched.
    """
    con = connect(_db(db))
    try:
        if rebuild:
            rebuild_derived(con)
            typer.echo("dropped norm.* and mart.*")
        periods = [_parse_date(p) for p in period] if period else None
        report = build_norm(con, periods=periods)
        typer.echo(report.summary())
    finally:
        con.close()


@app.command()
def export(
    out: Annotated[Path, typer.Option(help="Directory to write the snapshot into.")] = Path("dist"),
    period: Annotated[
        str | None,
        typer.Option(help="Quarter end to export, YYYY-MM-DD. Default: the latest built."),
    ] = None,
    json_managers: Annotated[
        int | None,
        typer.Option(
            help="How many managers get a JSON page payload, largest first. "
            "0 writes none; omit for all."
        ),
    ] = None,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
) -> None:
    """Write the store out as Parquet tables and per-manager JSON.

    This is the integration path that needs no server: a site reads these files
    at build time. Parquet holds every row and is readable by DuckDB, pandas,
    polars and any warehouse; the JSON files are page payloads, truncated to a
    few hundred rows each with the full counts alongside.
    """
    con = _open_reader(_db(db))
    try:
        chosen = (
            _parse_date(period)
            if period
            else _latest(con, "SELECT max(period) FROM norm.manager_period", [])
        )
        if chosen is None:
            typer.echo("nothing built to export", err=True)
            raise typer.Exit(1)
        report = export_all(con, out, period=chosen, json_managers=json_managers)
    finally:
        con.close()

    typer.echo(report.summary())
    typer.echo(
        "\nEvery JSON payload carries its own disclosure block: the coverage caveat, the\n"
        "snapshot timing, and the option-value warning travel with the data rather than\n"
        "living only in the docs. See docs/INTEGRATION.md."
    )


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Bind address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port.")] = 8000,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
) -> None:
    """Serve the read-only JSON API.

    The store is opened read-only, so no route can write even by mistake, and
    DuckDB's single-writer/many-reader model means a nightly rebuild can run
    against the same file while this keeps serving.

    The schema is at /openapi.json; a consumer can generate a typed client with
    `npx openapi-typescript http://HOST:PORT/openapi.json -o filingscope.d.ts`.
    """
    import uvicorn

    from filingscope.api.app import create_app

    path = _db(db)
    if not path.exists():
        typer.echo(f"no store at {path} — run `filingscope backfill` and `build` first", err=True)
        raise typer.Exit(1)
    typer.echo(f"serving {path} read-only at http://{host}:{port}  (schema: /openapi.json)")
    uvicorn.run(create_app(path), host=host, port=port, log_level="info")


@app.command()
def mcp(
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
) -> None:
    """Run the MCP server on stdio, so an agent can query the store directly.

    Needs the `mcp` extra: `uv sync --extra mcp`. Point a client at
    `uv run filingscope mcp`, or at the `filingscope-mcp` entry point.
    """
    import os

    from filingscope.mcp_server import main as run_mcp

    path = _db(db)
    if not path.exists():
        typer.echo(f"no store at {path} — run `filingscope backfill` and `build` first", err=True)
        raise typer.Exit(1)
    os.environ["FILINGSCOPE_DB"] = str(path)
    run_mcp()


@app.command()
def status(db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None) -> None:
    """Summarise what is in the store, including which boundaries have Layer 3."""
    path = _db(db)
    if not path.exists():
        typer.echo(f"no store at {path}")
        raise typer.Exit(1)

    con = connect(path, read_only=True)
    try:
        typer.echo(f"store: {path}  ({path.stat().st_size / 1e6:,.0f} MB)\n")
        rows = con.execute(
            """
            SELECT f.period_of_report AS period,
                   count(*) AS filings,
                   count(*) FILTER (WHERE f.submission_type LIKE '13F-NT%') AS notices,
                   count(*) FILTER (WHERE f.is_amendment) AS amendments
            FROM staging.filing f
            WHERE f.period_of_report IS NOT NULL
            GROUP BY 1 ORDER BY 1 DESC LIMIT 24
            """
        ).fetchall()
        typer.echo(
            f"{'period':12s} {'filings':>9s} {'notices':>9s} {'amend':>7s} {'built':>9s}"
            f"  {'deltas':>11s} {'mgr-chg':>9s} {'crowding':>9s}  {'differenced from':<16s}"
        )
        for period, filings, notices, amendments in rows:
            built = con.execute(
                "SELECT count(*) FROM norm.manager_period WHERE period = ?", [period]
            ).fetchone()[0]
            layer3 = _layer3_status(con, period)
            typer.echo(
                f"{str(period):12s} {filings:>9,} {notices:>9,} {amendments:>7,} {built:>9,}"
                f"  {layer3.deltas:>11,} {layer3.managers:>9,} {layer3.crowding:>9,}"
                f"  {layer3.boundary}"
            )
        typer.echo(
            "\nA period with 0 deltas has no Layer 3: run `filingscope deltas --period <date>`.\n"
            "'differenced from' is the earlier snapshot the deltas were actually built across —\n"
            "adjacent in what is built, not in the calendar, so a gap in the store makes a\n"
            "multi-quarter boundary and this column is the only place that shows it. Deltas are\n"
            "differences between two filings, never an observed trade. Not investment advice."
        )
    finally:
        con.close()


@dataclass(frozen=True, slots=True)
class _Layer3Status:
    """What Layer 3 holds for one period, for the `status` table."""

    deltas: int
    managers: int
    crowding: int
    boundary: str


def _layer3_status(con: duckdb.DuckDBPyConnection, period: date) -> _Layer3Status:
    if not _has_table(con, "mart", "position_delta"):
        return _Layer3Status(0, 0, 0, "-")
    row = con.execute(
        "SELECT count(*), max(prev_period) FROM mart.position_delta WHERE period = ?",
        [period],
    ).fetchone()
    deltas, prev = (int(row[0]), row[1]) if row else (0, None)
    managers = _table_count(con, "mart.manager_change", period)
    crowding = _table_count(con, "mart.crowding", period)
    return _Layer3Status(deltas, managers, crowding, str(prev) if prev else "-")


def _table_count(con: duckdb.DuckDBPyConnection, table: str, period: date) -> int:
    schema, name = table.split(".")
    if not _has_table(con, schema, name):
        return 0
    row = con.execute(f"SELECT count(*) FROM {table} WHERE period = ?", [period]).fetchone()
    return int(row[0]) if row else 0


@app.command()
def manager(
    cik: Annotated[str, typer.Argument(help="Manager CIK.")],
    period: Annotated[str | None, typer.Option(help="Quarter end, YYYY-MM-DD.")] = None,
    top: Annotated[int, typer.Option(help="How many positions to show.")] = 15,
    options: Annotated[bool, typer.Option(help="Include option legs.")] = False,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
) -> None:
    """Print a manager's portfolio, with the disclosure a 13F actually warrants."""
    con = _open_reader(_db(db))
    try:
        padded = pad_cik(cik)
        row = con.execute(
            """
            SELECT period, manager_name, equity_value_usd, option_value_usd,
                   equity_position_count, option_position_count, filed_at,
                   staleness_days_min, staleness_days_max, value_scale,
                   is_covered_by_affiliate, is_confidential_omitted, quality_flags
            FROM norm.manager_period
            WHERE cik = ? AND (? IS NULL OR period = ?)
            ORDER BY period DESC LIMIT 1
            """,
            [padded, period, _parse_date(period) if period else None],
        ).fetchone()
        if row is None:
            typer.echo(f"nothing built for CIK {padded}")
            raise typer.Exit(1)

        (
            found_period,
            name,
            equity,
            option_value,
            equity_n,
            option_n,
            filed_at,
            stale_min,
            stale_max,
            scale,
            covered,
            confidential,
            flags,
        ) = row

        typer.echo(f"\n{name}   CIK {padded}")
        typer.echo(f"quarter ending {found_period}   filed {filed_at}")
        typer.echo(f"long US equity: ${equity:,}  across {equity_n:,} positions")
        if option_n:
            typer.echo(
                f"option legs:    ${option_value:,}  across {option_n:,} "
                "(value is inconsistently premium or notional — not comparable)"
            )
        if scale != 1:
            typer.echo("NOTE: values were reported in thousands and have been corrected")
        if covered:
            typer.echo("NOTE: these holdings are also reported inside an affiliate's filing")
        if confidential:
            typer.echo("WARNING: this filing withholds positions under confidential treatment")
        for flag in flags or []:
            typer.echo(f"  flag: {flag}")

        typer.echo(_deltas_available_line(con, padded, found_period))

        # Routed through _staleness_line so an absent lag reads "unknown" rather
        # than the literal "Disclosed None-None days after the fact."
        typer.echo("")
        typer.echo(_staleness_line(stale_min, stale_max, subject="This manager's filings"))
        typer.echo(SCOPE_DISCLOSURE)
        typer.echo("")

        leg_filter = "" if options else "AND leg = 'EQUITY'"
        typer.echo(f"{'ticker':<7s} {'security':40s} {'weight':>8s} {'value':>16s} {'shares':>14s}")
        for pos in con.execute(
            f"""
            SELECT p.display_name, p.title_of_class, p.weight, p.value_usd, p.shares, p.leg,
                   i.ticker
            FROM norm.position p
            {_ticker_join(con)}
            WHERE p.cik = ? AND p.period = ? {leg_filter}
            ORDER BY p.value_usd DESC LIMIT ?
            """,
            [padded, found_period, top],
        ).fetchall():
            # A blank ticker column is the honest rendering of an unresolved or
            # unresolvable CUSIP. It is never filled from a foreign listing --
            # see `sources/openfigi.py` for why that is worse than blank.
            ticker = pos[6] or ""
            label = f"{pos[0] or '?'}"[:36]
            if pos[5] != "EQUITY":
                label = f"{label} [{pos[5]}]"
            weight = f"{pos[2]:.2%}" if pos[2] is not None else "n/a"
            typer.echo(f"{ticker:<7s} {label:40s} {weight:>8s} ${pos[3]:>15,} {pos[4]:>14,}")
    finally:
        con.close()


def _deltas_available_line(con: duckdb.DuckDBPyConnection, cik: str, period: date) -> str:
    """Whether a change can be stated for this manager-quarter at all.

    An absent Layer 3 and an empty one are different answers and are worded
    differently: a portfolio page that quietly shows no changes is
    indistinguishable from one whose manager did not move, which is exactly the
    "absence you cannot interpret" this codebase keeps refusing to ship.
    """
    hint = f"Build it with `filingscope deltas --period {period}`."
    if not _has_table(con, "mart", "position_delta"):
        return f"Layer 3: not present in this store, so no change can be stated. {hint}"
    row = con.execute(
        "SELECT count(*), max(prev_period), "
        "       count(*) FILTER (WHERE is_split_corrupted), "
        "       count(*) FILTER (WHERE is_identity_change) "
        "FROM mart.position_delta WHERE cik = ? AND period = ?",
        [cik, period],
    ).fetchone()
    if row is None or not row[0]:
        return f"Layer 3: no deltas built for this quarter, so nothing here states a change. {hint}"

    count, prev, corrupted, identity = int(row[0]), row[1], int(row[2]), int(row[3])
    parts = [
        f"Layer 3: {count:,} position delta(s) available, differenced against the "
        f"{prev} snapshot — see `filingscope changes {cik} --period {period}`.",
        "A delta is a difference between two filings, not an observed trade.",
    ]
    if corrupted:
        parts.append(
            f"{corrupted:,} position(s) would have been classified differently without the "
            "§8.6 split adjustment."
        )
    if identity:
        parts.append(
            f"{identity:,} position(s) changed CUSIP between the two filings and were "
            "matched through the §8.5 succession rather than read as an exit plus a "
            "new position."
        )
    return "\n  ".join(parts)


# ---------------------------------------------------------------------------
# Layer 3
# ---------------------------------------------------------------------------


@app.command()
def holders(
    symbol: Annotated[str, typer.Argument(help="Ticker (AAPL) or 9-character CUSIP.")],
    period: Annotated[str | None, typer.Option(help="Quarter end. Default: latest built.")] = None,
    top: Annotated[int, typer.Option(help="Rows to show.")] = 25,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
) -> None:
    """Who reported holding a security, and how that changed.

    Accepts a ticker only if `filingscope tickers` has resolved it; CUSIP always
    works, because CUSIP is what a 13F actually contains. A ticker that resolves
    to nothing is reported as unresolved rather than guessed at.
    """
    con = _open_reader(_db(db))
    try:
        raw = symbol.strip().upper()
        # Ticker resolution is opt-in and may never have been run, so every path
        # below has to work on a store where the table simply is not there.
        has_tickers = _has_table(con, "ref", "security_identifier")
        looks_like_cusip = len(raw) == 9 and not raw.isalpha()
        if looks_like_cusip:
            cusips = [raw]
        else:
            cusips = (
                [
                    r[0]
                    for r in con.execute(
                        "SELECT cusip FROM ref.security_identifier WHERE upper(ticker) = ?", [raw]
                    ).fetchall()
                ]
                if has_tickers
                else []
            )
            if not cusips:
                typer.echo(f"no CUSIP is mapped to ticker {raw}.", err=True)
                typer.echo(
                    "Either `filingscope tickers` has not resolved it yet, or the security "
                    "has no US composite listing in OpenFIGI. Searching by CUSIP always works.",
                    err=True,
                )
                raise typer.Exit(code=1)

        found_period = (
            _parse_date(period)
            if period
            else _latest(con, "SELECT max(period) FROM norm.position", [])
        )
        if found_period is None:
            typer.echo("no built period in this store; run `build` first.", err=True)
            raise typer.Exit(code=1)

        # Layer 3 is droppable (`rebuild_derived` drops mart.*), so the change
        # column has to cope with it being absent. Every sibling command guards
        # this; without it `holders` dies on a raw CatalogException instead of
        # naming the command that fixes it.
        has_deltas = _has_table(con, "mart", "position_delta")

        marks = ", ".join("?" for _ in cusips)
        ticker_join = _ticker_join(con)
        delta_join = (
            "LEFT JOIN mart.position_delta d "
            "ON d.cik = p.cik AND d.period = p.period "
            "AND d.cusip = p.cusip AND d.leg = p.leg"
            if has_deltas
            else "LEFT JOIN (SELECT NULL AS cik, NULL AS period, NULL AS cusip, "
            "NULL AS leg, NULL AS classification, NULL AS share_delta, "
            "NULL AS quality_flags) d ON FALSE"
        )
        head = con.execute(
            f"""SELECT any_value(p.display_name), any_value(i.ticker), count(*),
                       sum(p.value_usd), sum(p.shares)
                FROM norm.position p
                {ticker_join}
                WHERE p.cusip IN ({marks}) AND p.period = ? AND p.leg = 'EQUITY'""",
            [*cusips, found_period],
        ).fetchone()
        if not head or not head[2]:
            typer.echo(f"nothing held {raw} in {found_period}.")
            raise typer.Exit()

        typer.echo(f"\n{head[0]}  {('[' + head[1] + ']') if head[1] else ''}  {cusips[0]}")
        typer.echo(f"quarter ending {found_period}")
        typer.echo(
            f"{head[2]:,} manager(s) reported it, ${int(head[3]):,} total, {int(head[4]):,} shares"
        )
        typer.echo(_HOLDER_CAVEAT)

        starred = False
        typer.echo(f"\n{'manager':<44} {'shares':>16} {'value $':>18} {'change':>12}")
        for row in con.execute(
            f"""SELECT m.manager_name, p.shares, p.value_usd, d.classification, d.share_delta,
                       coalesce(list_contains(d.quality_flags, ?), FALSE) AS filer_is_new
                FROM norm.position p
                LEFT JOIN norm.manager_period m ON m.cik = p.cik AND m.period = p.period
                {delta_join}
                WHERE p.cusip IN ({marks}) AND p.period = ? AND p.leg = 'EQUITY'
                ORDER BY p.value_usd DESC LIMIT ?""",
            [FIRST_FILING_FLAG, *cusips, found_period, top],
        ).fetchall():
            name = (row[0] or "?")[:42]
            # NEW means two different things and they must not look alike: a
            # manager that bought, versus a manager that did not exist here
            # last quarter. Vanguard reorganised its filing entities into the
            # 2026-03-31 quarter, and the three new CIKs alone account for
            # 68.5% of every NEW dollar at that boundary without trading a
            # share. Unmarked, that reads as the largest buying in the file.
            change = row[3] or "-"
            if row[5]:
                change = f"{change}*"
            typer.echo(f"{name:<44} {row[1]:>16,} ${int(row[2]):>17,} {change:>12}")
            starred = starred or bool(row[5])
        if starred:
            typer.echo(
                "\n* this manager filed no book at all last quarter, so the position is "
                "NEW to the record rather than newly bought. A filer reorganising its "
                "entities produces this across its whole book: Vanguard's did so into "
                "2026-03-31 and accounts for 68.5% of every NEW dollar at that boundary."
            )
    finally:
        con.close()


@app.command()
def deltas(
    period: Annotated[str, typer.Option("--period", help="The later quarter end, YYYY-MM-DD.")],
    prev: Annotated[
        str | None,
        typer.Option(
            "--prev",
            help="The earlier quarter end, YYYY-MM-DD. "
            "Default: the nearest period already built before --period.",
        ),
    ] = None,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
    detect: Annotated[
        bool,
        typer.Option(
            help="Run the §8.5 succession and §8.6 split scans. --no-detect reuses whatever "
            "is already recorded in ref.*, which is what makes a rebuild reproducible."
        ),
    ] = True,
    build_aggregates: Annotated[
        bool,
        typer.Option(
            "--aggregates/--no-aggregates",
            help="Also build mart.manager_change and mart.crowding from the deltas.",
        ),
    ] = True,
) -> None:
    """Build Layer 3 for one boundary and report what it produced.

    A boundary is directional and needs two built snapshots. Re-running replaces
    the boundary rather than duplicating it, so this is safe to repeat.

    Nothing built here is a trade. Both corrections are scoped to this boundary
    on purpose: a delta published for one quarter must not change because a
    corporate action is discovered two quarters later.
    """
    con = connect(_db(db))
    try:
        later = _parse_date(period)
        earlier = _parse_date(prev) if prev else None
        try:
            report = delta_layer.build(con, period=later, prev_period=earlier, detect=detect)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc

        _echo_delta_report(report, detect=detect)
        if build_aggregates:
            managers, securities = aggregates.build(con, later, prev_period=report.prev_period)
            typer.echo(f"  manager_change    {managers:>11,} rows, one per manager-quarter")
            typer.echo(
                f"  crowding          {securities:>11,} rows, one per security "
                "(affiliate-covered filers excluded, §8.3)"
            )

        lo, hi = _staleness(con, later)
        _echo_disclosure(
            None,
            None,
            subject=_population_staleness_line(con, later, subject=f"The {later} filings"),
            options=report.option_rows > 0,
            subject_is_sentence=True,
        )
    finally:
        con.close()


def _echo_delta_report(report: delta_layer.DeltaBuildReport, *, detect: bool) -> None:
    # `actions_detected` and `successions_detected` mean different things in the
    # two modes — what this scan found, or what was already on record — and
    # labelling both "detected" would report a rebuild as having found nothing
    # while it silently applied evidence from an earlier run.
    source = "found by this scan" if detect else "read from ref.*"
    typer.echo(f"\n{report.prev_period} -> {report.period}")
    typer.echo(f"  position deltas   {report.rows:>11,} rows, one per (cik, cusip, leg)")
    counts = dict(report.by_classification)
    for name in aggregates.CLASSIFICATIONS:
        typer.echo(f"      {name:<8s}      {counts.pop(name, 0):>11,}")
    for name, count in sorted(counts.items()):
        typer.echo(f"      {name:<8s}      {count:>11,}")
    typer.echo(
        f"      HELD means the split-adjusted share change was within "
        f"+/-{default_hold_band_pct():g}% (config: delta_hold_band_pct)"
    )
    typer.echo(
        f"  §8.6 splits       {report.securities_scanned:>11,} securities scanned, "
        f"{report.actions_detected:,} corporate action(s) {source}"
    )
    typer.echo(
        f"                    {report.split_corrupted:>11,} row(s) whose classification "
        "the split correction changed"
    )
    typer.echo(
        f"  §8.5 successions  {report.successions_detected:>11,} {source}, "
        f"{report.successions_applied:,} applied to this boundary"
    )
    typer.echo(
        f"                    {report.identity_changes:>11,} row(s) the succession "
        "correction rescued from a false EXIT + NEW pair"
    )
    typer.echo(f"  option legs       {report.option_rows:>11,} row(s) kept out of the equity book")


@app.command()
def changes(
    cik: Annotated[str, typer.Argument(help="Manager CIK.")],
    period: Annotated[str | None, typer.Option(help="The later quarter end, YYYY-MM-DD.")] = None,
    top: Annotated[int, typer.Option(help="How many positions to show.")] = 20,
    options: Annotated[bool, typer.Option(help="Include option legs.")] = False,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
) -> None:
    """Show how one manager's book differs between two quarter-end snapshots.

    Ordered by the absolute value change, with positions that entered or left the
    book counted at their full value — a NEW row has no earlier value and an
    EXITED row has no later one, so ranking on the raw difference alone would
    bury the two largest kinds of change a quarter can hold.
    """
    con = _open_reader(_db(db))
    try:
        padded = pad_cik(cik)
        if not _has_table(con, "mart", "position_delta"):
            typer.echo(
                "no Layer 3 in this store — run `filingscope deltas --period <YYYY-MM-DD>`",
                err=True,
            )
            raise typer.Exit(1)

        found = (
            _parse_date(period)
            if period
            else _latest(con, "SELECT max(period) FROM mart.position_delta WHERE cik = ?", [padded])
        )
        if found is None:
            typer.echo(f"no deltas built for CIK {padded}", err=True)
            raise typer.Exit(1)

        head = con.execute(
            "SELECT count(*), max(prev_period), "
            "       count(*) FILTER (WHERE is_split_corrupted), "
            "       count(*) FILTER (WHERE is_identity_change), "
            "       count(*) FILTER (WHERE leg <> 'EQUITY') "
            "FROM mart.position_delta WHERE cik = ? AND period = ?",
            [padded, found],
        ).fetchone()
        if head is None or not head[0]:
            typer.echo(f"no deltas built for CIK {padded} at {found}", err=True)
            raise typer.Exit(1)
        total, earlier, corrupted, identity, option_rows = (
            int(head[0]),
            head[1],
            int(head[2]),
            int(head[3]),
            int(head[4]),
        )

        name_row = con.execute(
            "SELECT manager_name, filed_at FROM norm.manager_period WHERE cik = ? AND period = ?",
            [padded, found],
        ).fetchone()
        name = (name_row[0] if name_row else None) or f"CIK {padded}"
        filed_at = name_row[1] if name_row else None

        typer.echo(f"\n{name}   CIK {padded}")
        typer.echo(
            f"{earlier} snapshot -> {found} snapshot"
            + (f"   later filing received {filed_at}" if filed_at else "")
        )
        typer.echo(f"{total:,} position delta(s) across both snapshots")
        # The table below is equity-only unless --options is given, and `total`
        # counts every leg. Saying so keeps the header from contradicting the
        # rows: Susquehanna's 14,613 deltas render as 7,579 equity rows.
        option_legs = con.execute(
            "SELECT count(*) FROM mart.position_delta "
            "WHERE cik = ? AND period = ? AND leg <> 'EQUITY'",
            [padded, found],
        ).fetchone()[0]
        if option_legs and not options:
            typer.echo(
                f"  {option_legs:,} of those are option legs and are not listed below; "
                "pass --options to include them."
            )
        if corrupted:
            typer.echo(
                f"{corrupted:,} position(s) would have been classified differently "
                "without the §8.6 split adjustment (marked [split ...] below)"
            )
        if identity:
            typer.echo(
                f"{identity:,} position(s) changed CUSIP between the two filings and were matched "
                "through the §8.5 succession, not read as an exit plus a new position "
                "(marked [was ...] below)"
            )
        _echo_manager_sentence(con, padded, found)

        leg_filter = "" if options else "AND d.leg = 'EQUITY'"
        rows = con.execute(
            f"""
            SELECT d.display_name, d.leg, d.classification, d.raw_classification,
                   d.share_delta, d.share_delta_pct, ({_VALUE_CHANGE_SQL}) AS value_change,
                   d.weight_delta, d.is_split_corrupted, d.split_factor, d.split_confidence,
                   d.is_identity_change, d.prev_cusip, d.succession_confidence,
                   ({_POSITION_CHANGE_SQL}) AS position_change,
                   ({_VALUE_CHANGE_SQL}) - coalesce(({_POSITION_CHANGE_SQL}), 0) AS price_effect
            FROM mart.position_delta d
            WHERE d.cik = ? AND d.period = ? {leg_filter}
            ORDER BY abs(coalesce(({_POSITION_CHANGE_SQL}), 0)) DESC,
                     abs(coalesce(({_VALUE_CHANGE_SQL}), 0)) DESC, d.cusip
            LIMIT ?
            """,
            [padded, found, top],
        ).fetchall()

        typer.echo(
            f"\n{'security':32s} {'class':<8s} {'share change':>22s} "
            f"{'position $':>17s} {'price $':>17s} {'weight':>9s}"
        )
        for row in rows:
            (
                display_name,
                leg,
                classification,
                raw_classification,
                share_delta,
                share_delta_pct,
                value_change,
                weight_delta,
                split_corrupted,
                split_factor,
                split_confidence,
                identity_change,
                prev_cusip,
                succession_confidence,
                position_change,
                price_effect,
            ) = row
            label = f"{display_name or '?'}"[:30]
            if leg != "EQUITY":
                label = f"{label} [{leg}]"
            share = f"{_signed_shares(share_delta)}{_pct_points(share_delta_pct)}"
            typer.echo(
                f"{label:32s} {classification:<8s} {share:>22s} "
                f"{_usd_cell(position_change):>17s} {_usd_cell(price_effect):>17s} "
                f"{_weight_change(weight_delta):>9s}"
            )
            notes = []
            if split_corrupted:
                notes.append(
                    f"[split x{split_factor:g} adjusted{_confidence(split_confidence)}: reading "
                    f"the filed share counts would have said {raw_classification}]"
                )
            if identity_change and prev_cusip:
                notes.append(
                    f"[was CUSIP {prev_cusip} in the earlier filing, §8.5 succession"
                    f"{_confidence(succession_confidence)}]"
                )
            for note in notes:
                typer.echo(f"    {note}")

        lo, hi = _staleness(con, found, padded)
        _echo_disclosure(
            lo,
            hi,
            price=True,
            subject="This manager's filings",
            options=options and option_rows > 0,
        )
    finally:
        con.close()


def _echo_manager_sentence(con: duckdb.DuckDBPyConnection, cik: str, period: date) -> None:
    """The `mart.manager_change` summary, in the aggregates module's own words."""
    if not _has_table(con, "mart", "manager_change"):
        return
    rows = aggregates.manager_change_rows(con, period, ciks=[cik])
    if rows:
        typer.echo(f"\n{aggregates.describe_change(rows[0])}")


class ScreenName(StrEnum):
    """The aggregate screens, by the name the CLI takes."""

    MOST_INCREASED = "most-increased"
    MOST_DECREASED = "most-decreased"
    NEW_CONSENSUS = "new-consensus"
    HIGHEST_CONVICTION = "highest-conviction"


#: §13.2 Tier B. The parameterisation that actually excludes the index complexes,
#: which is why every competitor's "top hedge fund holdings" list is Apple and
#: Microsoft (§14.1). It ranks by concentration and says nothing about skill.
ANTI_INDEX_THRESHOLDS: dict[str, float | int] = {
    "min_top10_weight": 0.5,
    "max_positions": 100,
    "min_turnover": 0.05,
    "min_equity_value_usd": 1_000_000_000,
}


@app.command()
def screen(
    name: Annotated[ScreenName, typer.Argument(help="Which screen to run.")],
    period: Annotated[str | None, typer.Option(help="The later quarter end, YYYY-MM-DD.")] = None,
    limit: Annotated[int, typer.Option(help="How many rows to show.")] = 25,
    min_holders: Annotated[
        int | None,
        typer.Option(
            help="Crowding screens only: require this many independent holders in at "
            "least one of the two snapshots. Each screen's own default applies if unset."
        ),
    ] = None,
    anti_index: Annotated[
        bool,
        typer.Option(
            help="highest-conviction only: apply the §13.2 Tier B thresholds that exclude "
            "index complexes, instead of this module's permissive defaults."
        ),
    ] = False,
    db: Annotated[Path | None, typer.Option(help="DuckDB path.")] = None,
) -> None:
    """Run one Layer 3 screen over a quarter.

    Every screen reads differences between two quarter-end snapshots. None of
    them ranks by return, and none of them observes a trade.
    """
    con = _open_reader(_db(db))
    try:
        manager_screen = name is ScreenName.HIGHEST_CONVICTION
        table = "manager_change" if manager_screen else "crowding"
        if not _has_table(con, "mart", table):
            typer.echo(
                f"no mart.{table} in this store — run `filingscope deltas --period <date>`",
                err=True,
            )
            raise typer.Exit(1)
        found = (
            _parse_date(period)
            if period
            else _latest(con, f"SELECT max(period) FROM mart.{table}", [])
        )
        # An unbuilt quarter and a quarter where nothing met the screen are
        # different answers. Printing an empty table for the first would be an
        # absence a reader cannot interpret, so it is an error with a fix in it.
        if found is None or not _table_count(con, f"mart.{table}", found):
            where = f"for {found}" if found else "for any period"
            typer.echo(
                f"no mart.{table} rows {where} — run `filingscope deltas --period <date>`",
                err=True,
            )
            raise typer.Exit(1)

        typer.echo(f"\n{name.value}   quarter ending {found}")
        if manager_screen:
            _echo_conviction(con, found, limit=limit, anti_index=anti_index)
        else:
            _echo_crowding(con, name, found, limit=limit, min_holders=min_holders)

        lo, hi = _staleness(con, found)
        _echo_disclosure(
            None,
            None,
            subject=_population_staleness_line(con, found, subject=f"The {found} filings"),
            subject_is_sentence=True,
        )
    finally:
        con.close()


def _echo_crowding(
    con: duckdb.DuckDBPyConnection,
    name: ScreenName,
    period: date,
    *,
    limit: int,
    min_holders: int | None,
) -> None:
    kwargs: dict[str, int] = {"limit": limit}
    if min_holders is not None:
        kwargs["min_holders"] = min_holders
    if name is ScreenName.MOST_INCREASED:
        rows = aggregates.most_increased(con, period, **kwargs)
    elif name is ScreenName.MOST_DECREASED:
        rows = aggregates.most_decreased(con, period, **kwargs)
    else:
        rows = aggregates.new_consensus(con, period, **kwargs)

    typer.echo(
        "Holder counts exclude affiliate-covered filers (§8.3): a parent and its "
        "sub-adviser\nreport the same shares, and counting both would inflate every "
        "crowding number."
    )
    # Both exclusions are large enough that hiding them would be its own kind of
    # dishonesty: a reader is entitled to know what was taken out of the ranking.
    excluded_actions = con.execute(
        "SELECT count(*) FROM mart.crowding "
        "WHERE period = ? AND coalesce(corporate_action_suspected, FALSE)",
        [period],
    ).fetchone()[0]
    if excluded_actions:
        typer.echo(
            f"{excluded_actions:,} securit(y/ies) are held out as corporate actions rather "
            "than changes of view:\nan identifier retired into a successor (§8.5), or a "
            "holder base that emptied while the\nremaining holders report no value at all "
            "— an acquisition or delisting, not a decision."
        )
    typer.echo(
        f"\n{'security':32s} {'cusip':10s} {'holders':>8s} {'prev':>7s} {'change':>8s} "
        f"{'incr':>6s} {'decr':>6s} {'value change':>18s}"
    )
    for row in rows:
        label = f"{row.display_name or '?'}"[:32]
        typer.echo(
            f"{label:32s} {row.cusip:10s} {row.holder_count:>8,} {row.prev_holder_count:>7,} "
            f"{row.holder_delta:>+8,} {row.buyers:>6,} {row.sellers:>6,} "
            f"{_usd_cell(row.value_delta_usd):>18s}"
        )
    if not rows:
        typer.echo("(no securities met the screen)")
    typer.echo(
        "\nincr = holders whose reported position was larger than in their previous filing\n"
        "       (NEW or ADDED); decr = smaller (TRIMMED or EXITED). Neither is an observed trade."
    )


def _echo_conviction(
    con: duckdb.DuckDBPyConnection, period: date, *, limit: int, anti_index: bool
) -> None:
    kwargs: dict[str, object] = dict(ANTI_INDEX_THRESHOLDS) if anti_index else {}
    rows = aggregates.highest_conviction(con, period, limit=limit, **kwargs)  # type: ignore[arg-type]
    applied = (
        ", ".join(f"{k}={v:,}" for k, v in ANTI_INDEX_THRESHOLDS.items())
        if anti_index
        else "this module's permissive defaults — index complexes are NOT excluded"
    )
    typer.echo(f"thresholds: {applied}")
    typer.echo(
        "Ranked by top-10 weight. Concentration is not skill and this says nothing about returns."
    )
    typer.echo(
        f"\n{'manager':32s} {'cik':12s} {'top10':>7s} {'turnover':>9s} {'posns':>7s} "
        f"{'equity value':>18s} {'lag':>10s}"
    )
    for row in rows:
        label = f"{row.manager_name or '?'}"[:32]
        top10 = "n/a" if row.top10_weight is None else f"{row.top10_weight:.1%}"
        turnover = "n/a" if row.turnover_proxy is None else f"{row.turnover_proxy:.3f}"
        equity = "n/a" if row.equity_value_usd is None else f"${int(row.equity_value_usd):,}"
        lag = (
            "unknown"
            if row.staleness_days_min is None or row.staleness_days_max is None
            else f"{row.staleness_days_min}-{row.staleness_days_max}d"
        )
        typer.echo(
            f"{label:32s} {row.cik:12s} {top10:>7s} {turnover:>9s} "
            f"{row.position_count or 0:>7,} {equity:>18s} {lag:>10s}"
        )
    if not rows:
        typer.echo("(no managers met the screen)")
    typer.echo(
        "\nturnover = sum |value change| / average portfolio value across the two "
        "snapshots.\nIt is a proxy computed from two filings, not a measured trading rate."
    )


if __name__ == "__main__":  # pragma: no cover
    app()
