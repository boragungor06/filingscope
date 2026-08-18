"""Expose the store to an agent over MCP (stdio).

Every tool returns text that carries its own caveats. An agent will quote what
it is given, so a payload that omits the staleness window or the coverage limit
becomes a confident, wrong sentence somewhere downstream. The disclosure is part
of the answer, not documentation sitting beside it.
"""

from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path

import duckdb

from filingscope.config import get_settings
from filingscope.sources.live_edgar import pad_cik
from filingscope.store.db import connect

SCOPE_NOTE = (
    "Form 13F covers long US equity only — no shorts, cash, leverage, bonds, FX, swaps, "
    "non-US listings or private holdings, roughly 30-60% of a typical hedge fund's real "
    "risk. It is a quarter-end snapshot with no trade dates, disclosed 45-134 days after "
    "the fact. Any change below is a difference between two filings, never an observed "
    "transaction. Not investment advice."
)


def _store() -> Path:
    override = os.environ.get("FILINGSCOPE_DB")
    return Path(override) if override else get_settings().db_path


def _reader() -> duckdb.DuckDBPyConnection:
    path = _store()
    if not path.exists():
        raise FileNotFoundError(
            f"no store at {path}. Run `filingscope backfill --period ...` then "
            "`filingscope build`, or set FILINGSCOPE_DB."
        )
    return connect(path, read_only=True)


def _latest(con: duckdb.DuckDBPyConnection) -> date | None:
    row = con.execute("SELECT max(period) FROM norm.manager_period").fetchone()
    return row[0] if row else None


def _as_date(value: str | None, con: duckdb.DuckDBPyConnection) -> date:
    if value:
        return datetime.strptime(value, "%Y-%m-%d").date()
    found = _latest(con)
    if found is None:
        raise ValueError("no period has been built yet")
    return found


def _usd(value) -> str:
    if value is None:
        return "n/a"
    n = float(value)
    for cut, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if abs(n) >= cut:
            return f"${n / cut:,.2f}{suffix}"
    return f"${n:,.0f}"


def search_managers(query: str, period: str | None = None, limit: int = 20) -> str:
    """Find managers by name substring."""
    con = _reader()
    try:
        chosen = _as_date(period, con)
        rows = con.execute(
            "SELECT cik, manager_name, equity_value_usd, equity_position_count, "
            "option_position_count, is_covered_by_affiliate "
            "FROM norm.manager_period WHERE period = ? AND upper(manager_name) LIKE ? "
            "ORDER BY equity_value_usd DESC NULLS LAST LIMIT ?",
            [chosen, f"%{query.upper()}%", limit],
        ).fetchall()
    finally:
        con.close()
    if not rows:
        return f"No manager matching {query!r} filed for {chosen}."
    lines = [f"Managers matching {query!r}, quarter ending {chosen}:", ""]
    for cik, name, value, positions, options, covered in rows:
        note = " [also reported inside an affiliate's filing]" if covered else ""
        opt = f", {options:,} option legs" if options else ""
        lines.append(f"  {cik}  {name} — {_usd(value)}, {positions or 0:,} positions{opt}{note}")
    return "\n".join(lines)


def _ticker_join(con: duckdb.DuckDBPyConnection, alias: str = "t") -> str:
    """LEFT JOIN onto `ref.security_identifier`, or a NULL stand-in when absent.

    Ticker resolution is opt-in, so the table may not exist. An agent asking
    about a manager should not get a tool error because symbols were never
    resolved; it gets the same answer with no symbols in it.
    """
    exists = con.execute(
        "SELECT count(*) FROM duckdb_tables() "
        "WHERE schema_name = 'ref' AND table_name = 'security_identifier'"
    ).fetchone()[0]
    if exists:
        return f"LEFT JOIN ref.security_identifier {alias} USING (cusip)"
    return f"LEFT JOIN (SELECT NULL AS cusip, NULL AS ticker) {alias} USING (cusip)"


def get_manager(cik: str, period: str | None = None, top: int = 20) -> str:
    """A manager's reported book for one quarter."""
    con = _reader()
    try:
        chosen = _as_date(period, con)
        padded = pad_cik(cik)
        profile = con.execute(
            "SELECT manager_name, equity_value_usd, option_value_usd, equity_position_count, "
            "option_position_count, staleness_days_min, staleness_days_max, value_scale, "
            "is_covered_by_affiliate, is_confidential_omitted, quality_flags "
            "FROM norm.manager_period WHERE cik = ? AND period = ?",
            [padded, chosen],
        ).fetchone()
        if profile is None:
            return f"No 13F for CIK {padded} at {chosen}."
        rows = con.execute(
            "SELECT p.display_name, p.leg, p.weight, p.value_usd, p.shares, "
            "p.option_value_basis, t.ticker "
            f"FROM norm.position p {_ticker_join(con)} "
            "WHERE p.cik = ? AND p.period = ? ORDER BY p.value_usd DESC LIMIT ?",
            [padded, chosen, top],
        ).fetchall()
    finally:
        con.close()

    name, equity, opt_value, positions, opt_legs, lo, hi, scale, covered, conf, flags = profile
    out = [f"{name} (CIK {padded}), quarter ending {chosen}", ""]
    out.append(f"Long US equity: {_usd(equity)} across {positions or 0:,} positions.")
    if opt_legs:
        out.append(
            f"Option legs: {_usd(opt_value)} across {opt_legs:,}. An option's reported value "
            "is inconsistently the premium or the notional of the underlying, so it is not "
            "comparable with an equity value and never enters a weight."
        )
    if scale and scale != 1:
        out.append("NOTE: this filer reported values in thousands; they are corrected here.")
    if covered:
        out.append("NOTE: another filer's report already includes these holdings.")
    if conf:
        out.append("WARNING: this filing withholds positions under confidential treatment.")
    for flag in flags or []:
        out.append(f"  flag: {flag}")
    if lo is not None:
        out.append(f"Disclosed {lo}-{hi} days after the quarter it describes.")
    out += ["", f"Top {len(rows)} by value:"]
    for display, leg, weight, value, shares, basis, ticker in rows:
        tag = "" if leg == "EQUITY" else f" [{leg}, value basis: {basis or 'unknown'}]"
        w = f"{weight:.2%}" if weight is not None else "n/a"
        # No symbol at all rather than a guessed one: an agent will happily use
        # whatever is in a field called ticker.
        sym = f" ({ticker})" if ticker else ""
        out.append(f"  {display or '?'}{sym}{tag} — {w}, {_usd(value)}, {shares or 0:,} shares")
    out += ["", SCOPE_NOTE]
    return "\n".join(out)


def get_changes(cik: str, period: str | None = None, top: int = 20) -> str:
    """How a manager's reported book differs from the previous snapshot."""
    con = _reader()
    try:
        chosen = _as_date(period, con)
        padded = pad_cik(cik)
        rows = con.execute(
            """
            SELECT display_name, leg, classification, share_delta, share_delta_pct,
                   CASE
                       WHEN classification = 'NEW'    THEN coalesce(value_usd, 0)
                       WHEN classification = 'EXITED' THEN -coalesce(prev_value_usd, 0)
                       WHEN share_delta IS NOT NULL AND shares IS NOT NULL AND shares <> 0
                           THEN share_delta * (CAST(value_usd AS DOUBLE) / shares)
                   END AS position_change,
                   is_split_corrupted, is_identity_change, prev_cusip, prev_period
            FROM mart.position_delta WHERE cik = ? AND period = ?
            ORDER BY abs(coalesce(position_change, 0)) DESC LIMIT ?
            """,
            [padded, chosen, top],
        ).fetchall()
        name = con.execute(
            "SELECT manager_name FROM norm.manager_period WHERE cik = ? AND period = ?",
            [padded, chosen],
        ).fetchone()
    finally:
        con.close()
    if not rows:
        return f"No change data for CIK {padded} at {chosen}."

    # Column 8 is prev_cusip; the previous period is 9. Getting this wrong
    # renders a CUSIP where a date belongs, which reads as plausible nonsense.
    prev = rows[0][9]
    out = [
        f"{(name[0] if name else padded)}: {prev} snapshot -> {chosen} snapshot",
        "",
        "Ordered by position change — the share-count change valued at the later price.",
        "Ranking on reported value change instead ranks the quarter by market movement.",
        "",
    ]
    for display, leg, cls, delta, pct, position_change, split, renamed, prev_cusip, _p in rows:
        tag = "" if leg == "EQUITY" else f" [{leg}]"
        shares = "unchanged" if delta == 0 else f"{delta:+,}"
        if pct is not None and delta:
            shares += f" ({pct:+.1f}%)"
        line = f"  {display or '?'}{tag} — {cls}, {shares}, {_usd(position_change)}"
        if split:
            line += " [split-adjusted]"
        if renamed and prev_cusip:
            line += f" [was CUSIP {prev_cusip}]"
        out.append(line)
    out += ["", SCOPE_NOTE]
    return "\n".join(out)


def get_security_holders(cusip: str, period: str | None = None, top: int = 20) -> str:
    """Which managers reported a given security."""
    con = _reader()
    try:
        chosen = _as_date(period, con)
        key = cusip.strip().upper()
        rows = con.execute(
            "SELECT m.manager_name, p.shares, p.value_usd, p.weight "
            "FROM norm.position p JOIN norm.manager_period m USING (cik, period) "
            "WHERE p.cusip = ? AND p.period = ? AND p.leg = 'EQUITY' "
            "AND NOT coalesce(m.is_covered_by_affiliate, FALSE) "
            "ORDER BY p.value_usd DESC LIMIT ?",
            [key, chosen, top],
        ).fetchall()
        name = con.execute(
            "SELECT display_name FROM norm.security WHERE cusip = ?", [key]
        ).fetchone()
    finally:
        con.close()
    if not rows:
        return f"No manager reported CUSIP {key} at {chosen}."
    out = [f"{(name[0] if name else key)} ({key}), quarter ending {chosen}", ""]
    out.append("Filers whose holdings another filer already reports are excluded, so the")
    out.append("same shares are not counted twice.")
    out.append("")
    for manager, shares, value, weight in rows:
        w = f"{weight:.2%} of their book" if weight is not None else "weight n/a"
        out.append(f"  {manager or '?'} — {shares or 0:,} shares, {_usd(value)}, {w}")
    out += ["", SCOPE_NOTE]
    return "\n".join(out)


def coverage() -> str:
    """What this dataset contains, and what it leaves out."""
    con = _reader()
    try:
        periods = [
            str(r[0])
            for r in con.execute(
                "SELECT DISTINCT period FROM norm.manager_period ORDER BY period"
            ).fetchall()
        ]
        counts = con.execute(
            "SELECT count(*), count(*) FILTER (WHERE is_notice_only), "
            "count(*) FILTER (WHERE is_covered_by_affiliate), "
            "count(*) FILTER (WHERE value_scale <> 1) FROM norm.manager_period"
        ).fetchone()
        positions = con.execute("SELECT count(*) FROM norm.position").fetchone()[0]
    finally:
        con.close()
    return "\n".join(
        [
            f"Periods loaded: {', '.join(periods) or 'none'}",
            f"Manager-quarters: {counts[0]:,}  ({counts[1]:,} filed a notice with no holdings)",
            f"Positions: {positions:,}",
            f"Affiliate-covered filers: {counts[2]:,} — excluded from cross-manager totals",
            f"Filers whose values needed unit correction: {counts[3]:,}",
            "",
            SCOPE_NOTE,
        ]
    )


TOOLS = {
    "search_managers": search_managers,
    "get_manager": get_manager,
    "get_changes": get_changes,
    "get_security_holders": get_security_holders,
    "coverage": coverage,
}


def build_server():
    """Construct the MCP server. Imported lazily so the package works without `mcp`."""
    try:
        from mcp.server.fastmcp import FastMCP
    except ModuleNotFoundError as exc:  # pragma: no cover - depends on an extra
        raise SystemExit("the MCP server needs the `mcp` extra: uv sync --extra mcp") from exc

    server = FastMCP(
        "filingscope",
        instructions=(
            "Institutional holdings from SEC Form 13F. " + SCOPE_NOTE + " When quoting any "
            "figure from these tools, carry the staleness window and the coverage limit "
            "with it; a number from here is not a complete picture of a manager's risk."
        ),
    )
    for name, fn in TOOLS.items():
        server.tool(name=name, description=(fn.__doc__ or "").strip())(fn)
    return server


def main() -> None:  # pragma: no cover - process entry point
    build_server().run()


if __name__ == "__main__":  # pragma: no cover
    main()
