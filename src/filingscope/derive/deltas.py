"""Layer 3 §11 — how a manager's book moved between two quarter-end snapshots.

**This module never observes a trade.** A 13F is a photograph of a book on the
last day of a quarter, with no trade dates on it. Every row written here is the
difference between two photographs. The position could have been established or
unwound on any day between them, a position opened and closed inside one quarter
is invisible entirely, and the whole thing is disclosed 45-134 days after the
fact (§16). So the vocabulary throughout is "increased" and "decreased" — never
the language of an observed transaction — and the disclosure lag of the later
snapshot is carried onto every row as a quality flag so a consumer can state it
instead of implying immediacy.

Two corrections have to land *before* a difference means anything, and the order
matters because each fixes a failure the other cannot see.

**§8.6, splits.** NVIDIA's 10-for-1 multiplies every holder's share count on
2024-06-10. Subtract the raw counts and the entire institutional universe reads
as having increased its position by 900% in one quarter — the single most
visible wrong answer this layer can produce. `normalize.splits` infers the
factor from cross-manager consensus plus the implied-price control, with no
vendor calendar; this module runs that scan over the boundary, persists the
verdicts and the fact that the boundary was scanned, and restates the earlier
side before differencing.

**§8.5, identifier changes.** TEEKAY TANKERS redomiciled and its CUSIP moved
Y8565N300 -> G8726X106 with every share converting one-for-one. Keyed on raw
CUSIP that is a 100% exit next to a brand-new position, for every holder, in the
same quarter — the "exits" panel fills with false positives and the "new
positions" panel with phantom initiations. `normalize.identifiers` finds those
from cross-manager consensus too; this module matches on the resolved identity
rather than the filed CUSIP, so the pair collapses into one continued position
carrying `is_identity_change` and the evidence's confidence.

The share basis is the boundary's, never the chain's
-----------------------------------------------------

`docs/KNOWN-ISSUES.md` records the design constraint this module exists under.
`identifiers.SuccessionResolver.share_factor` returns the product of factors to
the *end* of a succession chain, so a security that reverse-splits again in Q4
retro-scales every delta already published for Q1->Q2. Historical answers are
not allowed to move: "how did this position change last quarter" must not change
because of something that happened two quarters later.

So both corrections are scoped to the boundary being built, twice over:

* the succession resolver is built only from edges with
  ``from_period >= prev_period and to_period <= period`` (:func:`boundary_successions`);
* the split calendar is loaded with ``period_after=period`` and read through
  ``SplitCalendar.span(cusip, prev_period, period)``, which chains only actions
  lying inside the span (:func:`boundary_split_factors`).

and the conversion factor for a renamed security is taken as
``share_factor(prev_cusip) / share_factor(cusip)`` within that scoped resolver,
which is invariant to anything appended after `period` even if the scoping were
removed. `tests/test_deltas.py::test_a_later_corporate_action_does_not_move_an_earlier_boundary`
pins all of it.

What a row means
----------------

One row per ``(cik, period, cusip, leg)``. `cusip` is the identity as of the
later snapshot; for an EXITED position there is no later snapshot, so it is the
identifier the position last carried, `shares` is 0, and `prev_cusip` records
what was filed. `prev_shares_raw` is kept alongside `prev_shares_adjusted`
because a correction you cannot audit is a correction you have to take on
trust, and `raw_classification` records what a naive engine reading the filed
share counts would have concluded so `is_split_corrupted` makes the value of the
correction queryable rather than asserted.

Option legs get their own rows and are never merged into the equity leg. Their
`value` is inconsistently premium or notional (§8.4) and often `unknown`, so a
`value_delta_usd` on a PUT or CALL row is not comparable with an equity one.
That is flagged on the row rather than hidden by dropping it.

Affiliate-covered managers (§8.3) are **not** excluded. A covered manager's own
book is still a valid answer on its own page; coverage only matters when summing
across managers, so the flag is carried through for whoever does that.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction
from importlib import resources

import duckdb

from filingscope.config import Settings, get_settings
from filingscope.normalize import identifiers, splits
from filingscope.normalize.identifiers import CusipSuccession, SuccessionResolver
from filingscope.normalize.issuers import cusip6
from filingscope.normalize.splits import (
    ADDED,
    EXITED,
    HELD,
    NEW,
    TRIMMED,
    HolderPosition,
    SplitCalendar,
)

__all__ = [
    "ADDED",
    "EXITED",
    "HELD",
    "NEW",
    "TRIMMED",
    "STALENESS_JOIN_SQL",
    "BoundaryFactor",
    "DeltaBuildReport",
    "boundaries",
    "boundary_resolver",
    "boundary_split_factors",
    "boundary_successions",
    "build",
    "build_all",
    "built_periods",
    "ensure_schema",
    "previous_period",
]

# Rows per multi-row INSERT. `executemany` binds one row per round trip and is
# ~10x slower on wide rows with list-typed columns; the same finding that made
# the Layer 2 build usable applies here, at 2.4M positions a quarter.
_INSERT_CHUNK = 1_000

# Rows buffered before a flush. Bounded because a real boundary produces ~2.5M
# rows and holding them all as Python lists is several gigabytes.
_WRITE_BATCH = 20_000

# Rows pulled from a read stream at a time.
_FETCH_BATCH = 50_000

#: How a consumer recovers the real disclosure lag for a delta row. The lag is a
#: property of the manager-quarter, not of the position, so it lives on
#: `norm.manager_period` and joins losslessly on the delta's primary key prefix.
#: The lag is *also* stamped on every row as a quality flag, because a number
#: nobody joins to is a number nobody states (§16.3).
STALENESS_JOIN_SQL = """
SELECT d.*, m.filed_at, m.staleness_days_min, m.staleness_days_max
FROM mart.position_delta d
JOIN norm.manager_period m USING (cik, period)
"""


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def _schema_sql() -> str:
    return resources.files("filingscope.store").joinpath("schema_norm.sql").read_text("utf-8")


def ensure_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Create the norm/mart tables if they are not there. Idempotent."""
    con.execute(_schema_sql())


# ---------------------------------------------------------------------------
# Period discovery
# ---------------------------------------------------------------------------


def built_periods(con: duckdb.DuckDBPyConnection) -> tuple[date, ...]:
    """Every period with a resolved manager-quarter, oldest first.

    Read from `norm.manager_period` rather than from staging: a period whose
    Layer 2 build has not finished has no manager-quarters, and differencing
    against half a quarter invents exits for every manager not yet written.
    """
    rows = con.execute("SELECT DISTINCT period FROM norm.manager_period ORDER BY period").fetchall()
    return tuple(r[0] for r in rows)


def previous_period(con: duckdb.DuckDBPyConnection, period: date) -> date | None:
    """The nearest built period before `period`, or None if it is the first.

    "Adjacent" means adjacent in what is *built*, not in the calendar. A store
    holding 2025-06-30 and 2026-03-31 and nothing between them still has a
    boundary; it is a three-quarter one, and the row says so.
    """
    row = con.execute(
        "SELECT max(period) FROM norm.manager_period WHERE period < ?", [period]
    ).fetchone()
    return row[0] if row and row[0] is not None else None


def boundaries(con: duckdb.DuckDBPyConnection) -> tuple[tuple[date, date], ...]:
    """Every adjacent (prev_period, period) pair available in the store."""
    periods = built_periods(con)
    return tuple(zip(periods, periods[1:], strict=False))


# ---------------------------------------------------------------------------
# Boundary-scoped corrections
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BoundaryFactor:
    """A share-count rebasing that belongs to exactly one boundary."""

    ratio: Fraction
    confidence: float | None
    label: str

    @property
    def factor(self) -> float:
        return float(self.ratio)


def boundary_successions(
    successions: Iterable[CusipSuccession], prev_period: date, period: date
) -> tuple[CusipSuccession, ...]:
    """Every identifier change known to have completed by `period`.

    The constraint is one-sided, and the asymmetry is the whole point.

    An edge detected on a LATER boundary describes a rename that had not
    happened yet, and letting it through would re-express an already-published
    delta in a basis that did not exist when it was published. Those are
    excluded, which is what keeps a published answer stable.

    An edge detected on an EARLIER boundary describes a rename that has already
    happened, and it stays applicable. Requiring `from_period >= prev_period`
    as well used to drop it, which stranded every straggler: filers routinely
    keep reporting a retired identifier for quarters afterwards — CIK
    0000312069 was still filing Teekay's old CUSIP a year after the change —
    and each of those later boundaries lost the match.

    Applying an older edge cannot invent a share restatement, because
    `_restatement` reads the identifiers AS FILED: a manager who reported the
    retired identifier on both sides of a boundary converted nothing, and is
    restated by nothing.
    """
    return tuple(s for s in successions if s.to_period <= period)


def boundary_resolver(
    con: duckdb.DuckDBPyConnection, prev_period: date, period: date
) -> SuccessionResolver:
    """A resolver that can only see this boundary's identifier changes."""
    stored = identifiers.load_successions(con)
    return identifiers.build_resolver(boundary_successions(stored, prev_period, period))


#: A split verdict the evidence does not more than half support must not silently
#: rewrite a position. The floor is set at the point where the composite score
#: stops favouring the action at all, rather than at a level tuned to the data —
#: though on the 2026Q1 boundary it does isolate exactly one verdict.
#:
#: That one is instructive. FEDERATED HERMES MDT LARGE CAP GROWTH ETF scored
#: 0.394 on a 9/8 shape with 16.7% support across 24 holders, against a next
#: lowest of 0.674. Applied, it restated CIK 0001848237's 9,314 shares as 10,478
#: and called an unchanged position TRIMMED — a sale manufactured out of a
#: verdict whose own evidence was split roughly four ways to twenty.
#: Set when a manager has no prior-period book at all, so every position it
#: reports is NEW by construction rather than by trading. Exported because the
#: display layer must match it exactly: typed as a literal in two places, a
#: rename silently stops `holders` marking these rows and the suite stays green.
FIRST_FILING_FLAG = "manager_absent_from_prev_period_book_is_new_to_the_record"

MIN_SPLIT_CONFIDENCE = 0.5


def boundary_split_factors(
    calendar: SplitCalendar,
    prev_period: date,
    period: date,
    *,
    min_confidence: float = MIN_SPLIT_CONFIDENCE,
) -> tuple[dict[str, BoundaryFactor], tuple[str, ...]]:
    """The §8.6 rebasing for each security over this boundary, and nothing wider.

    Returns `(factors, declined)` — the securities whose verdict fell below
    `min_confidence` are named rather than silently absent, because "no action
    was applied" and "an action was found and rejected" are different facts and
    a caller is entitled to tell them apart.

    `SplitCalendar.span` chains only actions lying inside `[prev_period, period]`,
    so an action recorded for a later quarter — or for a wider span that merely
    ends here — contributes nothing. The confidence reported is the weakest link
    in the chain, because a composed factor is only as believable as its worst
    step, and it is that weakest link the floor is applied to.
    """
    out: dict[str, BoundaryFactor] = {}
    declined: list[str] = []
    for cusip in sorted({a.cusip.strip().upper() for a in calendar.actions}):
        span = calendar.span(cusip, prev_period, period)
        if span.ratio == 1 or not span.actions:
            continue
        confidence = min(a.confidence for a in span.actions)
        if confidence < min_confidence:
            declined.append(cusip)
            continue
        out[cusip] = BoundaryFactor(
            ratio=span.ratio,
            confidence=confidence,
            label="+".join(a.label for a in span.actions),
        )
    return out, tuple(declined)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DeltaBuildReport:
    """What one boundary build did, in numbers that can be checked against the store."""

    period: date
    prev_period: date
    rows: int = 0
    by_classification: dict[str, int] = field(default_factory=dict)
    #: Rows where restating the earlier side changed the verdict a naive engine
    #: reading filed share counts would have reached.
    split_corrupted: int = 0
    #: Rows the succession rule rescued from being an EXIT next to a NEW.
    identity_changes: int = 0
    option_rows: int = 0
    securities_scanned: int = 0
    actions_detected: int = 0
    #: Securities whose §8.6 verdict was found but not applied, because its
    #: confidence fell below the floor. Named rather than silently absent: "no
    #: action" and "an action was rejected" are different facts.
    actions_declined: tuple[str, ...] = ()
    successions_detected: int = 0
    successions_applied: int = 0

    def summary(self) -> str:
        classes = ", ".join(f"{k} {v:,}" for k, v in sorted(self.by_classification.items()))
        return (
            f"{self.prev_period} -> {self.period}: {self.rows:,} position deltas "
            f"({classes}); {self.securities_scanned:,} securities scanned for §8.6, "
            f"{self.actions_detected - len(self.actions_declined)} corporate action(s) applied"
            + (
                f" and {len(self.actions_declined)} declined below the confidence floor"
                if self.actions_declined
                else ""
            )
            + ", "
            f"{self.split_corrupted:,} rows whose classification the split correction changed; "
            f"{self.successions_detected} §8.5 succession(s) on this boundary, "
            f"{self.identity_changes:,} rows rescued from a false EXIT + NEW pair; "
            f"{self.option_rows:,} option-leg rows kept separate from the equity book"
        )


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def build(
    con: duckdb.DuckDBPyConnection,
    *,
    period: date,
    prev_period: date | None = None,
    hold_band_pct: float | None = None,
    detect: bool = True,
    scan_shards: int = 1,
    min_split_confidence: float = MIN_SPLIT_CONFIDENCE,
) -> DeltaBuildReport:
    """Fill `mart.position_delta` for one boundary. Idempotent.

    Re-running replaces the boundary rather than duplicating it: the primary key
    is `(cik, period, cusip, leg)` and carries no `prev_period`, so a period can
    only ever be differenced against one predecessor at a time.

    With `detect=False` the §8.5 and §8.6 scans are skipped and whatever is
    already recorded in `ref.cusip_succession` / `ref.corporate_action` is used.
    That is the mode for rebuilding a boundary from persisted evidence, and it is
    what makes the build reproducible rather than merely repeatable.
    """
    ensure_schema(con)
    if prev_period is None:
        prev_period = previous_period(con, period)
    if prev_period is None:
        raise ValueError(
            f"no built period precedes {period}; a delta needs two snapshots. "
            "norm.manager_period holds "
            f"{[str(p) for p in built_periods(con)] or 'nothing'}"
        )
    if prev_period >= period:
        raise ValueError(
            f"prev_period must precede period, got {prev_period} -> {period}. "
            "A boundary is directional: it restates the earlier count on the later basis."
        )

    band = hold_band_pct if hold_band_pct is not None else _hold_band_pct()
    report = DeltaBuildReport(period=period, prev_period=prev_period)

    if detect:
        report.successions_detected = _detect_successions(con, prev_period, period)
        detected, scanned = _detect_splits(con, prev_period, period, shards=scan_shards)
        report.actions_detected, report.securities_scanned = detected, scanned

    resolver = boundary_resolver(con, prev_period, period)
    factors, declined = boundary_split_factors(
        splits.load_calendar(con, period_after=period),
        prev_period,
        period,
        min_confidence=min_split_confidence,
    )
    report.successions_applied = len(resolver.successions)
    report.actions_declined = declined
    if not detect:
        report.successions_detected = len(resolver.successions)
        report.actions_detected = len(factors) + len(declined)

    manager_flags = _manager_flags(con, prev_period, period)

    con.execute("DELETE FROM mart.position_delta WHERE period = ?", [period])
    _write_rows(
        con,
        prev_period=prev_period,
        period=period,
        resolver=resolver,
        factors=factors,
        manager_flags=manager_flags,
        band=band,
        report=report,
    )
    return report


def build_all(con: duckdb.DuckDBPyConnection, **kwargs: object) -> tuple[DeltaBuildReport, ...]:
    """Build every adjacent boundary the store can support, oldest first."""
    return tuple(
        build(con, period=later, prev_period=earlier, **kwargs)  # type: ignore[arg-type]
        for earlier, later in boundaries(con)
    )


def _hold_band_pct() -> float:
    """`Settings.delta_hold_band_pct`, without requiring SEC credentials.

    Classifying a share change must not depend on a contact User-Agent, which is
    the right rule for anything touching sec.gov and irrelevant to the width of
    the HELD band. Mirrors `splits.default_hold_band_pct`.
    """
    try:
        return get_settings().delta_hold_band_pct
    except Exception:  # noqa: BLE001 - a misconfigured .env must not block Layer 3
        return float(Settings.model_fields["delta_hold_band_pct"].default)


# ---------------------------------------------------------------------------
# Step 2 — §8.6 splits
# ---------------------------------------------------------------------------


def _detect_splits(
    con: duckdb.DuckDBPyConnection, prev_period: date, period: date, *, shards: int = 1
) -> tuple[int, int]:
    """Scan the boundary for share-count rebasings and persist the verdicts.

    Sharded on the CUSIP so a real quarter's 4.8M paired positions do not have
    to be resident at once. The shard key is the security, and the inference is
    per-security, so sharding changes nothing about the answer.

    The scan record is written whatever the scan found: an empty result has to
    be distinguishable from a boundary nobody looked at, or a composed factor
    over a longer span is a guess (`SplitCalendar.span`).
    """
    shards = max(1, shards)
    detected = 0
    scanned = 0
    for shard in range(shards):
        before = _holder_positions(con, prev_period, shard, shards)
        after = _holder_positions(con, period, shard, shards)
        paired = splits.pair_boundary(before, after)
        del before, after
        scanned += len(paired.pairs)
        actions = splits.scan_boundary(paired.pairs, period_before=prev_period, period_after=period)
        detected += splits.record_actions(con, actions)
    splits.record_scan(con, period_before=prev_period, period_after=period, securities=scanned)
    return detected, scanned


def _holder_positions(
    con: duckdb.DuckDBPyConnection, period: date, shard: int, shards: int
) -> list[HolderPosition]:
    """One period's equity book as split-detector input.

    Sourced from `norm.position` rather than from Layer 1, so the §8.1 unit
    verdict, the §8.2 amendment replay and the §8.3 sub-adviser summation are
    already applied — the implied-price control is meaningless if one side of the
    boundary is still filed in thousands. Option legs are excluded: `sshPrnamt`
    there is underlying shares and `value` may be premium or notional (§8.4), so
    neither the ratio nor the price says anything about the issuer.
    """
    sql = (
        "SELECT cik, cusip, shares, value_usd FROM norm.position "
        "WHERE period = ? AND leg = 'EQUITY' AND shares IS NOT NULL AND shares > 0"
    )
    params: list[object] = [period]
    if shards > 1:
        sql += " AND hash(cusip) % ? = ?"
        params += [shards, shard]
    intern = sys.intern
    return [
        HolderPosition(
            cik=intern(r[0]),
            cusip=intern(r[1]),
            shares=float(r[2]),
            value=None if r[3] is None else float(r[3]),
        )
        for r in con.execute(sql, params).fetchall()
    ]


# ---------------------------------------------------------------------------
# Step 3 — §8.5 successions
# ---------------------------------------------------------------------------


def _detect_successions(con: duckdb.DuckDBPyConnection, prev_period: date, period: date) -> int:
    """Detect identifier changes across the boundary and persist them.

    Not shardable the way the split scan is: the evidence *is* the set of
    managers who replaced one identifier with another, so a candidate pair spans
    two different CUSIPs and cannot be partitioned by security.
    """
    before = identifiers.read_positions(con, prev_period)
    after = identifiers.read_positions(con, period)
    found = identifiers.detect_successions(before, after)
    del before, after
    identifiers.store_successions(con, found)
    return len(found)


# ---------------------------------------------------------------------------
# Steps 4 and 5 — match on resolved identity, restate, classify
# ---------------------------------------------------------------------------

_POSITION_SQL = """
SELECT p.cik, p.leg, {ident} AS ident, p.cusip, p.shares, p.value_usd, p.weight,
       p.display_name, p.issuer_cusip6, p.option_value_basis
FROM norm.position p
{join}
WHERE p.period = ?
ORDER BY p.cik, p.leg, ident, p.cusip
"""

_INSERT_SQL = """
INSERT INTO mart.position_delta (
    cik, period, prev_period, cusip, leg, issuer_cusip6, display_name,
    prev_cusip, is_identity_change, succession_confidence,
    split_factor, split_confidence,
    prev_shares_raw, prev_shares_adjusted, shares, share_delta, share_delta_pct,
    prev_value_usd, value_usd, value_delta_usd,
    prev_weight, weight, weight_delta,
    classification, raw_classification, is_split_corrupted, quality_flags
)
"""
_INSERT_COLUMNS = 27


@dataclass(slots=True)
class _Side:
    """One side of a boundary for one (cik, leg, resolved identity)."""

    cusip: str
    cusips: tuple[str, ...]
    shares: int | None
    value: int | None
    weight: float | None
    display_name: str | None
    issuer_cusip6: str | None
    option_value_basis: str | None


def _collapse(rows: list[tuple]) -> _Side:
    """Fold every filed identifier for one resolved identity into one side.

    A manager filing both the old and the new CUSIP in the same quarter is a
    §8.5 straggler, not two positions; the coexistence veto in `identifiers`
    means this is rare, and summing keeps the manager's total intact rather than
    dropping half of it. The reported `cusip` is the one carrying the most
    shares, so the row is keyed on the identifier that dominates the position.
    """
    dominant = max(rows, key=lambda r: (r[4] or 0, r[3]))
    shares = [r[4] for r in rows if r[4] is not None]
    values = [r[5] for r in rows if r[5] is not None]
    weights = [r[6] for r in rows if r[6] is not None]
    return _Side(
        cusip=dominant[3],
        cusips=tuple(sorted({r[3] for r in rows})),
        shares=sum(shares) if shares else None,
        value=sum(values) if values else None,
        weight=sum(weights) if weights else None,
        display_name=dominant[7],
        issuer_cusip6=dominant[8],
        option_value_basis=dominant[9],
    )


def _write_rows(
    con: duckdb.DuckDBPyConnection,
    *,
    prev_period: date,
    period: date,
    resolver: SuccessionResolver,
    factors: dict[str, BoundaryFactor],
    manager_flags: dict[str, tuple[str, ...]],
    band: float,
    report: DeltaBuildReport,
) -> None:
    """Stream both snapshots, merge on resolved identity, and write the deltas.

    Both read streams get their own `con.cursor()`. DuckDB invalidates a pending
    result when a write happens on the same connection, and the failure is
    silent: the scan simply stops early and the build reports success on a
    fraction of the data. See AGENTS.md.
    """
    mapping = _forward_mapping(resolver)
    prev_stream = _grouped(_read_positions(con.cursor(), prev_period, mapping))
    cur_stream = _grouped(_read_positions(con.cursor(), period, mapping))

    buffer: list[list] = []
    for key, prev_rows, cur_rows in _merge(prev_stream, cur_stream):
        cik, leg, ident = key
        row = _delta_row(
            cik=cik,
            leg=leg,
            ident=ident,
            prev=_collapse(prev_rows) if prev_rows else None,
            cur=_collapse(cur_rows) if cur_rows else None,
            prev_period=prev_period,
            period=period,
            resolver=resolver,
            factors=factors,
            manager_flags=manager_flags,
            band=band,
            report=report,
        )
        buffer.append(row)
        if len(buffer) >= _WRITE_BATCH:
            _bulk_insert(con, buffer)
            buffer.clear()
    _bulk_insert(con, buffer)


def _forward_mapping(resolver: SuccessionResolver) -> tuple[tuple[str, str], ...]:
    """`filed cusip -> identity as of the later snapshot`, for this boundary only."""
    olds = {s.old_cusip.upper() for s in resolver.successions}
    return tuple(sorted((old, resolver.current(old)) for old in olds))


def _read_positions(
    cur: duckdb.DuckDBPyConnection, period: date, mapping: Sequence[tuple[str, str]]
) -> Iterator[tuple]:
    """One period's positions, ordered by (cik, leg, resolved identity, cusip).

    The mapping is inlined as a bound VALUES list rather than a temp table
    because temp tables are per-connection and this runs on a cursor of its own.
    It is tiny — a real quarter produces a few dozen successions.
    """
    params: list[object] = []
    if mapping:
        tuples = ",".join(["(?,?)"] * len(mapping))
        join = f"LEFT JOIN (VALUES {tuples}) AS m(old_cusip, new_cusip) ON m.old_cusip = p.cusip"
        ident = "COALESCE(m.new_cusip, p.cusip)"
        for old, new in mapping:
            params += [old, new]
    else:
        join, ident = "", "p.cusip"
    params.append(period)
    result = cur.execute(_POSITION_SQL.format(ident=ident, join=join), params)
    while True:
        rows = result.fetchmany(_FETCH_BATCH)
        if not rows:
            return
        yield from rows


def _grouped(rows: Iterable[tuple]) -> Iterator[tuple[tuple[str, str, str], list[tuple]]]:
    """Fold an ordered row stream into (cik, leg, ident) groups."""
    key: tuple[str, str, str] | None = None
    batch: list[tuple] = []
    for row in rows:
        this = (row[0], row[1], row[2])
        if this != key:
            if key is not None:
                yield key, batch
            key, batch = this, []
        batch.append(row)
    if key is not None:
        yield key, batch


_SENTINEL: tuple[str, str, str] = ("￿", "￿", "￿")


def _merge(
    left: Iterator[tuple[tuple[str, str, str], list[tuple]]],
    right: Iterator[tuple[tuple[str, str, str], list[tuple]]],
) -> Iterator[tuple[tuple[str, str, str], list[tuple], list[tuple]]]:
    """Full outer merge-join of two streams ordered by the same key.

    Both sides are ordered by DuckDB with identical `ORDER BY` clauses, so the
    comparison here never re-sorts and cannot disagree with the database about
    collation.
    """
    lk, lv = next(left, (_SENTINEL, []))
    rk, rv = next(right, (_SENTINEL, []))
    while lk is not _SENTINEL or rk is not _SENTINEL:
        if lk == rk:
            yield lk, lv, rv
            lk, lv = next(left, (_SENTINEL, []))
            rk, rv = next(right, (_SENTINEL, []))
        elif lk < rk:
            yield lk, lv, []
            lk, lv = next(left, (_SENTINEL, []))
        else:
            yield rk, [], rv
            rk, rv = next(right, (_SENTINEL, []))


def _restatement(
    prev_filed: str,
    cur_filed: str,
    resolver: SuccessionResolver,
    factors: dict[str, BoundaryFactor],
) -> tuple[Fraction, float | None, tuple[str, ...]]:
    """The factor putting the earlier share count on this boundary's basis.

    Both arguments are identifiers **as filed**, never the resolved key. A
    manager who reported the retired identifier in both quarters restated
    nothing, so nothing may be restated for them; one who reported the old
    identifier and then the new one was paid an exchange ratio and has to be.
    The resolver can tell those apart only if it is asked about what was
    actually filed.

    Two sources, and exactly one of them applies to any given row. They are
    **alternatives, not factors to multiply**, because when both fire they are
    two measurements of one event and multiplying squares the correction:

    * §8.5 — when the identifiers differ, the exchange ratio the switching
      cohort agreed on. It is measured end to end, from what they filed under
      the old identifier to what they filed under the new one, so it already
      contains every rebasing that happened in between. LAM RESEARCH
      512807108 -> 512807306 is a 10-for-1 split and a CUSIP change at once, and
      this one number covers both.
    * §8.6 — otherwise, a rebasing detected under the identifier the manager
      filed on both sides. The split detector pairs on `(cik, cusip)`, so this
      is the number for a manager whose identifier did not move.

    Measured on the real 2025-12-31 -> 2026-03-31 boundary: AstraZeneca's ADR
    046353108 carries a detected 1-for-2 (from the 50 managers who kept filing
    it) *and* a succession to the ordinary line G0593M107 at a conversion of
    0.4999 (from the 1,014 who moved). Multiplying them restates a switcher's
    48,643,827 ADRs as 12,158,560 instead of 24,321,914 and turns a decreased
    position into an increased one, for every holder of the name.

    The §8.5 factor is taken as `share_factor(prev) / share_factor(current)`
    rather than `share_factor(prev)` alone. Within a boundary-scoped resolver
    the two are equivalent, but the ratio form is additionally invariant to any
    edge appended after this boundary — the constraint in
    `docs/KNOWN-ISSUES.md` restated as arithmetic.
    """
    flags: list[str] = []
    action = factors.get(prev_filed)

    if prev_filed != cur_filed and resolver.edge_between(prev_filed, cur_filed) is not None:
        conversion = resolver.share_factor(prev_filed) / resolver.share_factor(cur_filed)
        ratio = Fraction(conversion).limit_denominator(10**6)
        if ratio != 1:
            flags.append(f"identity_conversion_factor_{conversion:g}")
        flags.append(f"succession_applied_{prev_filed}_to_{cur_filed}")
        if action is not None:
            # Kept visible: the §8.6 verdict for the retired identifier exists
            # and was deliberately not applied on top.
            flags.append(f"identity_conversion_supersedes_split_{action.label}")
        return ratio, None, tuple(flags)

    if action is not None:
        flags.append(f"split_adjusted_{action.label}")
        return action.ratio, action.confidence, tuple(flags)
    return Fraction(1), None, ()


def _delta_row(
    *,
    cik: str,
    leg: str,
    ident: str,
    prev: _Side | None,
    cur: _Side | None,
    prev_period: date,
    period: date,
    resolver: SuccessionResolver,
    factors: dict[str, BoundaryFactor],
    manager_flags: dict[str, tuple[str, ...]],
    band: float,
    report: DeltaBuildReport,
) -> list:
    """Build one `mart.position_delta` row and update the running report."""
    assert prev is not None or cur is not None

    stale_filing: str | None = None
    if cur is not None:
        # The resolved identity, which is what the schema asks `cusip` to be.
        # Normally it is the identifier the manager actually filed; it differs
        # only for a straggler still reporting a retired one after the change,
        # which is common enough to matter — CIK 0000312069 was still filing
        # Y8565N300 a year after Teekay's redomiciliation. Keying that row on
        # what it says would put one manager's position under a dead identifier
        # while every other holder's sits under the live one.
        cusip = ident
        issuer_cusip6 = cusip6(ident) if ident != cur.cusip else cur.issuer_cusip6
        display_name = cur.display_name
        if ident != cur.cusip:
            stale_filing = cur.cusip
    else:
        # No later snapshot, so there is no current identifier for the position.
        # The honest key is the identifier it last carried.
        assert prev is not None
        cusip = prev.cusip
        issuer_cusip6 = prev.issuer_cusip6
        display_name = prev.display_name

    prev_cusip = prev.cusip if prev is not None else None
    ratio, split_confidence, factor_flags = (
        _restatement(prev_cusip, cur.cusip if cur is not None else prev_cusip, resolver, factors)
        if prev_cusip is not None
        else (Fraction(1), None, ())
    )

    # True when the earlier side was filed under something other than the key
    # this row carries — the §8.5 rewrite, made auditable. It is a statement
    # about the *security's* identity, not about whether this manager switched:
    # a straggler still filing the retired identifier gets the flag and the
    # confidence, and is restated by nothing, because they converted nothing.
    is_identity_change = prev_cusip is not None and prev_cusip != cusip
    succession_confidence: float | None = None
    if is_identity_change:
        assert prev_cusip is not None
        edge = resolver.edge_between(prev_cusip, cusip)
        succession_confidence = edge.confidence if edge is not None else None

    flags: list[str] = list(manager_flags.get(cik, ()))
    flags.extend(factor_flags)
    if prev is not None and len(prev.cusips) > 1:
        flags.append("multiple_predecessor_identifiers_" + "_".join(prev.cusips))
    if cur is not None and len(cur.cusips) > 1:
        flags.append("multiple_current_identifiers_" + "_".join(cur.cusips))
    if stale_filing is not None:
        flags.append(f"filed_retired_identifier_{stale_filing}_at_period")
    if leg != "EQUITY":
        # §8.4 — an option row's `value` is premium for some filers and notional
        # for others, and `unknown` whenever the manager holds no equity in the
        # name to calibrate against. The share change is still meaningful; the
        # value change is not comparable with an equity one.
        flags.append("option_leg_value_delta_not_comparable_to_equity")
        basis = (cur or prev).option_value_basis  # type: ignore[union-attr]
        if basis:
            flags.append(f"option_value_basis_{basis}")

    prev_shares = prev.shares if prev is not None else None
    shares = cur.shares if cur is not None else None

    if (prev_shares or 0) <= 0 and (shares or 0) <= 0:
        # Neither side reports a share count — a value-only row, or one whose
        # `sshPrnamt` did not coerce (§ coercion never raises). There is no
        # change to measure, so say so rather than invent one.
        classification = raw_classification = HELD
        prev_adjusted = prev_shares
        share_delta: int | None = None
        share_delta_pct: float | None = None
        is_split_corrupted = False
        flags.append("no_share_count_on_either_side")
    else:
        verdict = splits.classify_delta(
            prev_shares if prev is not None else None,
            shares if cur is not None else None,
            factor=ratio,
            hold_band_pct=band,
        )
        classification = verdict.classification
        raw_classification = verdict.raw_classification
        is_split_corrupted = verdict.split_corrupted
        prev_adjusted = _as_int(verdict.shares_before_adjusted)
        # Derive the delta from the ROUNDED restatement rather than rounding the
        # unrounded one separately. Both come from the same value — 73,299 x 1.5
        # is 109,948.5 — and rounding each independently leaves them disagreeing
        # by a share, so the identity the schema states
        # (`share_delta = shares - prev_shares_adjusted`) fails on 147 real rows.
        # The classification is unaffected: it is decided on the ratio, which
        # moves by well under a thousandth of a percent.
        if prev_adjusted is not None and shares is not None:
            share_delta = shares - prev_adjusted
        else:
            share_delta = _as_int(verdict.share_delta)
        share_delta_pct = verdict.share_delta_pct
        if classification == EXITED:
            # The position is gone; `shares = 0` is the fact, and `prev_cusip`
            # carries what it was filed under.
            shares = 0
        if prev is not None and prev_shares is None:
            flags.append("prev_share_count_missing")

    prev_value = prev.value if prev is not None else None
    value = cur.value if cur is not None else None
    value_delta = None if prev_value is None or value is None else value - prev_value
    prev_weight = prev.weight if prev is not None else None
    weight = cur.weight if cur is not None else None
    weight_delta = None if prev_weight is None or weight is None else weight - prev_weight

    report.rows += 1
    report.by_classification[classification] = report.by_classification.get(classification, 0) + 1
    if is_split_corrupted:
        report.split_corrupted += 1
    if is_identity_change:
        report.identity_changes += 1
    if leg != "EQUITY":
        report.option_rows += 1

    return [
        cik,
        period,
        prev_period,
        cusip,
        leg,
        issuer_cusip6,
        display_name,
        prev_cusip,
        is_identity_change,
        succession_confidence,
        float(ratio),
        split_confidence,
        prev_shares,
        prev_adjusted,
        shares,
        share_delta,
        share_delta_pct,
        prev_value,
        value,
        value_delta,
        prev_weight,
        weight,
        weight_delta,
        classification,
        raw_classification,
        is_split_corrupted,
        flags,
    ]


def _as_int(value: float | None) -> int | None:
    return None if value is None else int(round(value))


def _manager_flags(
    con: duckdb.DuckDBPyConnection, prev_period: date, period: date
) -> dict[str, tuple[str, ...]]:
    """Per-manager context every one of that manager's delta rows carries.

    Two things a consumer cannot recover from the delta alone:

    * **§16 disclosure lag.** A change between two snapshots became public when
      the later one was filed, 45-134 days after the quarter it describes. The
      lag is stamped on the row so a page showing it can state the real staleness
      instead of implying immediacy; `STALENESS_JOIN_SQL` recovers the full
      fields, including the earlier snapshot's.
    * **Whether the manager filed at all.** A manager who stopped filing, or
      filed a 13F-NT, produces a full book of EXITED rows that are not exits.
      That is the §8.8 failure read one layer up, and it is flagged rather than
      silently suppressed — the positions really did leave the record.
    """
    rows = con.execute(
        "SELECT cik, period, staleness_days_min, staleness_days_max, "
        "       is_notice_only, is_covered_by_affiliate "
        "FROM norm.manager_period WHERE period IN (?, ?)",
        [prev_period, period],
    ).fetchall()
    later = {r[0]: r for r in rows if r[1] == period}
    earlier = {r[0] for r in rows if r[1] == prev_period}

    out: dict[str, tuple[str, ...]] = {}
    for cik in set(later) | earlier:
        flags: list[str] = []
        row = later.get(cik)
        if row is None:
            flags.append("manager_absent_from_period_positions_left_the_record")
        else:
            lo = "?" if row[2] is None else row[2]
            hi = "?" if row[3] is None else row[3]
            if row[2] is None and row[3] is None:
                flags.append("disclosure_lag_unknown")
            else:
                flags.append(f"disclosure_lag_days_{lo}_to_{hi}")
            if row[4]:
                flags.append("manager_filed_notice_only_at_period")
            if row[5]:
                # §8.3 — still a valid book on its own page; excluded only when
                # summing across managers, which is not this layer's job.
                flags.append("manager_covered_by_affiliate")
        if cik not in earlier:
            flags.append(FIRST_FILING_FLAG)
        out[cik] = tuple(flags)
    return out


def _bulk_insert(con: duckdb.DuckDBPyConnection, rows: list[list]) -> None:
    """Insert with multi-row VALUES clauses; full chunks reuse identical SQL."""
    if not rows:
        return
    placeholder = "(" + ",".join("?" * _INSERT_COLUMNS) + ")"
    for start in range(0, len(rows), _INSERT_CHUNK):
        batch = rows[start : start + _INSERT_CHUNK]
        sql = _INSERT_SQL + " VALUES " + ",".join([placeholder] * len(batch))
        con.execute(sql, [v for row in batch for v in row])
