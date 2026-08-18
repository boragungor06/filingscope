"""Build Layer 2 from Layer 1 by applying the §8 corrections in order.

Order matters, and each step depends on the one before it:

1. **Amendments (§8.2)** first, because everything downstream needs to know
   which rows actually constitute the quarter. Correcting units on a filing that
   a later restatement voids is wasted work; worse, aggregating a superseded
   filing alongside its replacement double-counts the book.
2. **Units (§8.1)** next, on the resolved row set, so the inference sees the
   whole portfolio rather than a fragment of it.
3. **Aggregation (§8.3)** of sub-adviser lots into one position per security.
4. **Options (§8.4)** classified and split into their own legs, so they never
   enter an equity weight.
5. **Issuer identity (§8.7)** last, since it only labels what is already keyed
   by CUSIP.

Affiliate coverage (§8.3, cross-filing) is resolved per period after every
manager in that period is built, because it needs the whole cohort to see who
includes whom.

Everything here is derived and droppable. `rebuild` recomputes it from staging
without touching the Layer 0 archive or Layer 1.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

import duckdb

from filingscope.normalize import affiliates, issuers, options, units
from filingscope.normalize.amendments import ResolvedPeriod, replay
from filingscope.parse.models import Holding, ParsedFiling
from filingscope.store.load import iter_manager_groups, staged_periods

EQUITY = "EQUITY"


# A 13F is a quarter-end snapshot with no trade dates. A position could have been
# opened any time from the first day of the quarter, and is disclosed on the
# filing date. Both bounds are recorded so a UI can state the real staleness
# rather than implying the filing date is when something happened (§16).
def staleness_bounds(period: date | None, filed_at: date | None) -> tuple[int | None, int | None]:
    if period is None or filed_at is None:
        return None, None
    quarter_start = _quarter_start(period)
    return (filed_at - period).days, (filed_at - quarter_start).days


def _quarter_start(period: date) -> date:
    month = ((period.month - 1) // 3) * 3 + 1
    return date(period.year, month, 1)


@dataclass
class BuildReport:
    periods: list[date] = field(default_factory=list)
    manager_periods: int = 0
    positions: int = 0
    securities: int = 0
    covered_manager_periods: int = 0
    scale_corrections: int = 0
    flagged_manager_periods: int = 0

    def summary(self) -> str:
        return (
            f"{self.manager_periods:,} manager-quarters, {self.positions:,} positions, "
            f"{self.securities:,} securities across {len(self.periods)} period(s); "
            f"{self.covered_manager_periods:,} excluded from aggregates as affiliate-covered; "
            f"{self.scale_corrections:,} unit-scale corrections; "
            f"{self.flagged_manager_periods:,} carrying quality flags"
        )


@dataclass(frozen=True, slots=True)
class BuiltManagerPeriod:
    """Everything computed for one (cik, period), before it is written."""

    cik: str
    period: date
    manager_name: str | None
    filed_at: date | None
    resolved: ResolvedPeriod
    verdict: units.UnitVerdict
    positions: tuple[affiliates.AggregatedPosition, ...]
    option_rows: tuple[options.OptionRow, ...]
    option_summary: options.OptionSummary
    identity: affiliates.FilerIdentity
    declared_value_total: int | None
    is_confidential_omitted: bool
    is_notice_only: bool
    flags: tuple[str, ...]


def build(
    con: duckdb.DuckDBPyConnection,
    *,
    periods: Sequence[date] | None = None,
) -> BuildReport:
    """Recompute norm.* for the given periods (all staged periods by default)."""
    con.execute(_schema_sql())
    targets = list(periods) if periods is not None else staged_periods(con)
    report = BuildReport(periods=list(targets))

    for period in targets:
        con.execute("DELETE FROM norm.position       WHERE period = ?", [period])
        con.execute("DELETE FROM norm.manager_period WHERE period = ?", [period])

        # Streamed rather than materialised: a real quarter is ~11,800 filings
        # over ~3.8M holdings rows, so keeping every built manager in memory —
        # each carrying its full position list — is not viable. Only the
        # lightweight identities are retained, because affiliate coverage cannot
        # be resolved until the whole period cohort has been seen.
        identities: list[affiliates.FilerIdentity] = []
        mp_rows: list[list] = []
        pos_rows: list[list] = []

        for cik, group in iter_manager_groups(con, period):
            item = build_manager_period(cik, period, group)
            identities.append(item.identity)
            mp_rows.append(_manager_period_row(item))
            pos_rows.extend(_position_rows(item))

            report.manager_periods += 1
            report.positions += len(item.positions)
            if item.verdict.contradicts_convention:
                report.scale_corrections += 1
            if item.flags:
                report.flagged_manager_periods += 1

            if len(mp_rows) >= _WRITE_BATCH:
                _flush(con, mp_rows, pos_rows)

        _flush(con, mp_rows, pos_rows)

        if not identities:
            continue

        # Coverage last, in one statement: a filing is only a duplicate relative
        # to the rest of its period's cohort.
        graph = affiliates.build_affiliate_graph(identities)
        # Keyed on (cik, period), not on effective_accession: a notice-only
        # manager has no accession that "replaced the book", so its
        # effective_accession is NULL and an accession-keyed UPDATE matches
        # nothing — which is precisely the population most likely to be covered.
        covered = [
            [sorted(graph.covered_by.get(i.accession, frozenset())), i.cik, period]
            for i in identities
            if graph.is_covered(i.accession)
        ]
        if covered:
            con.executemany(
                "UPDATE norm.manager_period SET is_covered_by_affiliate = TRUE, covered_by = ? "
                "WHERE cik = ? AND period = ?",
                covered,
            )
            report.covered_manager_periods += len(covered)

    report.securities = _rebuild_security_master(con)
    return report


_WRITE_BATCH = 500

# Rows per INSERT statement. `executemany` binds one row per round trip —
# measured at 6,600 rows/s on six narrow columns, and far worse on
# norm.position's twenty-two columns with two list-typed ones. Folding many rows
# into a single multi-row VALUES clause measured 10x faster with no extra
# dependency, which is the difference between a quarterly rebuild taking minutes
# and taking most of an hour.
_INSERT_CHUNK = 500


def _bulk_insert(
    con: duckdb.DuckDBPyConnection,
    statement: str,
    column_count: int,
    rows: list[list],
    chunk: int = _INSERT_CHUNK,
) -> None:
    """Insert `rows` using multi-row VALUES clauses.

    `statement` is the INSERT prefix up to and including the column list. Full
    chunks reuse identical SQL text, so DuckDB's prepared-statement cache is hit
    for all but the final partial batch.
    """
    if not rows:
        return
    placeholder = "(" + ",".join("?" * column_count) + ")"
    for start in range(0, len(rows), chunk):
        batch = rows[start : start + chunk]
        sql = f"{statement} VALUES " + ",".join([placeholder] * len(batch))
        con.execute(sql, [value for row in batch for value in row])


def _flush(con: duckdb.DuckDBPyConnection, mp_rows: list[list], pos_rows: list[list]) -> None:
    """Write and clear both buffers. Called on batch boundaries and at the end."""
    if mp_rows:
        _bulk_insert(con, _MANAGER_PERIOD_INSERT, _MANAGER_PERIOD_COLUMNS, mp_rows)
        mp_rows.clear()
    if pos_rows:
        _bulk_insert(con, _POSITION_INSERT, _POSITION_COLUMNS, pos_rows)
        pos_rows.clear()


def build_manager_period(
    cik: str,
    period: date,
    filings: Sequence[tuple[ParsedFiling, date | None]],
) -> BuiltManagerPeriod:
    """Apply every §8 correction to one manager-quarter. Pure — no database."""
    # 1. §8.2 — resolve which rows actually constitute the quarter.
    resolved = replay(filings, cik=cik, period=period)
    holdings = tuple(rh.holding for rh in resolved.holdings)

    effective = resolved.effective_accession
    effective_filing = next(
        (p for p, _ in filings if p.filing.accession == effective),
        filings[-1][0] if filings else None,
    )
    filed_at = max((d for _, d in filings if d is not None), default=None)

    # 2. §8.1 — infer the value scale from the resolved row set.
    verdict = units.detect_scale(holdings, filed_at=filed_at)

    # 3./4. §8.3 intra-filing aggregation, then §8.4 option classification.
    positions = affiliates.aggregate_positions(holdings)
    option_rows = options.classify_options(holdings)
    option_summary = options.summarize(holdings)

    filing = effective_filing.filing if effective_filing else None
    identity = (
        affiliates.identity_of(filing, holdings)
        if filing is not None
        else affiliates.FilerIdentity(
            accession="", cik=cik, manager_name=None, file_number=None, period=period
        )
    )

    flags: list[str] = [*resolved.flags, *verdict.flags, *option_summary.flags]

    check = _checksum_flags(filing, holdings)
    flags.extend(check)

    return BuiltManagerPeriod(
        cik=cik,
        period=period,
        manager_name=filing.filing_manager_name if filing else None,
        filed_at=filed_at,
        resolved=resolved,
        verdict=verdict,
        positions=positions,
        option_rows=option_rows,
        option_summary=option_summary,
        identity=identity,
        declared_value_total=filing.table_value_total if filing else None,
        is_confidential_omitted=bool(filing.is_confidential_omitted) if filing else False,
        is_notice_only=bool(holdings == () and filing is not None and filing.is_notice),
        flags=tuple(dict.fromkeys(flags)),
    )


def _checksum_flags(filing, holdings: Sequence[Holding]) -> list[str]:
    """Compare the resolved book against what the filing declared about itself.

    A mismatch after amendment replay is expected and informative rather than
    wrong: a NEW HOLDINGS amendment legitimately makes the resolved row count
    exceed any single filing's `tableEntryTotal`.
    """
    if filing is None or filing.table_entry_total is None:
        return []
    if len(holdings) == filing.table_entry_total:
        return []
    return [
        f"row_count_differs_from_declared: {len(holdings)} resolved rows vs "
        f"{filing.table_entry_total} declared on {filing.accession} "
        "(expected when amendments appended rows)"
    ]


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------

_MANAGER_PERIOD_INSERT = """
        INSERT INTO norm.manager_period (
            cik, period, manager_name, filed_at,
            effective_accession, source_accessions, amendment_actions,
            value_scale, scale_method, scale_confidence, scale_contradicts_convention,
            equity_value_usd, option_value_usd, total_value_usd, declared_value_total,
            equity_position_count, option_position_count, row_count,
            is_covered_by_affiliate, covered_by,
            staleness_days_min, staleness_days_max,
            is_confidential_omitted, is_notice_only, quality_flags
        )
"""
_MANAGER_PERIOD_COLUMNS = 25


def _manager_period_row(item: BuiltManagerPeriod) -> list:
    """One row for norm.manager_period.

    `is_covered_by_affiliate` starts false and is corrected by a single UPDATE
    once the whole period's cohort has been built — coverage is a statement
    about a filing's neighbours, not about the filing alone.
    """
    scale = item.verdict.scale
    equity_value = sum(p.value for p in item.positions if not p.is_option) * scale
    option_value = sum(p.value for p in item.positions if p.is_option) * scale
    stale_min, stale_max = staleness_bounds(item.period, item.filed_at)

    return [
        item.cik,
        item.period,
        item.manager_name,
        item.filed_at,
        item.resolved.effective_accession,
        list(item.resolved.source_accessions),
        [f"{s.accession}:{s.action}" for s in item.resolved.steps],
        scale,
        item.verdict.method,
        item.verdict.confidence,
        item.verdict.contradicts_convention,
        equity_value,
        option_value,
        equity_value + option_value,
        item.declared_value_total,
        sum(1 for p in item.positions if not p.is_option),
        sum(1 for p in item.positions if p.is_option),
        len(item.resolved.holdings),
        False,
        [],
        stale_min,
        stale_max,
        item.is_confidential_omitted,
        item.is_notice_only,
        list(item.flags),
    ]


def _position_rows(item: BuiltManagerPeriod) -> list[list]:
    if not item.positions:
        return []

    scale = item.verdict.scale
    equity_total = sum(p.value for p in item.positions if not p.is_option)
    basis_by_key = {
        (r.holding.cusip or "", r.holding.put_call): r.value_basis for r in item.option_rows
    }

    rows = []
    for position in item.positions:
        leg = position.put_call.upper() if position.is_option and position.put_call else EQUITY
        identity = issuers.identify_security(
            position.cusip, position.issuer_names, [position.title_of_class]
        )
        value_usd = position.value * scale
        weight = (
            (position.value / equity_total)
            if (not position.is_option and equity_total > 0)
            else None
        )
        implied = units.implied_price(value_usd, position.shares)

        rows.append(
            [
                item.cik,
                item.period,
                position.cusip,
                leg,
                identity.issuer_cusip6,
                identity.issue_code,
                identity.display_name,
                identity.issuer_name,
                identity.title_of_class,
                position.shares,
                value_usd,
                weight,
                position.row_count,
                implied,
                basis_by_key.get((position.cusip, position.put_call))
                if position.is_option
                else None,
                list(position.discretions),
                list(position.other_manager_sequences),
                position.voting_sole,
                position.voting_shared,
                position.voting_none,
                identity.check_digit_valid,
                list(identity.flags),
            ]
        )

    return rows


_POSITION_INSERT = """
        INSERT INTO norm.position (
            cik, period, cusip, leg, issuer_cusip6, issue_code,
            display_name, issuer_name, title_of_class,
            shares, value_usd, weight, row_count, implied_price, option_value_basis,
            discretions, other_manager_seqs, voting_sole, voting_shared, voting_none,
            cusip_check_digit_ok, quality_flags
        )
"""
_POSITION_COLUMNS = 22


def _rebuild_security_master(con: duckdb.DuckDBPyConnection) -> int:
    """Assemble norm.security from every position observed so far."""
    con.execute("DELETE FROM norm.security")
    con.execute(
        """
        INSERT INTO norm.security (
            cusip, issuer_cusip6, issue_code, display_name, issuer_name,
            title_of_class, name_variants, check_digit_ok,
            first_seen_period, last_seen_period, holder_count, quality_flags
        )
        SELECT
            cusip,
            any_value(issuer_cusip6),
            any_value(issue_code),
            mode(display_name),
            mode(issuer_name),
            mode(title_of_class),
            list(DISTINCT display_name),
            bool_and(cusip_check_digit_ok),
            min(period),
            max(period),
            count(DISTINCT cik),
            []::VARCHAR[]
        FROM norm.position
        GROUP BY cusip
        """
    )
    return con.execute("SELECT count(*) FROM norm.security").fetchone()[0]


def _schema_sql() -> str:
    from importlib import resources

    return resources.files("filingscope.store").joinpath("schema_norm.sql").read_text("utf-8")
