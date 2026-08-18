#!/usr/bin/env python
"""Export a data snapshot for `docs/console.template.html`.

The console is a static page with its data inlined, so it can be published
anywhere without a backend. Regenerate after a rebuild:

    uv run python scripts/export_console.py
    uv run python scripts/build_console.py

Only a curated set of managers is exported. The full store is 10,648 managers
and 2.4M positions; a browser wants a few hundred kilobytes, and the point of the
page is to show what the corrections do, not to be the product.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "filingscope.duckdb"
OUT = ROOT / "data" / "viz.json"

PERIOD = "2026-03-31"
PREV = "2025-12-31"

#: Chosen to span the range the corrections care about: concentrated activists,
#: index complexes, market makers whose books are almost entirely options, a
#: wealth manager, and filers whose values arrive in thousands.
WANTED = [
    "BERKSHIRE HATHAWAY",
    "PERSHING SQUARE",
    "TCI FUND",
    "ELLIOTT INVESTMENT",
    "TIGER GLOBAL",
    "BRIDGEWATER",
    "APPALOOSA",
    "DUQUESNE",
    "AKUNA",
    "PRICE T ROWE",
    "BLACKROCK",
    "HIRTLE",
    "FMR LLC",
    "STATE STREET CORP",
    "GATES FOUNDATION",
    "EAGLE CAPITAL",
    "CITADEL ADVISORS",
    "MILLENNIUM MANAGEMENT",
    "RENAISSANCE TECHNOLOGIES",
    "TWO SIGMA INVESTMENTS",
    "GREENLIGHT CAPITAL",
    "THIRD POINT",
    "LONE PINE",
    "COATUE",
    "VIKING GLOBAL",
    "BAUPOST",
    "ARK INVESTMENT",
    "SOROS FUND",
    "ICAHN",
    "SUSQUEHANNA INTERNATIONAL",
]

#: The two halves of a reported value change, kept apart. See
#: `derive.aggregates._POSITION_CHANGE_TMPL` — this mirrors it for the export.
POSITION_CHANGE = """
    CASE
        WHEN d.classification = 'NEW'    THEN coalesce(d.value_usd, 0)
        WHEN d.classification = 'EXITED' THEN -coalesce(d.prev_value_usd, 0)
        WHEN d.share_delta IS NOT NULL AND d.shares IS NOT NULL AND d.shares <> 0
            THEN d.share_delta * (CAST(d.value_usd AS DOUBLE) / d.shares)
    END
"""
VALUE_CHANGE = """
    CASE
        WHEN d.value_delta_usd IS NOT NULL THEN d.value_delta_usd
        WHEN d.classification = 'NEW'      THEN d.value_usd
        WHEN d.classification = 'EXITED'   THEN -d.prev_value_usd
    END
"""

MANAGER_SQL = """
    SELECT mp.cik, mp.manager_name, mp.equity_value_usd, mp.option_value_usd,
           mp.equity_position_count, mp.option_position_count,
           mp.is_covered_by_affiliate, mp.value_scale,
           mp.staleness_days_min, mp.staleness_days_max, mp.quality_flags,
           mp.is_confidential_omitted, mp.filed_at,
           mc.new_count, mc.added_count, mc.held_count, mc.trimmed_count, mc.exited_count,
           mc.turnover_proxy, mc.turnover_shares, mc.top10_weight, mc.hhi,
           mc.effective_positions, mc.book_disappeared_reason,
           mc.split_corrupted_count, mc.identity_change_count
    FROM norm.manager_period mp
    LEFT JOIN mart.manager_change mc ON mc.cik = mp.cik AND mc.period = mp.period
    WHERE mp.period = ? AND upper(mp.manager_name) LIKE ?
    ORDER BY mp.equity_value_usd DESC LIMIT 1
"""

HOLDINGS_SQL = """
    SELECT p.display_name, p.title_of_class, p.leg, p.weight, p.value_usd, p.shares,
           p.implied_price, p.option_value_basis, i.ticker
    FROM norm.position p
    LEFT JOIN ref.security_identifier i USING (cusip)
    WHERE p.cik = ? AND p.period = ?
    ORDER BY p.value_usd DESC LIMIT 20
"""

BASIS_SQL = """
    SELECT coalesce(option_value_basis, 'unknown'), count(*)
    FROM norm.position WHERE cik = ? AND period = ? AND leg <> 'EQUITY'
    GROUP BY 1
"""

CHANGES_SQL = f"""
    SELECT d.display_name, d.leg, d.classification, d.share_delta, d.share_delta_pct,
           ({POSITION_CHANGE}) AS position_change,
           ({VALUE_CHANGE}) - coalesce(({POSITION_CHANGE}), 0) AS price_change,
           d.weight_delta, d.is_split_corrupted, d.is_identity_change, d.prev_cusip,
           i.ticker
    FROM mart.position_delta d
    LEFT JOIN ref.security_identifier i USING (cusip)
    WHERE d.cik = ? AND d.period = ?
    ORDER BY abs(coalesce(({POSITION_CHANGE}), 0)) DESC, d.cusip LIMIT 14
"""

CROWDING_SQL = """
    SELECT display_name, cusip, holder_count, prev_holder_count, holder_delta,
           buyers, sellers, value_delta_usd
    FROM mart.crowding
    WHERE period = ? AND greatest(holder_count, prev_holder_count) >= ? {extra}
    ORDER BY {order} LIMIT 8
"""
NO_CORPORATE_ACTIONS = "AND NOT coalesce(corporate_action_suspected, FALSE)"

_CLASS_COUNT = (
    "SELECT count(*) FROM mart.position_delta WHERE period = ? AND classification = '{cls}'"
)

STAT_SQL = {
    "managers": "SELECT count(*) FROM norm.manager_period WHERE period = ?",
    "deltas": "SELECT count(*) FROM mart.position_delta WHERE period = ?",
    "newC": _CLASS_COUNT.format(cls="NEW"),
    "addedC": _CLASS_COUNT.format(cls="ADDED"),
    "heldC": _CLASS_COUNT.format(cls="HELD"),
    "trimC": _CLASS_COUNT.format(cls="TRIMMED"),
    "exitC": _CLASS_COUNT.format(cls="EXITED"),
    "splitFix": "SELECT count(*) FROM mart.position_delta WHERE period = ? AND is_split_corrupted",
    "idFix": "SELECT count(*) FROM mart.position_delta WHERE period = ? AND is_identity_change",
    "caFlag": "SELECT count(*) FROM mart.crowding WHERE period = ? AND corporate_action_suspected",
    "priceOnly": "SELECT count(*) FROM mart.position_delta WHERE period = ? "
    "AND classification = 'HELD' AND share_delta = 0",
    "securities": "SELECT count(*) FROM norm.security WHERE ? IS NOT NULL",
}


def _num(value: object) -> float | None:
    return float(value) if value is not None else None


def main() -> None:
    con = duckdb.connect(str(STORE), read_only=True)

    managers: list[dict] = []
    holdings: dict[str, list[dict]] = {}
    changes: dict[str, list[dict]] = {}

    for wanted in WANTED:
        row = con.execute(MANAGER_SQL, [PERIOD, f"%{wanted}%"]).fetchone()
        if row is None:
            continue
        cik = row[0]
        managers.append(
            {
                "cik": cik,
                "name": row[1],
                "equity": float(row[2] or 0),
                "optionValue": float(row[3] or 0),
                "positions": row[4],
                "optionLegs": row[5],
                "covered": bool(row[6]),
                "scale": row[7],
                "staleMin": row[8],
                "staleMax": row[9],
                "flags": list(row[10] or []),
                "confidential": bool(row[11]),
                "filed": str(row[12]),
                "new": row[13],
                "added": row[14],
                "held": row[15],
                "trimmed": row[16],
                "exited": row[17],
                "turnValue": _num(row[18]),
                "turnShares": _num(row[19]),
                "top10": float(row[20] or 0),
                "hhi": float(row[21] or 0),
                "effN": _num(row[22]),
                "gone": row[23],
                "splitFixed": row[24] or 0,
                "idFixed": row[25] or 0,
                "basis": dict(con.execute(BASIS_SQL, [cik, PERIOD]).fetchall()),
            }
        )
        holdings[cik] = [
            {
                "name": h[0],
                "cls": h[1],
                "leg": h[2],
                "w": _num(h[3]),
                "v": float(h[4] or 0),
                "sh": int(h[5] or 0),
                "px": _num(h[6]),
                "basis": h[7],
                # Null rather than a fallback symbol: see sources/openfigi.py.
                "tk": h[8],
            }
            for h in con.execute(HOLDINGS_SQL, [cik, PERIOD]).fetchall()
        ]
        changes[cik] = [
            {
                "name": x[0],
                "leg": x[1],
                "cls": x[2],
                "shD": int(x[3]) if x[3] is not None else None,
                "shPct": _num(x[4]),
                "pos": _num(x[5]),
                "price": _num(x[6]),
                "wD": _num(x[7]),
                "split": bool(x[8]),
                "idch": bool(x[9]),
                "prevCusip": x[10],
                "tk": x[11],
            }
            for x in con.execute(CHANGES_SQL, [cik, PERIOD]).fetchall()
        ]

    def crowd(order: str, *, min_holders: int = 25, clean: bool = True) -> list[dict]:
        sql = CROWDING_SQL.format(extra=NO_CORPORATE_ACTIONS if clean else "", order=order)
        return [
            {
                "name": r[0],
                "cusip": r[1],
                "now": r[2],
                "prev": r[3],
                "delta": r[4],
                "incr": r[5],
                "decr": r[6],
                "val": float(r[7] or 0),
            }
            for r in con.execute(sql, [PERIOD, min_holders]).fetchall()
        ]

    managers.sort(key=lambda m: -m["equity"])
    payload = {
        "period": PERIOD,
        "prevPeriod": PREV,
        "managers": managers,
        "holdings": holdings,
        "changes": changes,
        "incr": crowd("holder_delta DESC"),
        "decr": crowd("holder_delta ASC"),
        # The same ranking with corporate actions left in, so the page can show
        # what the filter removes rather than merely asserting that it helps.
        "decrRaw": crowd("holder_delta ASC", clean=False),
        "stats": {k: con.execute(q, [PERIOD]).fetchone()[0] for k, q in STAT_SQL.items()},
        "priceOnlyValue": float(
            con.execute(
                "SELECT sum(abs(value_delta_usd)) FROM mart.position_delta "
                "WHERE period = ? AND classification = 'HELD' AND share_delta = 0",
                [PERIOD],
            ).fetchone()[0]
            or 0
        ),
    }
    con.close()

    OUT.write_text(json.dumps(payload))
    print(f"wrote {OUT} — {len(managers)} managers, {OUT.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
