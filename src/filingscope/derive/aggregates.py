"""Layer 3 aggregates: per-manager change summaries and per-security crowding.

Everything in this module is a **difference between two quarter-end snapshots**.
A 13F carries no trade dates, so nothing here observes a transaction: a position
whose value rose between two filings may have been built on any day in the
window, and a position opened and closed inside one quarter is invisible
entirely. The `mart.manager_change` columns are named `bought_value_usd` and
`sold_value_usd` because the schema is owned elsewhere; every string this module
produces describes them as *value increased* / *value decreased*, which is what
the data actually supports (§16).

Two rules shape the SQL:

* **Concentration is EQUITY-only (§8.4).** `norm.position.weight` is NULL for
  option legs on purpose — an option row's `value` is inconsistently premium or
  notional, so a weight built from it is not comparable to an equity weight.
  Top-10 weight, HHI and effective positions therefore read the equity leg only.
  The same reasoning applies to the value sums, so the delta aggregation defaults
  to the equity leg and options are an explicit caller opt-in.
* **Cross-manager aggregates exclude affiliate-covered filers (§8.3).**
  `norm.manager_period.is_covered_by_affiliate` is TRUE when another filer's
  report already includes those holdings — 2,788 of 10,648 managers in 2026Q1.
  Counting a parent and its sub-adviser as two independent holders of the same
  shares is the §8.3 double-count, and it is exactly what inflates a crowding
  number. Per-manager metrics in `mart.manager_change` do *not* exclude them:
  the covered manager's own book is a real book, it just must not be added to
  anyone else's. A `affiliate_covered` quality flag is carried on the row so a
  consumer can filter without a second join.

A position entering or leaving a book carries a NULL `value_delta_usd` — see
`_VALUE_CHANGE` — and summing the column as filed would report the two largest
kinds of change a quarter can contain as no change at all.

Turnover is the §13.2 Tier B signal: sum |value change| over the average
portfolio value across the two snapshots. Index complexes sit near zero outside
rebalance windows, which — together with top-10 weight — is how a concentrated
risk-taker is separated from a $5.7tn index book that would otherwise dominate
every ranking (§13.1, §14.1).

The `mart.manager_change` table has no staleness columns, so the screen and row
readers here re-join `norm.manager_period` to carry `filed_at` and
`staleness_days_min/max` through to the caller. Disclosure lag is a first-class
field (§16) and must not be dropped by an aggregate.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from importlib import resources

import duckdb

from filingscope.normalize.identifiers import create_succession_table
from filingscope.normalize.splits import ADDED, EXITED, HELD, NEW, TRIMMED
from filingscope.normalize.tickers import create_identifier_table

EQUITY = "EQUITY"
PUT = "PUT"
CALL = "CALL"

#: Default leg set for every aggregate here. Options are opt-in, never implicit.
EQUITY_ONLY: tuple[str, ...] = (EQUITY,)
ALL_LEGS: tuple[str, ...] = (EQUITY, PUT, CALL)

CLASSIFICATIONS: tuple[str, ...] = (NEW, ADDED, HELD, TRIMMED, EXITED)

#: Signed value change for one delta row.
#:
#: `mart.position_delta.value_delta_usd` is NULL on both endpoints of a book: a
#: NEW row has no `prev_value_usd` and an EXITED row has no `value_usd`, so the
#: subtraction has nothing to subtract. On the real 2025Q4->2026Q1 boundary that
#: is 383,624 NEW and 351,703 EXITED rows — every position entering or leaving a
#: book. Summing the column as filed would report those as no change at all,
#: which silently makes a manager that replaced its entire portfolio look static
#: and understates every turnover figure.
#:
#: A position the snapshot does not contain has zero reported value in it. That
#: is definitional, not an estimate, and it is already the convention the delta
#: build uses for `share_delta` (fully populated on NEW and EXITED alike). So the
#: absent side is read as zero, but ONLY where the classification says the
#: position genuinely was not there. A HELD or TRIMMED row with a NULL value is a
#: value the filer did not report; substituting zero there would fabricate a
#: change the size of the position, so it stays NULL and the row is flagged.
#: A reported value change is two different things summed together:
#:
#:     value change = share change x later price  +  shares held x price move
#:
#: The first term is the only one that reflects a difference in the reported
#: book; the second is the market re-marking what was already there. The identity
#: is exact (verified residual 0.0 over all 2,741,561 rows of the 2026Q1
#: boundary). `{p}` is the table prefix, so the CLI and the mart compute this
#: from one definition and cannot drift apart.
_POSITION_CHANGE_TMPL = """
    CASE
        WHEN {p}classification = 'NEW'    THEN coalesce({p}value_usd, 0)
        WHEN {p}classification = 'EXITED' THEN -coalesce({p}prev_value_usd, 0)
        WHEN {p}share_delta IS NOT NULL AND {p}shares IS NOT NULL AND {p}shares <> 0
            THEN {p}share_delta * (CAST({p}value_usd AS DOUBLE) / {p}shares)
    END
"""
_POSITION_CHANGE = _POSITION_CHANGE_TMPL.format(p="")


_VALUE_CHANGE = """
    CASE
        WHEN value_delta_usd IS NOT NULL THEN value_delta_usd
        WHEN classification = 'NEW'    AND value_usd      IS NOT NULL THEN value_usd
        WHEN classification = 'EXITED' AND prev_value_usd IS NOT NULL THEN -prev_value_usd
    END
"""


def _schema_sql() -> str:
    return resources.files("filingscope.store").joinpath("schema_norm.sql").read_text("utf-8")


def ensure_tables(con: duckdb.DuckDBPyConnection) -> None:
    """Create the norm/mart schema if it is not there. Idempotent.

    `ref.cusip_succession` is created too: crowding reads it to tell a renamed
    identifier apart from a real change of view, and a store where the §8.5 scan
    has never run would otherwise fail on a missing table rather than simply
    finding no renames.

    `ref.security_identifier` likewise. Ticker resolution is a separate opt-in
    command that may never have been run, but every display path left-joins it.
    Creating it empty means those joins return NULL tickers instead of raising,
    so a store without tickers renders exactly like one whose lookups all missed.
    """
    con.execute(_schema_sql())
    create_succession_table(con)
    create_identifier_table(con)


def _leg_clause(legs: Sequence[str]) -> str:
    """`($leg1, $leg2, ...)`. Named because the surrounding SQL is named-parameter."""
    if not legs:
        raise ValueError("at least one leg must be selected")
    return "(" + ", ".join(f"$leg{i}" for i in range(len(legs))) + ")"


def _leg_params(legs: Sequence[str]) -> dict[str, object]:
    return {f"leg{i}": leg for i, leg in enumerate(legs)}


def previous_period(
    con: duckdb.DuckDBPyConnection,
    period: date,
    prev_period: date | None = None,
) -> date | None:
    """The earlier snapshot for `period`: given, or inferred.

    Preference order is deliberate. The delta table records the boundary it was
    actually built across, so it wins; falling back to "the newest period in
    `norm.position` before this one" only matters when no delta rows exist yet.
    """
    if prev_period is not None:
        return prev_period
    ensure_tables(con)
    row = con.execute(
        "SELECT max(prev_period) FROM mart.position_delta WHERE period = ?", [period]
    ).fetchone()
    if row is not None and row[0] is not None:
        return row[0]
    row = con.execute("SELECT max(period) FROM norm.position WHERE period < ?", [period]).fetchone()
    return row[0] if row is not None else None


# ---------------------------------------------------------------------------
# mart.manager_change
# ---------------------------------------------------------------------------

_MANAGER_CHANGE_SQL = """
INSERT INTO mart.manager_change (
    cik, period, prev_period,
    new_count, added_count, held_count, trimmed_count, exited_count,
    bought_value_usd, sold_value_usd, turnover_proxy,
    top10_weight, hhi, effective_positions, position_count,
    split_corrupted_count, identity_change_count, quality_flags,
    turnover_shares, position_change_usd, price_change_usd, book_disappeared_reason
)
WITH ranked AS (
    -- Equity leg only: option weights are NULL by construction (§8.4), so
    -- including them would rank NULLs into the top ten and understate it.
    SELECT cik, weight,
           row_number() OVER (PARTITION BY cik ORDER BY weight DESC NULLS LAST) AS rk
    FROM norm.position
    WHERE period = $period AND leg = 'EQUITY'
),
conc AS (
    SELECT cik,
           count(*)                                        AS position_count,
           sum(weight * weight)                            AS hhi,
           sum(CASE WHEN rk <= 10 THEN weight END)         AS top10_weight
    FROM ranked
    GROUP BY cik
),
d AS (
    SELECT cik,
           max(prev_period)                                             AS prev_period,
           count(*) FILTER (WHERE classification = 'NEW')               AS new_count,
           count(*) FILTER (WHERE classification = 'ADDED')             AS added_count,
           count(*) FILTER (WHERE classification = 'HELD')              AS held_count,
           count(*) FILTER (WHERE classification = 'TRIMMED')           AS trimmed_count,
           count(*) FILTER (WHERE classification = 'EXITED')            AS exited_count,
           coalesce(sum({change})
                    FILTER (WHERE {change} > 0), 0)                     AS increased_value,
           coalesce(-sum({change})
                    FILTER (WHERE {change} < 0), 0)                     AS decreased_value,
           coalesce(sum(abs({change})), 0)                              AS abs_value_change,
           -- §13.2 asks for turnover in SHARES, split-adjusted. The value-based
           -- figure in §11 moves when the market moves, so a manager who changed
           -- no share count still scores their book's price return and the
           -- index-fund filter that reads it does nothing.
           coalesce(sum(abs(coalesce(share_delta, 0))), 0)               AS abs_share_change,
           coalesce(sum((coalesce(prev_shares_adjusted, 0)
                         + coalesce(shares, 0)) / 2.0), 0)               AS mean_shares,
           coalesce(sum({position_change}), 0)                           AS position_change_usd,
           coalesce(sum({change}) - sum({position_change}), 0)           AS price_change_usd,
           count(*) FILTER (WHERE {change} IS NULL)                     AS missing_value_delta,
           count(*) FILTER (WHERE is_split_corrupted)                   AS split_corrupted_count,
           count(*) FILTER (WHERE is_identity_change)                   AS identity_change_count
    FROM mart.position_delta
    WHERE period = $period AND leg IN {legs}
    GROUP BY cik
),
excluded_legs AS (
    SELECT cik, count(*) AS n
    FROM mart.position_delta
    WHERE period = $period AND leg NOT IN {legs}
    GROUP BY cik
),
universe AS (
    SELECT cik FROM norm.manager_period WHERE period = $period
    UNION
    SELECT cik FROM d
)
SELECT
    u.cik,
    $period,
    d.prev_period,
    coalesce(d.new_count, 0),
    coalesce(d.added_count, 0),
    coalesce(d.held_count, 0),
    coalesce(d.trimmed_count, 0),
    coalesce(d.exited_count, 0),
    d.increased_value,
    d.decreased_value,
    -- Sum |value change| over the mean book value of the two snapshots. NULL
    -- unless the earlier snapshot was actually observed: a manager whose prior
    -- quarter is simply not loaded would otherwise score 2.0 (everything looks
    -- new) and read as the most active filer in the store.
    CASE
        WHEN d.abs_value_change IS NULL THEN NULL
        WHEN prv.cik IS NULL THEN NULL
        WHEN (coalesce(cur.equity_value_usd, 0) + coalesce(prv.equity_value_usd, 0)) <= 0
            THEN NULL
        ELSE d.abs_value_change
             / ((coalesce(cur.equity_value_usd, 0) + coalesce(prv.equity_value_usd, 0)) / 2.0)
    END,
    conc.top10_weight,
    conc.hhi,
    CASE WHEN conc.hhi > 0 THEN 1.0 / conc.hhi END,
    coalesce(conc.position_count, 0),
    coalesce(d.split_corrupted_count, 0),
    coalesce(d.identity_change_count, 0),
    list_filter([
        CASE WHEN d.cik IS NULL THEN 'no_prior_period_comparison' END,
        CASE WHEN excluded_legs.n > 0 THEN 'option_legs_excluded' END,
        CASE WHEN d.missing_value_delta > 0 THEN 'value_delta_incomplete' END,
        CASE WHEN d.split_corrupted_count > 0 THEN 'split_corrected_delta' END,
        CASE WHEN d.identity_change_count > 0 THEN 'identity_change_resolved' END,
        CASE WHEN coalesce(conc.position_count, 0) = 0 THEN 'no_equity_positions' END,
        CASE WHEN cur.is_covered_by_affiliate THEN 'affiliate_covered' END
    ], x -> x IS NOT NULL),
    -- Turnover the §13.2 way: share change over mean shares held, so price
    -- movement cannot register as activity.
    CASE
        WHEN prv.cik IS NULL THEN NULL
        WHEN coalesce(d.mean_shares, 0) <= 0 THEN NULL
        ELSE d.abs_share_change / d.mean_shares
    END,
    d.position_change_usd,
    d.price_change_usd,
    -- A book does not vanish because a manager liquidated it. Far more often
    -- they stopped filing, filed a notice, or came under an affiliate's report.
    -- Without saying which, VANGUARD GROUP INC reads as a $6.9tn decrease.
    CASE
        WHEN cur.cik IS NULL AND d.exited_count > 0
            THEN 'no 13F holdings report for this quarter; the earlier book '
                 || 'reads as a decrease because the filing is absent, not '
                 || 'because the positions were reported smaller'
        WHEN cur.is_notice_only AND d.exited_count > 0
            THEN 'filed a 13F-NT for this quarter: an affiliate reports these '
                 || 'holdings, so the book left this filer rather than the market'
        WHEN cur.is_covered_by_affiliate AND NOT coalesce(prv.is_covered_by_affiliate, FALSE)
            THEN 'became affiliate-covered this quarter; the holdings are now '
                 || 'reported inside another filer''s report'
    END
FROM universe u
LEFT JOIN d              ON d.cik = u.cik
LEFT JOIN excluded_legs  ON excluded_legs.cik = u.cik
LEFT JOIN conc           ON conc.cik = u.cik
LEFT JOIN norm.manager_period cur ON cur.cik = u.cik AND cur.period = $period
LEFT JOIN norm.manager_period prv ON prv.cik = u.cik AND prv.period = d.prev_period
"""


def build_manager_change(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    legs: Sequence[str] = EQUITY_ONLY,
    replace: bool = True,
) -> int:
    """Fill `mart.manager_change` for one period. Returns rows written.

    The population is every manager with a `norm.manager_period` row for
    `period`, unioned with any manager carrying delta rows for it — a filer that
    stopped filing has only EXITED rows and no current manager-period, and
    dropping it would silently hide a whole book leaving the universe.

    `legs` defaults to the equity leg. Passing `ALL_LEGS` folds option legs into
    the counts and the value sums, which mixes premium-quoted and
    notional-quoted rows into one total (§8.4) — hence opt-in.

    Affiliate-covered managers are **included**: this table is per-manager, and a
    covered filer's own book is real. Only the cross-manager aggregate in
    `build_crowding` excludes them.
    """
    ensure_tables(con)
    legs = tuple(legs)
    sql = _MANAGER_CHANGE_SQL.format(
        legs=_leg_clause(legs), change=_VALUE_CHANGE, position_change=_POSITION_CHANGE
    )
    if replace:
        con.execute("DELETE FROM mart.manager_change WHERE period = ?", [period])
    con.execute(sql, {"period": period, **_leg_params(legs)})
    return _count(con, "mart.manager_change", period)


# ---------------------------------------------------------------------------
# mart.crowding
# ---------------------------------------------------------------------------

_CROWDING_SQL = """
INSERT INTO mart.crowding (
    cusip, period, prev_period, issuer_cusip6, display_name,
    holder_count, prev_holder_count, holder_delta,
    buyers, sellers, new_holders, exiting_holders,
    value_usd, value_delta_usd, shares_delta,
    retired_into, succeeded_from, corporate_action_suspected,
    corporate_action_reason, excluded_holder_count
)
WITH d AS (
    SELECT pd.*
    FROM mart.position_delta pd
    WHERE pd.period = $period
      AND pd.leg IN {legs}
      {coverage_filter}
),
-- §8.5 identifiers this boundary retired, and the successors they retired into.
-- Both sides of a rename are mechanical: the old line's holder base empties and
-- the new line's fills, from one event. AstraZeneca on 2026Q1 is -281 under
-- 046353108 and +221 under G0593M107 simultaneously.
succ AS (
    SELECT old_cusip, new_cusip FROM ref.cusip_succession
    WHERE to_period = $period AND from_period = $prev_period
),
-- How many holder relationships §8.3 removed for this security, so the size of
-- the correction is visible rather than inferred.
excluded AS (
    SELECT pd.cusip, count(DISTINCT pd.cik) AS n
    FROM mart.position_delta pd
    WHERE pd.period = $period AND pd.leg IN {legs}
      AND EXISTS (
          SELECT 1 FROM norm.manager_period mp
          WHERE mp.cik = pd.cik AND mp.period IN ($period, $prev_period)
            AND mp.is_covered_by_affiliate
      )
    GROUP BY pd.cusip
)
SELECT
    d.cusip,
    $period,
    max(d.prev_period),
    any_value(d.issuer_cusip6),
    mode(d.display_name),
    count(DISTINCT d.cik) FILTER (WHERE d.classification <> 'EXITED')            AS holder_count,
    count(DISTINCT d.cik) FILTER (WHERE d.classification <> 'NEW')            AS prev_holder_count,
      count(DISTINCT d.cik) FILTER (WHERE d.classification <> 'EXITED')
    - count(DISTINCT d.cik) FILTER (WHERE d.classification <> 'NEW')             AS holder_delta,
    count(DISTINCT d.cik) FILTER (WHERE d.classification IN ('NEW', 'ADDED'))    AS buyers,
    count(DISTINCT d.cik) FILTER (WHERE d.classification IN ('TRIMMED', 'EXITED')) AS sellers,
    count(DISTINCT d.cik) FILTER (WHERE d.classification = 'NEW')                AS new_holders,
    count(DISTINCT d.cik) FILTER (WHERE d.classification = 'EXITED')             AS exiting_holders,
    sum(d.value_usd) FILTER (WHERE d.classification <> 'EXITED'),
    sum({change}),
    sum(d.share_delta),
    any_value(retired.new_cusip),
    any_value(came_from.old_cusip),
    -- A holder base does not empty because hundreds of managers independently
    -- reached the same decision in one quarter. Either the identifier was
    -- retired (§8.5 saw it) or the security stopped existing — an acquisition,
    -- a take-private, a delisting. Flag it; a screen that presents it as
    -- conviction is reporting a corporate action as sentiment.
    CASE
        WHEN retired.new_cusip IS NOT NULL THEN TRUE
        WHEN came_from.old_cusip IS NOT NULL THEN TRUE
        WHEN count(DISTINCT d.cik) FILTER (WHERE d.classification <> 'NEW') >= 25
         AND coalesce(sum(d.prev_value_usd), 0) > 0
         AND coalesce(sum(d.value_usd) FILTER (WHERE d.classification <> 'EXITED'), 0)
             <= 0.01 * coalesce(sum(d.prev_value_usd), 0)
            THEN TRUE
        ELSE FALSE
    END,
    CASE
        WHEN retired.new_cusip IS NOT NULL
            THEN 'identifier retired into ' || retired.new_cusip || ' (§8.5)'
        WHEN came_from.old_cusip IS NOT NULL
            THEN 'identifier succeeds ' || came_from.old_cusip || ' (§8.5)'
        WHEN count(DISTINCT d.cik) FILTER (WHERE d.classification <> 'NEW') >= 25
         AND coalesce(sum(d.prev_value_usd), 0) > 0
         AND coalesce(sum(d.value_usd) FILTER (WHERE d.classification <> 'EXITED'), 0)
             <= 0.01 * coalesce(sum(d.prev_value_usd), 0)
            THEN 'held by '
                 || count(DISTINCT d.cik) FILTER (WHERE d.classification <> 'NEW')
                 || ' manager(s) worth '
                 || round(coalesce(sum(d.prev_value_usd), 0) / 1e9, 2)
                 || 'bn, and under 1% of that value remains; the security left the '
                 || 'universe rather than falling out of favour'
    END,
    coalesce(any_value(excluded.n), 0)
FROM d
LEFT JOIN succ     AS retired    ON retired.old_cusip = d.cusip
LEFT JOIN succ     AS came_from  ON came_from.new_cusip = d.cusip
LEFT JOIN excluded                ON excluded.cusip = d.cusip
GROUP BY d.cusip, retired.new_cusip, came_from.old_cusip
"""

# `is_covered_by_affiliate` is three-valued: a manager-period the affiliate pass
# never reached carries NULL, not FALSE. The predicate is therefore written as
# "a covered row EXISTS", so NULL means "not known to be covered" and the manager
# stays in the universe. Writing it the other way round — excluding every cik
# whose flag `IS NOT FALSE` — would drop those filers from every crowding number
# on no evidence. The 2026Q1 store happens to have the flag fully populated
# (7,860 FALSE / 2,788 TRUE), so nothing today would show the difference; the
# column is nullable and a manager-period the affiliate pass never reached is
# exactly the case this has to survive.
#
# NOT EXISTS also keeps the store's `NOT IN` trap out of reach: a `cik NOT IN
# (subquery)` is never true once the subquery yields one NULL, and that failure
# reports an empty result as a success.
_COVERAGE_FILTER = """
      AND NOT EXISTS (
          SELECT 1 FROM norm.manager_period mp
          WHERE mp.cik = pd.cik
            AND mp.period IN ($period, $prev_period)
            AND mp.is_covered_by_affiliate
      )
"""


def build_crowding(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    prev_period: date | None = None,
    legs: Sequence[str] = EQUITY_ONLY,
    exclude_affiliate_covered: bool = True,
    replace: bool = True,
) -> int:
    """Fill `mart.crowding` for one period. Returns rows written.

    Holder counts come from `mart.position_delta` rather than from
    `norm.position` directly, because the delta rows span the union of both
    snapshots (an EXITED row is a holder at the earlier period and not the
    later one) and because they carry the §8.5 identity resolution: a security
    that changed CUSIP has its earlier holders attributed to the identity
    current at `period`, instead of appearing as a mass exit plus a mass entry.

    `exclude_affiliate_covered` drops a manager from *both* endpoints when it is
    affiliate-covered in *either* one. Applying coverage per endpoint would make
    `holder_delta` move whenever a filer's coverage flag flipped, which is a
    reporting-structure change and not a change in independent holders.
    """
    ensure_tables(con)
    legs = tuple(legs)
    resolved_prev = previous_period(con, period, prev_period)
    sql = _CROWDING_SQL.format(
        legs=_leg_clause(legs),
        coverage_filter=_COVERAGE_FILTER if exclude_affiliate_covered else "",
        change=_VALUE_CHANGE,
    )
    # prev_period is bound unconditionally: the §8.5 succession lookup and the
    # excluded-holder count both need it, not just the coverage filter.
    params: dict[str, object] = {
        "period": period,
        "prev_period": resolved_prev,
        **_leg_params(legs),
    }
    if replace:
        con.execute("DELETE FROM mart.crowding WHERE period = ?", [period])
    con.execute(sql, params)
    return _count(con, "mart.crowding", period)


def build(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    prev_period: date | None = None,
    legs: Sequence[str] = EQUITY_ONLY,
    exclude_affiliate_covered: bool = True,
) -> tuple[int, int]:
    """Build both aggregates for a period. Returns (manager rows, crowding rows).

    `prev_period` reaches `build_crowding` only. `mart.manager_change` takes each
    manager's earlier period from its own delta rows, so a manager whose last
    filing was two quarters back is compared against the boundary the delta build
    actually used rather than against an assumed one.
    """
    managers = build_manager_change(con, period, legs=legs)
    securities = build_crowding(
        con,
        period,
        prev_period=prev_period,
        legs=legs,
        exclude_affiliate_covered=exclude_affiliate_covered,
    )
    return managers, securities


def _count(con: duckdb.DuckDBPyConnection, table: str, period: date) -> int:
    row = con.execute(f"SELECT count(*) FROM {table} WHERE period = ?", [period]).fetchone()
    return int(row[0]) if row is not None else 0


# ---------------------------------------------------------------------------
# Result rows
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CrowdingRow:
    """One security's holder base and how it moved between two snapshots."""

    cusip: str
    period: date
    prev_period: date | None
    display_name: str | None
    issuer_cusip6: str | None
    holder_count: int
    prev_holder_count: int
    holder_delta: int
    buyers: int
    sellers: int
    new_holders: int
    exiting_holders: int
    value_usd: int | None
    value_delta_usd: int | None
    shares_delta: int | None


@dataclass(frozen=True, slots=True)
class ManagerChangeRow:
    """One manager-quarter's change summary, with its disclosure lag attached.

    `value_increased_usd` / `value_decreased_usd` are the schema's
    `bought_value_usd` / `sold_value_usd`, renamed here to what the data
    supports. Both are non-negative magnitudes.
    """

    cik: str
    period: date
    prev_period: date | None
    manager_name: str | None
    new_count: int
    added_count: int
    held_count: int
    trimmed_count: int
    exited_count: int
    value_increased_usd: int | None
    value_decreased_usd: int | None
    turnover_proxy: float | None
    top10_weight: float | None
    hhi: float | None
    effective_positions: float | None
    position_count: int | None
    split_corrupted_count: int
    identity_change_count: int
    equity_value_usd: int | None
    is_covered_by_affiliate: bool
    filed_at: date | None
    staleness_days_min: int | None
    staleness_days_max: int | None
    quality_flags: tuple[str, ...] = ()

    @property
    def disclosure_lag(self) -> str:
        """The §16 staleness sentence, or an honest admission that it is unknown."""
        if self.staleness_days_min is None or self.staleness_days_max is None:
            return "disclosure lag unknown"
        return (
            f"disclosed {self.staleness_days_min}-{self.staleness_days_max} days "
            "after the position could have existed"
        )


_CROWDING_COLUMNS = """
    cusip, period, prev_period, display_name, issuer_cusip6,
    holder_count, prev_holder_count, holder_delta,
    buyers, sellers, new_holders, exiting_holders,
    value_usd, value_delta_usd, shares_delta
"""

_MANAGER_COLUMNS = """
    mc.cik, mc.period, mc.prev_period, mp.manager_name,
    mc.new_count, mc.added_count, mc.held_count, mc.trimmed_count, mc.exited_count,
    mc.bought_value_usd, mc.sold_value_usd, mc.turnover_proxy,
    mc.top10_weight, mc.hhi, mc.effective_positions, mc.position_count,
    mc.split_corrupted_count, mc.identity_change_count,
    mp.equity_value_usd, coalesce(mp.is_covered_by_affiliate, FALSE),
    mp.filed_at, mp.staleness_days_min, mp.staleness_days_max, mc.quality_flags
"""


def _crowding_row(row: Sequence[object]) -> CrowdingRow:
    return CrowdingRow(
        cusip=row[0],  # type: ignore[arg-type]
        period=row[1],  # type: ignore[arg-type]
        prev_period=row[2],  # type: ignore[arg-type]
        display_name=row[3],  # type: ignore[arg-type]
        issuer_cusip6=row[4],  # type: ignore[arg-type]
        holder_count=int(row[5]),  # type: ignore[arg-type]
        prev_holder_count=int(row[6]),  # type: ignore[arg-type]
        holder_delta=int(row[7]),  # type: ignore[arg-type]
        buyers=int(row[8]),  # type: ignore[arg-type]
        sellers=int(row[9]),  # type: ignore[arg-type]
        new_holders=int(row[10]),  # type: ignore[arg-type]
        exiting_holders=int(row[11]),  # type: ignore[arg-type]
        value_usd=row[12],  # type: ignore[arg-type]
        value_delta_usd=row[13],  # type: ignore[arg-type]
        shares_delta=row[14],  # type: ignore[arg-type]
    )


def _manager_row(row: Sequence[object]) -> ManagerChangeRow:
    return ManagerChangeRow(
        cik=row[0],  # type: ignore[arg-type]
        period=row[1],  # type: ignore[arg-type]
        prev_period=row[2],  # type: ignore[arg-type]
        manager_name=row[3],  # type: ignore[arg-type]
        new_count=int(row[4]),  # type: ignore[arg-type]
        added_count=int(row[5]),  # type: ignore[arg-type]
        held_count=int(row[6]),  # type: ignore[arg-type]
        trimmed_count=int(row[7]),  # type: ignore[arg-type]
        exited_count=int(row[8]),  # type: ignore[arg-type]
        value_increased_usd=row[9],  # type: ignore[arg-type]
        value_decreased_usd=row[10],  # type: ignore[arg-type]
        turnover_proxy=row[11],  # type: ignore[arg-type]
        top10_weight=row[12],  # type: ignore[arg-type]
        hhi=row[13],  # type: ignore[arg-type]
        effective_positions=row[14],  # type: ignore[arg-type]
        position_count=row[15],  # type: ignore[arg-type]
        split_corrupted_count=int(row[16]),  # type: ignore[arg-type]
        identity_change_count=int(row[17]),  # type: ignore[arg-type]
        equity_value_usd=row[18],  # type: ignore[arg-type]
        is_covered_by_affiliate=bool(row[19]),
        filed_at=row[20],  # type: ignore[arg-type]
        staleness_days_min=row[21],  # type: ignore[arg-type]
        staleness_days_max=row[22],  # type: ignore[arg-type]
        quality_flags=tuple(row[23] or ()),  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# Screens — ordered result sets, never printed
# ---------------------------------------------------------------------------


def most_increased(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    limit: int = 25,
    min_holders: int = 1,
    include_corporate_actions: bool = False,
) -> list[CrowdingRow]:
    """Securities whose independent holder count rose the most, largest first.

    `min_holders` is applied to the larger of the two snapshots' holder counts,
    so a name has to matter in at least one of them. Affiliate-covered filers
    were already excluded when `mart.crowding` was built.
    """
    return _crowding_screen(
        con,
        period,
        order="holder_delta DESC, holder_count DESC, cusip",
        limit=limit,
        min_holders=min_holders,
        include_corporate_actions=include_corporate_actions,
    )


def most_decreased(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    limit: int = 25,
    min_holders: int = 1,
    include_corporate_actions: bool = False,
) -> list[CrowdingRow]:
    """Securities whose independent holder count fell the most, largest fall first."""
    return _crowding_screen(
        con,
        period,
        order="holder_delta ASC, prev_holder_count DESC, cusip",
        limit=limit,
        min_holders=min_holders,
        include_corporate_actions=include_corporate_actions,
    )


def _crowding_screen(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    order: str,
    limit: int,
    min_holders: int,
    include_corporate_actions: bool = False,
) -> list[CrowdingRow]:
    """Rank `mart.crowding`, with corporate actions kept out by default.

    A holder base does not empty because hundreds of managers independently
    reached the same conclusion in one quarter — it empties because the security
    left the universe or its identifier was retired. The tell is not the ratio,
    which cannot separate an acquisition from genuine abandonment; it is that
    the remaining holders report almost none of the value that was there. The
    residue is never exactly zero — a few stale or late filings linger — but it
    is negligible: on 2026Q1 EXACT SCIENCES went from $17.9bn to $4.7m, CYBERARK
    from $21.3bn to $376k, SYNOVUS from $5.9bn to $4,020. Adobe, which really did
    lose 316 holders, still carried $29.4bn. Ranking those alongside real
    changes of view does not merely add noise, it takes the entire head of the
    list: on the real 2026Q1 boundary, five of the six largest falls were M&A
    (EXACT SCIENCES 509 -> 4, CYBERARK 482 -> 3, COMERICA 394 -> 4, DAYFORCE
    317 -> 0, SYNOVUS 310 -> 2), and AstraZeneca appeared on both screens at once
    from a single renaming. Only Adobe, at 2,091 -> 1,775, was managers changing
    their minds.

    `include_corporate_actions=True` returns them, for anyone auditing what the
    filter removed.
    """
    action_filter = (
        ""
        if include_corporate_actions
        else (" AND coalesce(corporate_action_suspected, FALSE) = FALSE")
    )
    rows = con.execute(
        f"SELECT {_CROWDING_COLUMNS} FROM mart.crowding "
        "WHERE period = ? AND greatest(holder_count, prev_holder_count) >= ?"
        f"{action_filter} "
        f"ORDER BY {order} LIMIT ?",
        [period, min_holders, limit],
    ).fetchall()
    return [_crowding_row(r) for r in rows]


def new_consensus(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    limit: int = 25,
    min_holders: int = 20,
    max_prev_holders: int = 5,
    include_corporate_actions: bool = False,
) -> list[CrowdingRow]:
    """Securities many independent managers hold now and few held before.

    This is the shape a genuinely new crowded position takes. It is also the
    exact shape a renamed identifier takes, which is why corporate actions are
    excluded by default: the successor side of a §8.5 rename arrives with a
    large holder base and no history, and is indistinguishable from a new
    consensus position on these two columns alone.

    It is still a difference between two snapshots — the holders could have
    established these positions on any day in the window, and the filings
    disclosing them are 45-134 days stale (§16).
    """
    action_filter = (
        ""
        if include_corporate_actions
        else " AND coalesce(corporate_action_suspected, FALSE) = FALSE"
    )
    rows = con.execute(
        f"SELECT {_CROWDING_COLUMNS} FROM mart.crowding "
        "WHERE period = ? AND holder_count >= ? AND prev_holder_count <= ?"
        f"{action_filter} "
        "ORDER BY holder_delta DESC, holder_count DESC, cusip LIMIT ?",
        [period, min_holders, max_prev_holders, limit],
    ).fetchall()
    return [_crowding_row(r) for r in rows]


def highest_conviction(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    limit: int = 25,
    min_top10_weight: float = 0.0,
    min_turnover: float | None = None,
    max_turnover: float | None = None,
    min_positions: int = 1,
    max_positions: int | None = None,
    min_equity_value_usd: int = 0,
    exclude_affiliate_covered: bool = True,
) -> list[ManagerChangeRow]:
    """Managers ranked by top-10 weight, with the §13.2 Tier B filters exposed.

    Every threshold is a parameter and every default is permissive, because the
    policy belongs to the caller and not to this function. A concentrated
    equity fund's top ten is 60-100% of its book; an index complex's is a small
    fraction of a 3,000-name portfolio and its turnover proxy sits near zero
    outside rebalance windows. A screen that actually excludes the index
    complexes — the reason every competitor's "top hedge fund holdings" list is
    Apple and Microsoft (§14.1) — looks like:

        highest_conviction(con, period, min_top10_weight=0.5,
                           max_positions=100, min_turnover=0.05,
                           min_equity_value_usd=100_000_000)

    This ranks by concentration, not by returns, and says nothing about skill.
    """
    where = [
        "mc.period = ?",
        "coalesce(mc.top10_weight, 0) >= ?",
        "coalesce(mc.position_count, 0) >= ?",
        "coalesce(mp.equity_value_usd, 0) >= ?",
    ]
    params: list[object] = [period, min_top10_weight, min_positions, min_equity_value_usd]
    if max_positions is not None:
        where.append("coalesce(mc.position_count, 0) <= ?")
        params.append(max_positions)
    # §13.2's signal is turnover in SHARES. `turnover_proxy` (§11) is a value
    # measure and moves with the market: on the 2026Q1 boundary it scores
    # BlackRock at 0.154 against 0.082 in shares, and Tiger Global at 0.430
    # against 0.563 — overstating an index complex and understating an active
    # manager, which is the exact inversion that makes an anti-index filter
    # inert. Filter on `turnover_shares`.
    if min_turnover is not None:
        where.append("mc.turnover_shares >= ?")
        params.append(min_turnover)
    if max_turnover is not None:
        where.append("mc.turnover_shares <= ?")
        params.append(max_turnover)
    if exclude_affiliate_covered:
        where.append("NOT coalesce(mp.is_covered_by_affiliate, FALSE)")
    params.append(limit)

    rows = con.execute(
        f"SELECT {_MANAGER_COLUMNS} FROM mart.manager_change mc "
        "LEFT JOIN norm.manager_period mp ON mp.cik = mc.cik AND mp.period = mc.period "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY mc.top10_weight DESC NULLS LAST, mp.equity_value_usd DESC NULLS LAST, "
        "mc.turnover_shares DESC NULLS LAST, mc.cik "
        "LIMIT ?",
        params,
    ).fetchall()
    return [_manager_row(r) for r in rows]


def manager_change_rows(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    ciks: Sequence[str] | None = None,
    limit: int | None = None,
) -> list[ManagerChangeRow]:
    """Read `mart.manager_change` back with staleness and coverage joined on."""
    where = ["mc.period = ?"]
    params: list[object] = [period]
    if ciks is not None:
        if not ciks:
            return []
        where.append("mc.cik IN (" + ",".join("?" * len(ciks)) + ")")
        params.extend(ciks)
    tail = ""
    if limit is not None:
        tail = " LIMIT ?"
        params.append(limit)
    rows = con.execute(
        f"SELECT {_MANAGER_COLUMNS} FROM mart.manager_change mc "
        "LEFT JOIN norm.manager_period mp ON mp.cik = mc.cik AND mp.period = mc.period "
        f"WHERE {' AND '.join(where)} ORDER BY mc.cik{tail}",
        params,
    ).fetchall()
    return [_manager_row(r) for r in rows]


# ---------------------------------------------------------------------------
# Honest rendering
# ---------------------------------------------------------------------------

#: Words that assert an observed transaction. A 13F never observes one.
FORBIDDEN_TRADE_WORDS: frozenset[str] = frozenset(
    {"bought", "sold", "buys", "sells", "purchased", "trades", "traded"}
)


def describe_change(row: ManagerChangeRow) -> str:
    """One honest sentence about a manager-quarter.

    Deliberately never says a manager bought or sold anything. Two 13F
    snapshots support "the reported position was larger" and nothing stronger:
    there are no trade dates in the form, the change could have happened on any
    day in the window, and a position opened and closed inside the quarter never
    appears at all.
    """
    name = row.manager_name or f"CIK {row.cik}"
    if row.prev_period is None:
        return (
            f"{name}: {row.position_count or 0} equity positions reported at "
            f"{row.period}. No earlier snapshot is loaded, so no change can be "
            f"stated. {row.disclosure_lag}."
        )
    increased = row.new_count + row.added_count
    decreased = row.trimmed_count + row.exited_count
    up = _usd(row.value_increased_usd)
    down = _usd(row.value_decreased_usd)
    parts = [
        f"{name}: between the {row.prev_period} and {row.period} snapshots, "
        f"reported value increased by {up} across {increased} position(s) and "
        f"decreased by {down} across {decreased} position(s); "
        f"{row.held_count} were within the HELD band.",
        "A 13F is a quarter-end snapshot with no trade dates, so these are "
        "differences between two filings, not observed transactions.",
        f"Disclosure lag: {row.disclosure_lag}.",
    ]
    if row.split_corrupted_count:
        parts.append(
            f"{row.split_corrupted_count} position(s) would have been classified "
            "differently without the §8.6 split adjustment."
        )
    if row.identity_change_count:
        parts.append(
            f"{row.identity_change_count} position(s) changed CUSIP between the two "
            "filings and were matched through the §8.5 succession, not read as an "
            "exit plus a new position."
        )
    return " ".join(parts)


def _usd(value: int | None) -> str:
    if value is None:
        return "an undetermined amount"
    return f"${int(value):,}"
