"""A read-only JSON API over the store.

Read-only by construction: the connection is opened `read_only=True`, so no
route can write even by mistake. DuckDB is single-writer and many-reader, which
means a nightly build can rewrite the store while this serves the previous one.

Every route that returns numbers returns the disclosure block with them. A
consumer holding one response must not have to know to fetch something else for
the caveats — the staleness window, the coverage caveat, the option-basis
warning — that make those numbers honest.

The schema is declared in `models.py` rather than inferred, so a consumer can
generate a typed client:

    npx openapi-typescript http://localhost:8000/openapi.json -o filingscope.d.ts
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Annotated

import duckdb
from fastapi import Depends, FastAPI, HTTPException, Query, Request

from filingscope import __version__
from filingscope.api import models
from filingscope.config import get_settings
from filingscope.export.snapshot import DISCLOSURE
from filingscope.sources.live_edgar import pad_cik
from filingscope.store.db import connect

DISCLOSURE_MODEL = models.Disclosure(
    covers=DISCLOSURE["covers"],
    timing=DISCLOSURE["timing"],
    change=DISCLOSURE["change"],
    options=DISCLOSURE["options"],
    advice=DISCLOSURE["advice"],
)

#: Kept identical to the CLI's expression so a number this API returns cannot
#: disagree with the same number printed by `filingscope changes`.
_POSITION_CHANGE = """
    CASE
        WHEN p.classification = 'NEW'    THEN coalesce(p.value_usd, 0)
        WHEN p.classification = 'EXITED' THEN -coalesce(p.prev_value_usd, 0)
        WHEN p.share_delta IS NOT NULL AND p.shares IS NOT NULL AND p.shares <> 0
            THEN p.share_delta * (CAST(p.value_usd AS DOUBLE) / p.shares)
    END
"""
_VALUE_CHANGE = """
    CASE
        WHEN p.value_delta_usd IS NOT NULL THEN p.value_delta_usd
        WHEN p.classification = 'NEW'      THEN p.value_usd
        WHEN p.classification = 'EXITED'   THEN -p.prev_value_usd
    END
"""

DESCRIPTION = """
Institutional holdings from SEC EDGAR Form 13F.

**What this data is.** Long US equity positions only — no short positions, cash,
leverage, bonds, FX, swaps, non-US listings or private holdings. Roughly 30-60%
of a typical hedge fund's actual risk, and near zero for a macro or credit fund.

**What it is not.** A 13F is a quarter-end snapshot with no trade dates. Nothing
here is an observed transaction: a change is a difference between two filings,
and a position opened and closed inside a single quarter never appears at all.
Positions are disclosed 45-134 days after the fact.

Nothing here is investment advice.
"""


def _store_path() -> Path:
    return get_settings().db_path


@contextmanager
def _reader(path: Path | None = None) -> Iterator[duckdb.DuckDBPyConnection]:
    resolved = path or _store_path()
    if not resolved.exists():
        raise HTTPException(status_code=503, detail=f"no store at {resolved}")
    con = connect(resolved, read_only=True)
    try:
        yield con
    finally:
        con.close()


def _rows(con: duckdb.DuckDBPyConnection, sql: str, params: list) -> list[dict]:
    cur = con.execute(sql, params)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def _one(con: duckdb.DuckDBPyConnection, sql: str, params: list) -> dict | None:
    found = _rows(con, sql, params)
    return found[0] if found else None


def _resolve_period(con: duckdb.DuckDBPyConnection, period: date | None) -> date:
    if period is not None:
        return period
    row = con.execute("SELECT max(period) FROM norm.manager_period").fetchone()
    if not row or row[0] is None:
        raise HTTPException(status_code=503, detail="no period has been built")
    return row[0]


def _has(con: duckdb.DuckDBPyConnection, schema: str, name: str) -> bool:
    row = con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
        [schema, name],
    ).fetchone()
    return bool(row and row[0])


def _ticker_join(con: duckdb.DuckDBPyConnection, alias: str = "t") -> str:
    """LEFT JOIN onto `ref.security_identifier`, or a NULL stand-in.

    Ticker resolution is opt-in, so the table may be absent. The stand-in keeps
    the response schema constant: `ticker` is always present, and null means
    "not resolved" rather than the field having vanished. A client cannot be
    asked to branch on which endpoints happen to have been populated.
    """
    exists = con.execute(
        "SELECT count(*) FROM duckdb_tables() "
        "WHERE schema_name = 'ref' AND table_name = 'security_identifier'"
    ).fetchone()[0]
    if exists:
        return f"LEFT JOIN ref.security_identifier {alias} USING (cusip)"
    return f"LEFT JOIN (SELECT NULL AS cusip, NULL AS ticker) {alias} USING (cusip)"


def reader(request: Request) -> Iterator[duckdb.DuckDBPyConnection]:
    """One read-only connection per request, from the store on app state.

    Module-level on purpose. FastAPI resolves `con: Con` by looking `Con` up in
    the function's module globals, so an alias defined inside the factory is
    invisible and the parameter is quietly treated as a query string instead of
    a dependency.
    """
    with _reader(getattr(request.app.state, "store", None)) as con:
        yield con


Con = Annotated[duckdb.DuckDBPyConnection, Depends(reader)]


def create_app(store: Path | None = None) -> FastAPI:
    app = FastAPI(
        title="filingscope",
        version=__version__,
        description=DESCRIPTION,
        openapi_tags=[
            {"name": "managers", "description": "Who filed, and what they reported."},
            {"name": "change", "description": "Differences between two quarter-end snapshots."},
            {"name": "securities", "description": "Who reported a given security."},
            {"name": "meta", "description": "What this dataset covers, and its limits."},
        ],
    )

    app.state.store = store

    @app.get("/health", tags=["meta"])
    def health(con: Con) -> dict:
        row = con.execute("SELECT max(period) FROM norm.manager_period").fetchone()
        return {"status": "ok", "version": __version__, "latest_period": row[0] if row else None}

    @app.get("/meta/coverage", response_model=models.Coverage, tags=["meta"])
    def coverage(con: Con) -> models.Coverage:
        """What is loaded and what it omits. Render this; do not paraphrase it."""
        periods = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT period FROM norm.manager_period ORDER BY period"
            ).fetchall()
        ]
        boundaries = (
            [
                {"prev_period": r[0], "period": r[1]}
                for r in con.execute(
                    "SELECT DISTINCT prev_period, period FROM mart.position_delta ORDER BY period"
                ).fetchall()
            ]
            if _has(con, "mart", "position_delta")
            else []
        )
        counts = con.execute(
            """
            SELECT count(*),
                   count(*) FILTER (WHERE is_notice_only),
                   count(*) FILTER (WHERE is_covered_by_affiliate),
                   count(*) FILTER (WHERE value_scale <> 1)
            FROM norm.manager_period
            """
        ).fetchone()
        positions = con.execute("SELECT count(*) FROM norm.position").fetchone()[0]
        securities = con.execute("SELECT count(*) FROM norm.security").fetchone()[0]
        return models.Coverage(
            periods=periods,
            delta_boundaries=boundaries,
            managers=counts[0],
            positions=positions,
            securities=securities,
            notice_only_managers=counts[1],
            affiliate_covered_managers=counts[2],
            unit_corrected_managers=counts[3],
            disclosure=DISCLOSURE_MODEL,
        )

    @app.get("/managers", response_model=list[models.Manager], tags=["managers"])
    def managers(
        con: Con,
        period: date | None = None,
        q: Annotated[str | None, Query(description="Case-insensitive name substring.")] = None,
        min_equity_usd: int = 0,
        max_positions: int | None = Query(
            default=None,
            description="Upper bound on position count. A concentrated risk-taker holds "
            "tens of names; an index complex holds thousands.",
        ),
        exclude_affiliate_covered: bool = Query(
            default=True,
            description="Leave out filers whose holdings another filer already reports. "
            "Counting both double-counts the same shares.",
        ),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> list[models.Manager]:
        chosen = _resolve_period(con, period)
        where = ["period = ?", "coalesce(equity_value_usd, 0) >= ?"]
        params: list = [chosen, min_equity_usd]
        if q:
            where.append("upper(manager_name) LIKE ?")
            params.append(f"%{q.upper()}%")
        if max_positions is not None:
            where.append("coalesce(equity_position_count, 0) <= ?")
            params.append(max_positions)
        if exclude_affiliate_covered:
            where.append("NOT coalesce(is_covered_by_affiliate, FALSE)")
        params += [limit, offset]
        rows = _rows(
            con,
            "SELECT cik, manager_name AS name, period, filed_at, equity_value_usd, "
            "option_value_usd, equity_position_count, option_position_count, value_scale, "
            "is_covered_by_affiliate, is_confidential_omitted, is_notice_only, "
            "staleness_days_min, staleness_days_max, quality_flags "
            f"FROM norm.manager_period WHERE {' AND '.join(where)} "
            "ORDER BY equity_value_usd DESC NULLS LAST LIMIT ? OFFSET ?",
            params,
        )
        return [models.Manager(**r) for r in rows]

    @app.get("/managers/{cik}", response_model=models.ManagerDetail, tags=["managers"])
    def manager_detail(
        con: Con,
        cik: str,
        period: date | None = None,
        include_options: bool = Query(
            default=True,
            description="Option legs are separate rows and never enter a weight.",
        ),
        limit: int = Query(default=250, ge=1, le=10_000),
    ) -> models.ManagerDetail:
        chosen = _resolve_period(con, period)
        padded = pad_cik(cik)
        profile = _one(
            con,
            "SELECT cik, manager_name AS name, period, filed_at, equity_value_usd, "
            "option_value_usd, equity_position_count, option_position_count, value_scale, "
            "is_covered_by_affiliate, is_confidential_omitted, is_notice_only, "
            "staleness_days_min, staleness_days_max, quality_flags "
            "FROM norm.manager_period WHERE cik = ? AND period = ?",
            [padded, chosen],
        )
        if profile is None:
            raise HTTPException(status_code=404, detail=f"no manager {padded} at {chosen}")
        # Written aliased once rather than rewritten with `.replace()`. String
        # surgery on a SQL fragment silently no-ops the moment the literal is
        # reformatted -- `AND leg='EQUITY'` without the space, or an IN clause --
        # and the positions query would then quietly stop filtering.
        leg = "" if include_options else "AND p.leg = 'EQUITY'"
        rows = _rows(
            con,
            "SELECT p.cusip, p.leg, p.issuer_cusip6, p.display_name, p.title_of_class, "
            "p.shares, p.value_usd, p.weight, p.implied_price, p.option_value_basis, "
            "p.row_count, p.quality_flags, t.ticker "
            f"FROM norm.position p {_ticker_join(con)} "
            f"WHERE p.cik = ? AND p.period = ? {leg} "
            "ORDER BY p.value_usd DESC LIMIT ?",
            [padded, chosen, limit],
        )
        total = con.execute(
            f"SELECT count(*) FROM norm.position p WHERE p.cik = ? AND p.period = ? {leg}",
            [padded, chosen],
        ).fetchone()[0]
        return models.ManagerDetail(
            manager=models.Manager(**profile),
            positions=[models.Position(**r) for r in rows],
            total_positions=total,
            disclosure=DISCLOSURE_MODEL,
        )

    @app.get("/managers/{cik}/changes", response_model=models.ManagerChanges, tags=["change"])
    def manager_changes(
        con: Con,
        cik: str,
        period: date | None = None,
        include_options: bool = True,
        limit: int = Query(default=250, ge=1, le=10_000),
    ) -> models.ManagerChanges:
        """How a book differs from the previous snapshot.

        Ordered by `position_change_usd` — the share-count change valued at the
        later price. Ordering on the reported value change instead ranks a
        quarter by market movement: across the 2026Q1 boundary, 378,666 rows
        carry value change with no share-count change at all.
        """
        if not _has(con, "mart", "position_delta"):
            raise HTTPException(status_code=503, detail="no change data built")
        chosen = _resolve_period(con, period)
        padded = pad_cik(cik)
        leg = "" if include_options else "AND p.leg = 'EQUITY'"
        rows = _rows(
            con,
            "SELECT p.cusip, p.leg, p.display_name, p.classification, p.raw_classification, "
            "p.shares, p.prev_shares_raw, p.prev_shares_adjusted, p.share_delta, "
            "p.share_delta_pct, p.value_usd, p.prev_value_usd, p.value_delta_usd, "
            f"({_POSITION_CHANGE}) AS position_change_usd, "
            f"({_VALUE_CHANGE}) - coalesce(({_POSITION_CHANGE}), 0) AS price_change_usd, "
            "p.weight_delta, p.is_split_corrupted, p.is_identity_change, p.prev_cusip, "
            "p.split_factor, p.quality_flags, t.ticker "
            f"FROM mart.position_delta p {_ticker_join(con)} "
            f"WHERE p.cik = ? AND p.period = ? {leg} "
            f"ORDER BY abs(coalesce(({_POSITION_CHANGE}), 0)) DESC, p.cusip LIMIT ?",
            [padded, chosen, limit],
        )
        if not rows:
            raise HTTPException(status_code=404, detail=f"no changes for {padded} at {chosen}")
        prev = con.execute(
            "SELECT any_value(prev_period) FROM mart.position_delta WHERE cik = ? AND period = ?",
            [padded, chosen],
        ).fetchone()[0]
        total = con.execute(
            f"SELECT count(*) FROM mart.position_delta p WHERE p.cik = ? AND p.period = ? {leg}",
            [padded, chosen],
        ).fetchone()[0]
        return models.ManagerChanges(
            cik=padded,
            period=chosen,
            prev_period=prev,
            changes=[models.PositionChange(**r) for r in rows],
            total_changes=total,
            disclosure=DISCLOSURE_MODEL,
        )

    @app.get(
        "/securities/{cusip}/holders", response_model=models.SecurityHolders, tags=["securities"]
    )
    def security_holders(
        con: Con,
        cusip: str,
        period: date | None = None,
        exclude_affiliate_covered: bool = True,
        limit: int = Query(default=100, ge=1, le=2000),
    ) -> models.SecurityHolders:
        chosen = _resolve_period(con, period)
        key = cusip.strip().upper()
        where = ["p.cusip = ?", "p.period = ?", "p.leg = 'EQUITY'"]
        params: list = [key, chosen]
        if exclude_affiliate_covered:
            where.append("NOT coalesce(m.is_covered_by_affiliate, FALSE)")
        rows = _rows(
            con,
            "SELECT p.cik, m.manager_name AS name, p.shares, p.value_usd, p.weight, "
            "m.is_covered_by_affiliate "
            "FROM norm.position p JOIN norm.manager_period m USING (cik, period) "
            f"WHERE {' AND '.join(where)} ORDER BY p.value_usd DESC LIMIT ?",
            [*params, limit],
        )
        if not rows:
            raise HTTPException(status_code=404, detail=f"no holders of {key} at {chosen}")
        name = con.execute(
            "SELECT display_name FROM norm.security WHERE cusip = ?", [key]
        ).fetchone()
        total = con.execute(
            "SELECT count(*) FROM norm.position p "
            "JOIN norm.manager_period m USING (cik, period) "
            f"WHERE {' AND '.join(where)}",
            params,
        ).fetchone()[0]
        return models.SecurityHolders(
            cusip=key,
            display_name=name[0] if name else None,
            period=chosen,
            holders=[models.Holder(**r) for r in rows],
            total_holders=total,
            disclosure=DISCLOSURE_MODEL,
        )

    @app.get("/screens/crowding", response_model=list[models.Crowding], tags=["change"])
    def crowding(
        con: Con,
        period: date | None = None,
        direction: Annotated[str, Query(pattern="^(increased|decreased)$")] = "increased",
        min_holders: int = Query(default=25, ge=0),
        include_corporate_actions: bool = Query(
            default=False,
            description="Renames, acquisitions and delistings are excluded by default. "
            "A holder base does not empty because hundreds of managers independently "
            "reached the same conclusion in one quarter.",
        ),
        limit: int = Query(default=25, ge=1, le=200),
    ) -> list[models.Crowding]:
        if not _has(con, "mart", "crowding"):
            raise HTTPException(status_code=503, detail="no crowding data built")
        chosen = _resolve_period(con, period)
        order = "holder_delta DESC" if direction == "increased" else "holder_delta ASC"
        extra = (
            ""
            if include_corporate_actions
            else "AND NOT coalesce(corporate_action_suspected, FALSE)"
        )
        rows = _rows(
            con,
            "SELECT cusip, display_name, holder_count, prev_holder_count, holder_delta, "
            "buyers, sellers, value_usd, value_delta_usd, corporate_action_suspected, "
            "corporate_action_reason, excluded_holder_count FROM mart.crowding "
            f"WHERE period = ? AND greatest(holder_count, prev_holder_count) >= ? {extra} "
            f"ORDER BY {order}, cusip LIMIT ?",
            [chosen, min_holders, limit],
        )
        return [models.Crowding(**r) for r in rows]

    return app


app = create_app()
