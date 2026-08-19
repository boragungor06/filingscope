"""§8.6 — split-corrupted share deltas, and how to find splits without a calendar.

A 13F reports the raw share count held at quarter end and never restates an
earlier quarter. So when an issuer splits its stock, every holder's next filing
shows a share count multiplied by the split factor, and a delta engine that
subtracts raw counts reports the entire institutional universe as buyers.

NVIDIA's 10-for-1 (effective 2024-06-10) is the reference case. SoftBank Group
(CIK 0001065521) reported CUSIP 67066G104 in both quarters:

    2024-03-31  acc 0001062993-24-010266   1,051,232 SH    $  949,851,186
    2024-06-30  acc 0001062993-24-015034  10,512,320 SH    $1,298,692,013

Raw, that is +900% and reads as ADDED. Split-adjusted it is exactly zero shares
traded — SoftBank did nothing. Twenty of SoftBank's other positions are
byte-identical across the two filings, so there is no portfolio-wide rebasing to
blame; only NVDA moved, and it moved by exactly 10.

The tell that separates a split from a purchase sits inside the row itself.
`value` is a dollar amount, and a split is dollar-neutral: the share count
multiplies while the value only tracks the market. So the implied price
(§8.1 `implied_price`) *divides* by the split factor across the boundary —
903.56 to 123.54 here, which is 1/10 of the price times the quarter's real
+36.7% move. A manager who genuinely bought 9x more stock would show value
scaling *with* shares and an implied price that barely moves.

Detection here uses no split calendar, because a hardcoded calendar goes stale
and covers only the names someone remembered to add. Two signals from the
filings themselves do the work:

1.  **Cross-manager consensus.** A split hits every holder identically, so the
    per-manager share ratios across a period boundary pile up on one simple
    rational number. In the real 2024-03-31 -> 2024-06-30 boundary, 3,973
    managers held NVDA in both quarters, their median share ratio was 10.0038,
    and only 0.6% of them reported an unchanged raw count. Compare a security
    where managers merely bought: the ratios spread continuously and the spike
    sits at 1.0, where the managers who did nothing are.

2.  **The implied-price control.** Given a candidate factor f, the population's
    median implied-price ratio times f is what the security's split-adjusted
    price did over the quarter. For NVDA that is 0.1367 x 10 = 1.367, a
    believable quarter. Leaving the factor uncorrected instead claims the price
    collapsed 86% while every institution bought ten times more of it. The
    candidate factor is only accepted when it makes the price move *more*
    plausible than doing nothing, which is what stops a buying wave whose value
    column scaled with its share counts from being read as a corporate action.
    It cannot do more than that; see "What this cannot do" below.

3.  **Whole-population rebasing.** An issuer rebases *every* holder, so almost
    nobody can still be sitting on the old basis. A coordinated purchase leaves
    the managers who did not participate exactly where they were. Measured on
    the real 2024Q1->Q2 boundary: across all twelve detected actions 0.0-17.4%
    of holders were still near the pre-boundary basis (NVDA 1.8%, CMG 1.2%),
    while of the 250 securities that reached a candidate and were rejected the
    median carried 25.0% and 120 carried more.

All three are required. Each alone has a failure mode: consensus alone cannot
tell a split from an index-driven rebalance that many managers followed, the
price control alone cannot recover the factor — and, as below, cannot reject a
purchase into an inversely-moving price — and a rebased population alone says
nothing about which factor did the rebasing.

What this cannot do
-------------------

**A 2-for-1 split and a universal doubling into a halved price are the same two
columns.** The implied-price control compares "the price move you must believe
if the raw counts are real" against "the price move once the factor is removed",
and that comparison is at its most favourable exactly when the price moved
inversely to the share count — which is also what a dilutive secondary or an
index-weight rebalance into a falling price looks like. This is not a tuning
problem: on the real boundary the seven genuine 2-for-1s show raw implied-price
ratios of 0.46-0.58, indistinguishable in magnitude from an ordinary quarterly
decline. So the price column is only *decisive* when the unadjusted reading is
itself extreme (NVDA 0.137, CMG 0.022). When it is not, the action carries
`price_column_cannot_exclude_a_coordinated_purchase` and earns proportionally
less confidence, and signal 3 above — not the value column — is what rejects the
purchase. A security where *every* holder scales by the same factor while the
price moves inversely by exactly that factor cannot be resolved from 13F alone,
and is documented here rather than guessed at.

**Stock dividends below 10% are invisible.** The candidate space carries the
(n+1)/n shapes an issuer actually declares — 11/10, 9/8, 6/5, 5/4 — because a
10% stock dividend is an ordinary US bank and REIT action and the shape filter
alone would have missed every one of them. It stops there: a candidate at 21/20
would claim every median between 1.029 and 1.071, which is what an ordinary
quarter of accumulation looks like. So a 5% dividend is reported as ADDED for
every holder, and that is a stated decline rather than a wrong factor.

**Coverage is not the same as absence.** `SplitCalendar` distinguishes "no
action over this span" from "this span was never scanned"; see `SplitCalendar.span`.

Inferred actions are written to `ref.corporate_action` with the evidence that
produced them — holder counts, cluster tightness, both price hypotheses — so a
factor can be argued with instead of merely trusted. The boundaries that were
scanned are written to `ref.corporate_action_scan`, so a span with no action can
be told apart from a span nobody looked at.
"""

from __future__ import annotations

import math
import statistics
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date
from fractions import Fraction
from functools import lru_cache
from math import gcd

import duckdb
from pydantic import ValidationError

from filingscope.config import Settings, get_settings
from filingscope.normalize.units import implied_price
from filingscope.parse.models import Holding

# --- action types ---------------------------------------------------------

SPLIT = "SPLIT"
REVERSE_SPLIT = "REVERSE-SPLIT"
NO_ACTION = "NONE"

# --- delta classes (§11 "Delta classification") ---------------------------

NEW = "NEW"
ADDED = "ADDED"
HELD = "HELD"
TRIMMED = "TRIMMED"
EXITED = "EXITED"

# --- shape of a plausible corporate-action ratio --------------------------

# A split ratio is a small rational by construction. One side is almost always
# 1 (10-for-1, 1-for-30); when it is not, both sides are tiny (3-for-2, 5-for-4).
# Ratios like 149/99 — which is what a quarter of ordinary accumulation looks
# like when you snap it — are not corporate actions and are excluded by shape
# before any statistics are computed.
MAX_SIDE = 200
MAX_MINOR_SIDE = 5

# The one family that rule misses: a stock dividend of one new share for every
# n held is (n+1)/n. A 10% dividend (11/10) and a 12.5% one (9/8) are ordinary US
# bank and REIT actions and neither has a minor side of 5 or less, so they are
# generated too — forward only, because no issuer declares a 20-for-21 "reverse
# dividend" and admitting the inverses would let ordinary trimming snap.
#
# The family stops at n = 10 because of the snap tolerance, not because smaller
# dividends do not exist. A candidate at 21/20 claims every median between 1.029
# and 1.071 — which is what an ordinary quarter of accumulation looks like — so
# admitting it would buy 5% stock dividends at the price of calling ordinary
# buying a corporate action. Dividends of 5% and below are therefore a declared
# blind spot of this module, tested as such, not a wrong answer.
MAX_STOCK_DIVIDEND_SIDE = 10

# How far the observed median may sit from the candidate rational and still be
# treated as that ratio. Wide enough for a boundary where some holders traded on
# top of the split, tight enough that it is still a specific claim.
SNAP_TOLERANCE = 0.02

# How dearly a complicated ratio is charged when ranking candidates, in units of
# the snap tolerance per natural log of (numerator + denominator). Complexity is
# scored on the *order of magnitude* of the sides, which is what makes 1/30 beat
# 5/151 (a 1.6-log gap) while 100 still beats 99 (a 0.01-log gap). See
# `snap_to_simple_ratio`; the working range for this constant is roughly
# 0.15 to 50, and the tests pin both ends of it.
SIMPLICITY_WEIGHT = 1.0

# Median ratios inside this band of 1.0 mean nothing happened.
NO_ACTION_BAND = 0.02

# --- consensus thresholds -------------------------------------------------

# Fewer holders than this and "consensus" is a word for coincidence.
MIN_HOLDERS = 8
MIN_SUPPORTING_HOLDERS = 4

# A holder supports the candidate when their own ratio is within this of it.
CLUSTER_TOLERANCE = 0.01

# Measured on the real 2024Q1->2024Q2 boundary: securities that split carry
# 15-31% of holders inside +/-1% of the factor (NVDA 15.4%, CMG 50-for-1 24.0%,
# Amphenol 2-for-1 25.6%). Securities that merely rallied carry 2-4% at their
# median and their spike is at 1.0 instead.
MIN_SUPPORT_SHARE = 0.10

# The spike at the candidate must also beat the spike at 1.0 — the managers who
# did nothing. Split boundaries invert that ratio spectacularly (NVDA 15.4% vs
# 0.6%); a buying wave does not (2.4% vs 9.1%).
MIN_SUPPORT_DOMINANCE = 2.0

# --- whole-population rebasing -------------------------------------------

# A holder is still "on the old basis" when its ratio sits within this fraction
# of the log-distance from 1.0 to the candidate — a band that narrows with the
# factor, so it never swallows the candidate cluster itself.
OLD_BASIS_BAND_FRACTION = 1.0 / 3.0

# An issuer rebases everyone, so this population may not still be sitting at the
# pre-boundary count. Measured on the real 2024Q1->Q2 boundary: the twelve true
# actions run 0.0-17.4% (NVDA 1.8%, CMG 1.2%, the 6-for-5 stock dividend 11.2%),
# and of the 250 securities that reached a candidate and were rejected the median
# carried 25.0%. This is the gate that rejects a coordinated purchase into an
# inversely-moving price, which the implied-price control provably cannot (see
# the module docstring). On that boundary it has no *unique* reach — the support
# gates already rejected all 120 securities that exceed it — so it is a guard
# against the thinly-held case the price column cannot judge, not a filter that
# carries the production census.
MAX_OLD_BASIS_SHARE = 0.25

# --- implied-price control ------------------------------------------------

# Minimum priced pairs before the price control can say anything.
MIN_PRICED_PAIRS = 4

# Split-adjusted quarterly price moves outside this band are not believable even
# for a collapsing micro-cap, and reject the candidate outright. It is wide on
# purpose: reverse splits happen to securities that have already lost 80%.
#
# What actually walks into it is an unresolved §8.1 scale error: when one side of
# the boundary is still filed in thousands, every implied price on that side is
# off by 1000x, the improvement test is delighted (removing the factor always
# moves an absurd ratio closer to 1.0) and only this band notices that the
# resulting price move is impossible. It rejected 0 of the 8,393 real securities
# on the 2024Q1->Q2 boundary because that boundary is post-2023 and internally
# consistent — it is a guard on the input, not a discriminator.
PRICE_MOVE_MIN = 0.05
PRICE_MOVE_MAX = 20.0

# The candidate must explain the price move strictly better than leaving shares
# raw. The margin is small on purpose: it only exists so a tie is not decided by
# float noise. A larger margin would demand evidence the data cannot supply for
# small factors — a 3-for-2 in a quarter when the stock also rose 20% moves the
# implied price only from 0.80 to 1.20, and that is still the right answer.
PRICE_IMPROVEMENT_MARGIN = 0.02

# How far the *unadjusted* implied price must move before the price column is
# evidence rather than arithmetic. Inside a 3x quarterly move the do-nothing
# reading is an ordinary quarter, so "everyone bought f times more while the
# price fell by 1/f" explains the same two columns as the split does and the
# control cannot choose between them. Beyond it the do-nothing reading is a
# collapse nobody was buying into. On the real boundary this separates NVDA
# (0.137) and CMG (0.022) from the 2-for-1s (0.46-0.58).
PRICE_DECISIVE_MOVE = 3.0

# Confidence saturation points. Evidence beyond these adds nothing.
STRONG_HOLDER_COUNT = 50
STRONG_SUPPORT_SHARE = 0.25
STRONG_DOMINANCE = 5.0
# Without the price control the consensus is unopposed by any within-row
# evidence, so it never earns full confidence.
UNPRICED_CONFIDENCE_CAP = 0.6

# Below this many holders the verdict is real but thin, and says so.
THIN_CONSENSUS_HOLDERS = 30


# ---------------------------------------------------------------------------
# Candidate ratios
# ---------------------------------------------------------------------------


@lru_cache(maxsize=8)
def simple_ratio_candidates(
    max_side: int = MAX_SIDE,
    max_minor_side: int = MAX_MINOR_SIDE,
    max_stock_dividend_side: int = MAX_STOCK_DIVIDEND_SIDE,
) -> tuple[Fraction, ...]:
    """Every plausibly-shaped corporate-action ratio, generated, not listed.

    A table of known splits goes stale the day it is written and covers only
    large caps. The *shape* of a split ratio does not go stale: coprime, one
    side small, and never 1:1. Two shapes qualify:

    * a split or reverse split — `major/minor` or `minor/major` with the minor
      side no larger than `max_minor_side` (10-for-1, 1-for-30, 3-for-2, 5-for-4);
    * a stock dividend — `(n+1)/n`, one new share for every n held, where the
      declared rate `100/n` is a whole or half percent (10%, 12.5%, 20%, 25%),
      which is how a board words one. Forward only: an issuer never declares
      20-for-21, and admitting the inverse would let an ordinary quarter of
      trimming snap onto a ratio.
    """
    out: set[Fraction] = set()
    for major in range(1, max_side + 1):
        for minor in range(1, max_minor_side + 1):
            if gcd(major, minor) != 1 or major == minor:
                continue
            out.add(Fraction(major, minor))
            out.add(Fraction(minor, major))
    for n in range(1, max_stock_dividend_side + 1):
        if 200 % n == 0:
            out.add(Fraction(n + 1, n))
    return tuple(sorted(out))


@lru_cache(maxsize=8)
def _candidate_index(
    max_side: int, max_minor_side: int, max_stock_dividend_side: int
) -> tuple[tuple[float, ...], tuple[Fraction, ...]]:
    fractions = simple_ratio_candidates(max_side, max_minor_side, max_stock_dividend_side)
    return tuple(float(f) for f in fractions), fractions


def snap_to_simple_ratio(
    value: float,
    *,
    tolerance: float = SNAP_TOLERANCE,
    max_side: int = MAX_SIDE,
    max_minor_side: int = MAX_MINOR_SIDE,
    max_stock_dividend_side: int = MAX_STOCK_DIVIDEND_SIDE,
    simplicity_weight: float = SIMPLICITY_WEIGHT,
) -> Fraction | None:
    """The most plausible candidate ratio within `tolerance` of `value`, or None.

    Plausibility trades fit against complexity, because neither alone survives
    real data:

    * *Nearest* is wrong at small factors. The median share ratio for CUSIP
      654110105 across the 2024Q1->2024Q2 boundary is 0.033143 and its nearest
      candidate is 5/151, which no issuer has ever declared; 1/30 is 0.6% away
      and is an ordinary 1-for-30 reverse split.
    * *Simplest* is wrong at large factors, and silently. Every candidate near a
      large N has a neighbour one integer smaller, so ranking on
      numerator + denominator shaves the large side off every ratio at or beyond
      50:1 — an exact 100-for-1 median snaps to 99, an exact 1-for-50 to 1/49.
      Large reverse splits are routine among distressed micro-caps, so that is a
      wrong answer on real filings, not a corner case.

    Charging complexity by `log(numerator + denominator)` separates the two: the
    gap from 1/30 to 5/151 is 1.6 logs and dominates any fit inside the
    tolerance, while the gap from 99 to 100 is 0.01 logs and cannot outweigh a
    1% error. The cost is `error / tolerance + simplicity_weight * log(sides)`,
    so an exact candidate wins unless a materially simpler one also fits.
    """
    if not value or value <= 0 or not math.isfinite(value):
        return None
    floats, fractions = _candidate_index(max_side, max_minor_side, max_stock_dividend_side)
    lo = bisect_left(floats, value / (1.0 + tolerance))
    hi = bisect_right(floats, value / (1.0 - tolerance)) if tolerance < 1.0 else len(floats)
    best: Fraction | None = None
    best_cost = math.inf
    for i in range(lo, hi):
        error = abs(value / floats[i] - 1.0)
        if error > tolerance:
            continue
        f = fractions[i]
        cost = error / tolerance + simplicity_weight * math.log(f.numerator + f.denominator)
        if cost < best_cost:
            best, best_cost = f, cost
    return best


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HolderPosition:
    """One manager's total position in one security at one period end.

    Sub-adviser lots are already summed here (§8.3, within-filing duplicates):
    a manager who reports the same CUSIP on four rows still gets one vote.
    """

    cik: str
    cusip: str
    shares: float
    value: float | None = None


@dataclass(frozen=True, slots=True)
class HolderPair:
    """One manager's before/after view of one security across a boundary."""

    cik: str
    cusip: str
    shares_before: float
    shares_after: float
    value_before: float | None = None
    value_after: float | None = None

    @property
    def share_ratio(self) -> float | None:
        if self.shares_before <= 0 or self.shares_after <= 0:
            return None
        return self.shares_after / self.shares_before

    @property
    def price_before(self) -> float | None:
        return implied_price(self.value_before, self.shares_before)

    @property
    def price_after(self) -> float | None:
        return implied_price(self.value_after, self.shares_after)

    @property
    def price_ratio(self) -> float | None:
        """How this manager's own implied price moved.

        Both prices are struck at quarter end from the same closing marks, so
        this is a property of the security rather than of the manager — which is
        why it works as a per-manager check on a population-level claim.
        """
        before, after = self.price_before, self.price_after
        if before is None or after is None or before <= 0:
            return None
        return after / before

    def adjusted_price_move(self, factor: float) -> float | None:
        """What the price did once `factor` is taken out of the share count."""
        ratio = self.price_ratio
        return None if ratio is None else ratio * factor


def positions_from_holdings(
    cik: str, holdings: Iterable[Holding], *, value_scale: int = 1
) -> tuple[HolderPosition, ...]:
    """Aggregate one filing's infotable into one position per CUSIP.

    Option rows are dropped (§8.4 — `sshPrnamt` there is underlying shares and
    `value` may be premium or notional, so neither the ratio nor the implied
    price means anything) and so are PRN rows, which are priced per unit of face
    value. `value_scale` applies the §8.1 unit verdict; ratios are scale-free,
    but the price control is not if the two sides were filed at different
    scales.
    """
    shares: dict[str, float] = {}
    values: dict[str, float] = {}
    for h in holdings:
        if h.is_option or not h.cusip:
            continue
        if (h.ssh_prnamt_type or "SH").upper() != "SH":
            continue
        if h.ssh_prnamt is None or h.ssh_prnamt <= 0:
            continue
        cusip = h.cusip.strip().upper()
        shares[cusip] = shares.get(cusip, 0.0) + float(h.ssh_prnamt)
        if h.value_raw is not None and h.value_raw > 0:
            values[cusip] = values.get(cusip, 0.0) + float(h.value_raw) * value_scale
    return tuple(
        HolderPosition(cik=cik, cusip=cusip, shares=total, value=values.get(cusip))
        for cusip, total in sorted(shares.items())
    )


@dataclass(frozen=True, slots=True)
class PairedBoundary:
    """Matched positions across one boundary, plus what had to be thrown away."""

    pairs: dict[str, tuple[HolderPair, ...]]
    ambiguous_filers: tuple[tuple[str, str], ...] = ()

    @property
    def ambiguous_cusips(self) -> frozenset[str]:
        return frozenset(cusip for _, cusip in self.ambiguous_filers)


def pair_positions(
    before: Iterable[HolderPosition], after: Iterable[HolderPosition]
) -> dict[str, tuple[HolderPair, ...]]:
    """Match positions by (cik, cusip) across a boundary, grouped by CUSIP.

    Only managers present on both sides carry information about a split: a
    manager who opened or closed the position says nothing about the ratio.

    Use `pair_boundary` instead when the caller needs to see which managers were
    dropped as ambiguous.
    """
    return pair_boundary(before, after).pairs


def pair_boundary(
    before: Iterable[HolderPosition], after: Iterable[HolderPosition]
) -> PairedBoundary:
    """`pair_positions`, with the managers that could not be resolved named.

    One manager reporting one security at one period end is one position. Two
    of them are not a bigger position — they are an unreplayed amendment or a
    re-filed original (§8.2), and summing them doubles that manager's count on
    one side of the boundary and votes for a 2x that nobody declared. The
    manager is dropped from both sides and reported, because a fabricated vote
    is worse than a missing one.
    """
    lhs, dup_a = _index_positions(before)
    rhs, dup_b = _index_positions(after)
    ambiguous = dup_a | dup_b
    out: dict[str, list[HolderPair]] = {}
    for key, a in lhs.items():
        b = rhs.get(key)
        if b is None or key in ambiguous:
            continue
        cik, cusip = key
        out.setdefault(cusip, []).append(
            HolderPair(
                cik=cik,
                cusip=cusip,
                shares_before=a.shares,
                shares_after=b.shares,
                value_before=a.value,
                value_after=b.value,
            )
        )
    return PairedBoundary(
        pairs={cusip: tuple(pairs) for cusip, pairs in sorted(out.items())},
        ambiguous_filers=tuple(sorted(ambiguous)),
    )


def _index_positions(
    positions: Iterable[HolderPosition],
) -> tuple[dict[tuple[str, str], HolderPosition], set[tuple[str, str]]]:
    """One position per (cik, cusip), and the keys that were filed more than once."""
    merged: dict[tuple[str, str], HolderPosition] = {}
    duplicated: set[tuple[str, str]] = set()
    for p in positions:
        key = (p.cik, p.cusip)
        if key in merged:
            duplicated.add(key)
            continue
        merged[key] = p
    return merged, duplicated


def _apply_factor(shares: float | int | None, ratio: Fraction) -> float | None:
    """Multiply a share count by a rational factor without float drift.

    1,051,232 x 10 must come back as 10,512,320, not 10,512,319.999999998: the
    fixture's whole point is that the adjusted delta is exactly zero.
    """
    if shares is None:
        return None
    value = float(shares)
    if value.is_integer():
        return float(Fraction(int(value)) * ratio)
    return value * float(ratio)


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SplitEvidence:
    """Why the factor was believed, in numbers a reviewer can attack."""

    holders: int
    priced_holders: int
    median_share_ratio: float | None
    supporting_holders: int
    support_share: float
    unchanged_share: float
    exact_multiple_share: float
    median_price_ratio: float | None
    adjusted_price_move: float | None
    price_improvement: float | None
    old_basis_share: float = 0.0

    @property
    def support_dominance(self) -> float:
        """Spike at the candidate over the spike at "nothing happened".

        An empty unchanged bucket is not infinite evidence. With eight holders,
        nobody landing exactly flat is the expected outcome of chance, and the
        finest distinction eight holders can draw is one holder — so a zero is
        read as "at most one holder's worth", which is what 1/holders is. Real
        boundaries are unaffected: NVDA's 3,973 holders put the floor at 0.03%
        against a measured 0.6% unchanged.
        """
        if self.holders <= 0:
            return 0.0
        resolution = 1.0 / self.holders
        return self.support_share / max(self.unchanged_share, resolution)

    @property
    def price_is_decisive(self) -> bool:
        """Whether the value column can rule out a coordinated purchase.

        It can only do so when the unadjusted implied-price move is beyond an
        ordinary quarter; inside that range the raw counts and the split explain
        the same two columns. See the module docstring.
        """
        r = self.median_price_ratio
        if r is None or r <= 0:
            return False
        return abs(math.log(r)) >= math.log(PRICE_DECISIVE_MOVE)


@dataclass(frozen=True, slots=True)
class CorporateAction:
    """An inferred share-count rebasing over one period boundary.

    `factor` multiplies the *earlier* period's share count onto the later
    period's basis: adjusted_before = shares_before * factor.
    """

    cusip: str
    period_before: date
    period_after: date
    action_type: str
    numerator: int
    denominator: int
    confidence: float
    method: str
    evidence: SplitEvidence
    flags: tuple[str, ...] = ()

    @property
    def factor(self) -> float:
        return self.numerator / self.denominator

    @property
    def ratio(self) -> Fraction:
        return Fraction(self.numerator, self.denominator)

    @property
    def detected(self) -> bool:
        return self.action_type in (SPLIT, REVERSE_SPLIT)

    @property
    def label(self) -> str:
        """Conventional wording: 10-for-1 forward, 1-for-30 reverse."""
        if not self.detected:
            return "no action"
        return f"{self.numerator}-for-{self.denominator}"

    def adjust(self, shares: float | int | None) -> float | None:
        """Restate a pre-boundary share count on the post-boundary basis."""
        return _apply_factor(shares, self.ratio)


def _no_action(
    cusip: str,
    period_before: date,
    period_after: date,
    method: str,
    evidence: SplitEvidence,
    flags: Sequence[str] = (),
) -> CorporateAction:
    return CorporateAction(
        cusip=cusip,
        period_before=period_before,
        period_after=period_after,
        action_type=NO_ACTION,
        numerator=1,
        denominator=1,
        confidence=0.0,
        method=method,
        evidence=evidence,
        flags=tuple(flags),
    )


def infer_split(
    pairs: Iterable[HolderPair],
    *,
    cusip: str | None = None,
    period_before: date,
    period_after: date,
    min_holders: int = MIN_HOLDERS,
    min_support_share: float = MIN_SUPPORT_SHARE,
    min_supporting_holders: int = MIN_SUPPORTING_HOLDERS,
    min_support_dominance: float = MIN_SUPPORT_DOMINANCE,
    max_old_basis_share: float = MAX_OLD_BASIS_SHARE,
    cluster_tolerance: float = CLUSTER_TOLERANCE,
    snap_tolerance: float = SNAP_TOLERANCE,
) -> CorporateAction:
    """Infer the share-count rebasing for one security over one boundary.

    Always returns a record. A negative verdict carries the same evidence as a
    positive one, because "we looked and there was no split" is an answer the
    delta engine needs and a reviewer needs to be able to check.

    Every threshold is a keyword argument. A caller who does not trust a
    consensus drawn from eight holders must be able to say so without editing
    this module.
    """
    if period_before >= period_after:
        # A ratio is directional — it restates the earlier count on the later
        # basis. Handed the boundary backwards it would invert every factor in
        # silence, so refuse instead.
        raise ValueError(
            f"period_before must precede period_after, got {period_before} -> {period_after}"
        )
    usable = [p for p in pairs if p.share_ratio is not None]
    cusip = cusip or (usable[0].cusip if usable else "")
    ratios = sorted(p.share_ratio for p in usable if p.share_ratio is not None)
    priced = [p.price_ratio for p in usable if p.price_ratio is not None]

    if len(ratios) < min_holders:
        return _no_action(
            cusip,
            period_before,
            period_after,
            "insufficient-holders",
            SplitEvidence(
                holders=len(ratios),
                priced_holders=len(priced),
                median_share_ratio=statistics.median(ratios) if ratios else None,
                supporting_holders=0,
                support_share=0.0,
                unchanged_share=0.0,
                exact_multiple_share=0.0,
                median_price_ratio=statistics.median(priced) if priced else None,
                adjusted_price_move=None,
                price_improvement=None,
            ),
            [f"only_{len(ratios)}_holders_in_both_periods_need_{min_holders}"],
        )

    median_ratio = statistics.median(ratios)
    median_price_ratio = statistics.median(priced) if priced else None
    unchanged_share = _share_near(ratios, 1.0, cluster_tolerance)

    def evidence_for(
        candidate: Fraction | None, adjusted: float | None, improvement: float | None
    ) -> SplitEvidence:
        if candidate is None:
            support, supporting, exact, old_basis = 0.0, 0, 0.0, 0.0
        else:
            target = float(candidate)
            supporting = _count_near(ratios, target, cluster_tolerance)
            support = supporting / len(ratios)
            exact = _exact_multiple_share(usable, candidate)
            old_basis = _old_basis_share(ratios, target)
        return SplitEvidence(
            holders=len(ratios),
            priced_holders=len(priced),
            median_share_ratio=median_ratio,
            supporting_holders=supporting,
            support_share=support,
            unchanged_share=unchanged_share,
            exact_multiple_share=exact,
            median_price_ratio=median_price_ratio,
            adjusted_price_move=adjusted,
            price_improvement=improvement,
            old_basis_share=old_basis,
        )

    if abs(median_ratio - 1.0) <= NO_ACTION_BAND:
        return _no_action(
            cusip,
            period_before,
            period_after,
            "no-consensus",
            evidence_for(None, median_price_ratio, None),
            [f"median_share_ratio_is_flat: {median_ratio:.6f}"],
        )

    candidate = snap_to_simple_ratio(median_ratio, tolerance=snap_tolerance)
    if candidate is None:
        # The population moved, but not onto any ratio an issuer could declare.
        # That is a market, not a corporate action.
        return _no_action(
            cusip,
            period_before,
            period_after,
            "no-simple-factor",
            evidence_for(None, None, None),
            [f"median_share_ratio_not_a_simple_ratio: {median_ratio:.6f}"],
        )

    factor = float(candidate)
    adjusted_move = median_price_ratio * factor if median_price_ratio is not None else None
    improvement = _price_improvement(median_price_ratio, factor)
    evidence = evidence_for(candidate, adjusted_move, improvement)
    flags: list[str] = []

    if evidence.supporting_holders < min_supporting_holders or (
        evidence.support_share < min_support_share
    ):
        return _no_action(
            cusip,
            period_before,
            period_after,
            "consensus-too-weak",
            evidence,
            [
                f"only_{evidence.supporting_holders}_of_{evidence.holders}_holders "
                f"({evidence.support_share:.1%}) cluster on {candidate}"
            ],
        )

    if evidence.support_dominance < min_support_dominance:
        # More managers reported an unchanged count than the candidate factor.
        # A split leaves almost nobody unchanged.
        return _no_action(
            cusip,
            period_before,
            period_after,
            "consensus-too-weak",
            evidence,
            [
                f"cluster_at_{candidate}_does_not_beat_the_unchanged_spike: "
                f"{evidence.support_share:.1%} vs {evidence.unchanged_share:.1%}"
            ],
        )

    if evidence.old_basis_share > max_old_basis_share:
        # An issuer rebases every holder at once. A block of managers still
        # sitting at the pre-boundary count means the movers moved themselves —
        # a coordinated purchase, an index reweighting, a dilutive secondary —
        # and the value column cannot tell that apart from a small split.
        return _no_action(
            cusip,
            period_before,
            period_after,
            "population-not-rebased",
            evidence,
            [
                f"{evidence.old_basis_share:.1%}_of_holders_are_still_on_the_pre_boundary_basis "
                f"while {candidate} would have rebased all of them"
            ],
        )

    priced_available = median_price_ratio is not None and len(priced) >= MIN_PRICED_PAIRS
    if not priced_available:
        # Consensus without the within-row control. Believed, but capped: no
        # `value` evidence means nothing here rules out a coordinated purchase.
        flags.append("price_control_unavailable_confidence_capped")
    else:
        if adjusted_move is None or not (PRICE_MOVE_MIN <= adjusted_move <= PRICE_MOVE_MAX):
            return _no_action(
                cusip,
                period_before,
                period_after,
                "price-control-rejected",
                evidence,
                [
                    f"factor_{candidate}_implies_an_impossible_price_move: {adjusted_move:.4f}"
                    if adjusted_move is not None
                    else "no_price_evidence"
                ],
            )
        if improvement is None or improvement < PRICE_IMPROVEMENT_MARGIN:
            # The false-positive control that matters: when value scaled with
            # shares, the implied price barely moved, and the raw counts already
            # explain the row. Managers bought; the issuer did nothing.
            return _no_action(
                cusip,
                period_before,
                period_after,
                "price-control-rejected",
                evidence,
                [
                    f"implied_price_did_not_divide_by_{candidate}: "
                    f"price ratio {median_price_ratio:.4f} is already plausible, "
                    f"adjusting it to {adjusted_move:.4f} explains less"
                ],
            )

    if evidence.holders < THIN_CONSENSUS_HOLDERS:
        flags.append(f"thin_consensus_only_{evidence.holders}_holders")
    if priced_available and not evidence.price_is_decisive:
        # Said out loud on the action rather than left in the docstring: at this
        # price move, "every holder bought f times more into a price that fell by
        # 1/f" fits the same two columns. Only the rebased population separates
        # them, and the confidence below is charged accordingly.
        flags.append("price_column_cannot_exclude_a_coordinated_purchase")
    if evidence.exact_multiple_share > 0:
        flags.append(f"exact_multiple_share: {evidence.exact_multiple_share:.1%}")

    return CorporateAction(
        cusip=cusip,
        period_before=period_before,
        period_after=period_after,
        action_type=SPLIT if factor > 1 else REVERSE_SPLIT,
        numerator=candidate.numerator,
        denominator=candidate.denominator,
        confidence=_confidence(evidence, priced_available=priced_available),
        method="cross-manager-consensus",
        evidence=evidence,
        flags=tuple(flags),
    )


def scan_boundary(
    pairs_by_cusip: Mapping[str, Sequence[HolderPair]],
    *,
    period_before: date,
    period_after: date,
    include_undetected: bool = False,
    min_holders: int = MIN_HOLDERS,
    min_support_share: float = MIN_SUPPORT_SHARE,
    min_supporting_holders: int = MIN_SUPPORTING_HOLDERS,
    min_support_dominance: float = MIN_SUPPORT_DOMINANCE,
    max_old_basis_share: float = MAX_OLD_BASIS_SHARE,
    cluster_tolerance: float = CLUSTER_TOLERANCE,
    snap_tolerance: float = SNAP_TOLERANCE,
) -> tuple[CorporateAction, ...]:
    """Run the inference over every security in a boundary, best evidence first.

    Cheap enough to run over a whole quarter: the 8,393 securities with eight or
    more holders on both sides of the real 2024-03-31 -> 2024-06-30 boundary scan
    in about a second, and 12 of them turn out to have rebased their share count.
    """
    out: list[CorporateAction] = []
    for cusip, pairs in pairs_by_cusip.items():
        action = infer_split(
            pairs,
            cusip=cusip,
            period_before=period_before,
            period_after=period_after,
            min_holders=min_holders,
            min_support_share=min_support_share,
            min_supporting_holders=min_supporting_holders,
            min_support_dominance=min_support_dominance,
            max_old_basis_share=max_old_basis_share,
            cluster_tolerance=cluster_tolerance,
            snap_tolerance=snap_tolerance,
        )
        if action.detected or include_undetected:
            out.append(action)
    return tuple(sorted(out, key=lambda a: (-a.confidence, a.cusip)))


def _count_near(values: Sequence[float], target: float, tolerance: float) -> int:
    """How many of a sorted ratio list sit within `tolerance` of `target`."""
    lo, hi = target * (1 - tolerance), target * (1 + tolerance)
    return bisect_right(values, hi) - bisect_left(values, lo)


def _share_near(values: Sequence[float], target: float, tolerance: float) -> float:
    return _count_near(values, target, tolerance) / len(values) if values else 0.0


def _old_basis_share(
    ratios: Sequence[float], target: float, band_fraction: float = OLD_BASIS_BAND_FRACTION
) -> float:
    """Holders whose count still reads as if the boundary never happened.

    The band is a fraction of the log-distance from 1.0 to the candidate, so it
    shrinks with the factor and can never reach the candidate's own cluster: a
    6-for-5 admits +/-6%, a 10-for-1 admits +/-2.1x. Under the split hypothesis
    these managers sold most of a position; under the purchase hypothesis they
    simply did not join in, which is why a large share of them refutes the split.
    """
    if not ratios or target <= 0:
        return 0.0
    width = abs(math.log(target)) * band_fraction
    if width <= 0:
        return 0.0
    return sum(1 for r in ratios if r > 0 and abs(math.log(r)) <= width) / len(ratios)


def _exact_multiple_share(pairs: Sequence[HolderPair], candidate: Fraction) -> float:
    """Holders whose count is the candidate multiple to the share.

    An issuer multiplies every holder's count exactly, so an exact hit is the
    strongest single-manager evidence available. It is reported, never required:
    managers who traded in the same quarter break exactness while the split
    still happened.
    """
    if not pairs:
        return 0.0
    num, den = candidate.numerator, candidate.denominator
    hits = 0
    for p in pairs:
        expected = p.shares_before * num
        actual = p.shares_after * den
        if abs(expected - actual) <= 1e-9 * max(abs(expected), 1.0):
            hits += 1
    return hits / len(pairs)


def _price_improvement(median_price_ratio: float | None, factor: float) -> float | None:
    """How much more believable the price move gets once the factor is removed.

    Positive means the split hypothesis explains the value column better than
    leaving share counts raw; both are measured as distance from "the price did
    not move", in log space so a halving and a doubling weigh the same.
    """
    if median_price_ratio is None or median_price_ratio <= 0 or factor <= 0:
        return None
    raw = abs(math.log(median_price_ratio))
    adjusted = abs(math.log(median_price_ratio * factor))
    return raw - adjusted


def _confidence(evidence: SplitEvidence, *, priced_available: bool) -> float:
    """Weigh the evidence, crediting each signal only for what it can prove.

    The price term is the size of the *unadjusted* move, not the improvement the
    factor buys. Improvement peaks exactly where the two hypotheses coincide
    (r = 1/f), so scoring it hands the highest confidence to the most ambiguous
    input; the size of the raw move is instead the thing that makes the
    do-nothing reading incredible, which is the only way the value column
    discriminates at all.
    """
    coverage = min(1.0, evidence.holders / STRONG_HOLDER_COUNT)
    cluster = min(1.0, evidence.support_share / STRONG_SUPPORT_SHARE)
    contrast = min(1.0, evidence.support_dominance / STRONG_DOMINANCE)
    raw_move = evidence.median_price_ratio
    price = (
        min(1.0, abs(math.log(raw_move)) / math.log(PRICE_DECISIVE_MOVE))
        if priced_available and raw_move is not None and raw_move > 0
        else 0.0
    )
    score = 0.25 * coverage + 0.25 * cluster + 0.20 * contrast + 0.30 * price
    if not priced_available:
        score = min(score, UNPRICED_CONFIDENCE_CAP)
    return round(min(1.0, score), 4)


# ---------------------------------------------------------------------------
# Applying factors
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SpanFactor:
    """The rebasing over one span, and how much of that span was actually looked at.

    `covered` is the field that keeps a composed factor honest. "No action" and
    "nobody scanned this boundary" are the same number and completely different
    claims, and a year-over-year delta built on the second one is a guess.
    """

    ratio: Fraction
    actions: tuple[CorporateAction, ...]
    covered: bool
    gaps: tuple[tuple[date, date], ...] = ()
    overlapping: tuple[CorporateAction, ...] = ()
    #: Boundaries inside this span where a detected action exists in the store
    #: but was filtered out by the caller's `min_confidence`. Distinct from a
    #: gap: the boundary *was* scanned and something *was* found.
    suppressed: tuple[tuple[date, date], ...] = ()

    @property
    def factor(self) -> float:
        return float(self.ratio)

    @property
    def verified(self) -> bool:
        """Every boundary was scanned, nothing was ambiguous, nothing withheld.

        `suppressed` is part of this and was the bug it was added for.
        `load_calendar(min_confidence=0.9)` against a store holding a detected
        10-for-1 at 0.85 dropped the action but kept the boundary in `scanned`,
        so the span came back ratio 1.0, covered, verified -- "scanned, and no
        action here" -- when the truth was "an action was found and you asked me
        not to show it". A caller cannot distinguish those from the ratio, which
        is the exact "absence you cannot interpret" `covered` exists to prevent,
        reintroduced one level up.
        """
        return self.covered and not self.overlapping and not self.suppressed


@dataclass(frozen=True, slots=True)
class SplitCalendar:
    """Inferred actions, indexed for adjustment.

    Built from detections rather than from a vendor calendar, so it grows with
    the data and carries its own evidence. Factors compose: adjusting a
    2024-03-31 count onto a 2024-12-31 basis multiplies every boundary factor in
    between, which is how a year-over-year delta stays honest.

    Composition only stays honest under two rules, both enforced here:

    * **Each boundary counts once.** Actions are chained end to end, so a
      2024Q1->Q2 2-for-1 recorded alongside a 2024Q1->Q4 2-for-1 — the same
      action inferred over a wider span — yields 2, not 4. The wider one is
      reported as `overlapping` rather than multiplied in.
    * **A span nobody scanned is not a span with no split.** `boundaries` records
      what was scanned; `span()` reports whichever sub-spans are uncovered.

    `boundaries` empty means nothing is known about coverage, so every span
    reports itself as uncovered.
    """

    actions: tuple[CorporateAction, ...] = ()
    boundaries: tuple[tuple[date, date], ...] = ()
    #: (cusip, period_before, period_after) for detected actions withheld by a
    #: confidence filter at load time. Keyed by CUSIP because suppressing an
    #: action for one security says nothing about any other.
    suppressed: tuple[tuple[str, date, date], ...] = ()
    _index: dict[str, tuple[CorporateAction, ...]] = dataclass_field(
        default_factory=dict, compare=False, repr=False
    )
    _suppressed_index: dict[str, tuple[tuple[date, date], ...]] = dataclass_field(
        default_factory=dict, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        # A boundary scan asks for one CUSIP per paired position — 1.5M of them
        # on the real 2024Q1->Q2 boundary — so a linear rescan of the action
        # tuple per lookup is minutes of pure searching per quarter.
        index: dict[str, list[CorporateAction]] = {}
        for a in self.actions:
            if a.detected:
                index.setdefault(a.cusip.strip().upper(), []).append(a)
        object.__setattr__(
            self,
            "_index",
            {
                cusip: tuple(sorted(acts, key=lambda a: (a.period_after, a.period_before)))
                for cusip, acts in index.items()
            },
        )
        # Indexed for the same reason `_index` is: `span()` is called once per
        # paired position -- 1.5M of them on the real 2024Q1->Q2 boundary -- and
        # a linear rescan of `suppressed` per lookup reintroduces exactly the
        # minutes-per-quarter of pure searching the comment above describes.
        # Keys are canonicalised here so they cannot disagree with `_index`.
        withheld: dict[str, list[tuple[date, date]]] = {}
        for cusip, before, after in self.suppressed:
            withheld.setdefault(cusip.strip().upper(), []).append((before, after))
        object.__setattr__(
            self,
            "_suppressed_index",
            {c: tuple(sorted(v)) for c, v in withheld.items()},
        )

    def for_cusip(self, cusip: str) -> tuple[CorporateAction, ...]:
        return self._index.get(cusip.strip().upper(), ())

    def span(self, cusip: str, period_before: date, period_after: date) -> SpanFactor:
        """The composed rebasing over [period_before, period_after], with coverage."""
        if period_before > period_after:
            raise ValueError(
                f"period_before must not follow period_after, got {period_before} -> {period_after}"
            )
        inside = [
            a
            for a in self.for_cusip(cusip)
            if a.period_before >= period_before and a.period_after <= period_after
        ]
        chain: list[CorporateAction] = []
        overlapping: list[CorporateAction] = []
        cursor = period_before
        # Actions are sorted by period_after, so taking each one that starts at
        # or after the running cursor builds the longest non-overlapping chain.
        for a in inside:
            if a.period_before >= cursor:
                chain.append(a)
                cursor = a.period_after
            else:
                overlapping.append(a)
        total = Fraction(1)
        for a in chain:
            total *= a.ratio
        gaps = self._coverage_gaps(period_before, period_after)
        withheld = tuple(
            (b, a)
            for b, a in self._suppressed_index.get(cusip.strip().upper(), ())
            if b >= period_before and a <= period_after
        )
        return SpanFactor(
            ratio=total,
            actions=tuple(chain),
            covered=not gaps,
            gaps=gaps,
            overlapping=tuple(overlapping),
            suppressed=withheld,
        )

    def _coverage_gaps(
        self, period_before: date, period_after: date
    ) -> tuple[tuple[date, date], ...]:
        """The sub-spans of [before, after] that no recorded scan covers."""
        scanned = sorted(
            b for b in self.boundaries if b[0] >= period_before and b[1] <= period_after
        )
        gaps: list[tuple[date, date]] = []
        cursor = period_before
        while cursor < period_after:
            step = max((b[1] for b in scanned if b[0] == cursor), default=None)
            if step is not None:
                cursor = step
                continue
            nxt = min((b[0] for b in scanned if b[0] > cursor), default=None)
            gaps.append((cursor, nxt or period_after))
            if nxt is None:
                break
            cursor = nxt
        return tuple(gaps)

    def ratio(self, cusip: str, period_before: date, period_after: date) -> Fraction:
        """Composed factor over the span. See `span()` for whether it is verified."""
        return self.span(cusip, period_before, period_after).ratio

    def factor(self, cusip: str, period_before: date, period_after: date) -> float:
        return float(self.ratio(cusip, period_before, period_after))

    def adjust(
        self, shares: float | int | None, cusip: str, period_before: date, period_after: date
    ) -> float | None:
        return _apply_factor(shares, self.ratio(cusip, period_before, period_after))


@dataclass(frozen=True, slots=True)
class PositionDelta:
    """A quarter-over-quarter change, classified on split-adjusted shares."""

    classification: str
    factor: float
    shares_before_raw: float | None
    shares_before_adjusted: float | None
    shares_after: float | None
    share_delta: float | None
    share_delta_pct: float | None
    raw_classification: str
    raw_share_delta_pct: float | None
    flags: tuple[str, ...] = ()

    @property
    def split_corrupted(self) -> bool:
        """True when ignoring the split would have changed the answer.

        This is the field that makes §8.6 visible instead of merely fixed.
        """
        return self.classification != self.raw_classification


def default_hold_band_pct() -> float:
    """`Settings.delta_hold_band_pct`, or the declared default if unconfigured.

    Classifying a delta must not require SEC credentials. `Settings` refuses to
    build without a contact User-Agent, which is the right rule for anything
    that touches sec.gov and irrelevant to the width of the HELD band.
    """
    try:
        return get_settings().delta_hold_band_pct
    except ValidationError:
        return float(Settings.model_fields["delta_hold_band_pct"].default)


def classify_delta(
    shares_before: float | int | None,
    shares_after: float | int | None,
    *,
    factor: float | Fraction = 1,
    hold_band_pct: float | None = None,
    action: CorporateAction | None = None,
) -> PositionDelta:
    """Classify a QoQ share change as NEW / ADDED / HELD / TRIMMED / EXITED.

    The earlier count is restated onto the later count's basis first. Without
    that step every holder of a security that split is reported as a buyer:
    SoftBank's untouched NVDA position reads +900%.
    """
    if action is not None:
        factor = action.ratio
    if isinstance(factor, Fraction):
        ratio = factor
    else:
        ratio = Fraction(float(factor)).limit_denominator(10**6)
    if ratio <= 0:
        raise ValueError(f"split factor must be positive, got {factor}")

    before = None if shares_before is None else float(shares_before)
    after = None if shares_after is None else float(shares_after)
    held_before = before is not None and before > 0
    held_after = after is not None and after > 0
    if not held_before and not held_after:
        raise ValueError("no position in either period: nothing to classify")

    band = hold_band_pct if hold_band_pct is not None else default_hold_band_pct()
    flags: list[str] = []
    adjusted = _apply_factor(before, ratio) if held_before else None

    if not held_before:
        return PositionDelta(
            classification=NEW,
            factor=float(ratio),
            shares_before_raw=before,
            shares_before_adjusted=adjusted,
            shares_after=after,
            share_delta=after,
            share_delta_pct=None,
            raw_classification=NEW,
            raw_share_delta_pct=None,
            flags=tuple(flags),
        )
    if not held_after:
        return PositionDelta(
            classification=EXITED,
            factor=float(ratio),
            shares_before_raw=before,
            shares_before_adjusted=adjusted,
            shares_after=after,
            share_delta=-(adjusted or 0.0),
            share_delta_pct=-100.0,
            raw_classification=EXITED,
            raw_share_delta_pct=-100.0,
            flags=tuple(flags),
        )

    assert adjusted is not None and after is not None
    delta = after - adjusted
    delta_pct = 100.0 * delta / adjusted if adjusted else None
    raw_delta_pct = 100.0 * (after - before) / before if before else None

    if ratio != 1:
        flags.append(f"split_adjusted_{ratio.numerator}_for_{ratio.denominator}")

    return PositionDelta(
        classification=_band_class(delta_pct, band),
        factor=float(ratio),
        shares_before_raw=before,
        shares_before_adjusted=adjusted,
        shares_after=after,
        share_delta=delta,
        share_delta_pct=delta_pct,
        raw_classification=_band_class(raw_delta_pct, band),
        raw_share_delta_pct=raw_delta_pct,
        flags=tuple(flags),
    )


def _band_class(delta_pct: float | None, band: float) -> str:
    if delta_pct is None:
        return HELD
    if delta_pct > band:
        return ADDED
    if delta_pct < -band:
        return TRIMMED
    return HELD


# ---------------------------------------------------------------------------
# ref.corporate_action
# ---------------------------------------------------------------------------

# Created here rather than in the shared schema files: the table is derived
# evidence produced by this module, droppable and rebuildable like everything
# else in Layer 2. IF NOT EXISTS throughout so it is safe on every connection.
_DDL = """
CREATE SCHEMA IF NOT EXISTS ref;

CREATE TABLE IF NOT EXISTS ref.corporate_action (
    cusip                 VARCHAR NOT NULL,
    period_before         DATE    NOT NULL,
    period_after          DATE    NOT NULL,
    action_type           VARCHAR NOT NULL,   -- SPLIT | REVERSE-SPLIT
    factor_num            INTEGER NOT NULL,
    factor_den            INTEGER NOT NULL,
    factor                DOUBLE  NOT NULL,   -- adjusted_before = before * factor
    confidence            DOUBLE  NOT NULL,
    method                VARCHAR NOT NULL,

    -- Evidence. Kept alongside the factor so a wrong adjustment can be argued
    -- with, and so a thin consensus is visible rather than implied.
    holders               INTEGER,
    priced_holders        INTEGER,
    supporting_holders    INTEGER,
    median_share_ratio    DOUBLE,
    support_share         DOUBLE,
    unchanged_share       DOUBLE,
    exact_multiple_share  DOUBLE,
    median_price_ratio    DOUBLE,
    adjusted_price_move   DOUBLE,
    price_improvement     DOUBLE,
    old_basis_share       DOUBLE,
    flags                 VARCHAR[],
    detected_at           TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (cusip, period_before, period_after)
);

-- No secondary index: a dozen rows per boundary; the PK scan is already free.

-- Which boundaries were actually scanned. Without this an empty result means
-- both "no security rebased over this quarter" and "nobody has looked", and a
-- composed multi-quarter factor cannot tell the caller which one it is.
CREATE TABLE IF NOT EXISTS ref.corporate_action_scan (
    period_before   DATE NOT NULL,
    period_after    DATE NOT NULL,
    securities      INTEGER,
    scanned_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (period_before, period_after)
);
"""


def ensure_tables(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(_DDL)


def _table_exists(con: duckdb.DuckDBPyConnection, table: str = "corporate_action") -> bool:
    row = con.execute(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = 'ref' AND table_name = ?",
        [table],
    ).fetchone()
    return bool(row and row[0])


def record_scan(
    con: duckdb.DuckDBPyConnection,
    *,
    period_before: date,
    period_after: date,
    securities: int,
) -> None:
    """Record that a boundary was scanned, whatever the scan concluded.

    A boundary with no detections still has to be written, because that is the
    only thing separating "nothing rebased" from "nobody looked".
    """
    if period_before >= period_after:
        raise ValueError(
            f"period_before must precede period_after, got {period_before} -> {period_after}"
        )
    ensure_tables(con)
    con.execute(
        "DELETE FROM ref.corporate_action_scan WHERE period_before = ? AND period_after = ?",
        [period_before, period_after],
    )
    con.execute(
        "INSERT INTO ref.corporate_action_scan (period_before, period_after, securities) "
        "VALUES (?, ?, ?)",
        [period_before, period_after, securities],
    )


def record_actions(con: duckdb.DuckDBPyConnection, actions: Iterable[CorporateAction]) -> int:
    """Upsert inferred actions. Re-running a boundary replaces its verdicts."""
    ensure_tables(con)
    rows = [_action_row(a) for a in actions if a.detected]
    if not rows:
        return 0
    con.executemany(
        """
        DELETE FROM ref.corporate_action
        WHERE cusip = ? AND period_before = ? AND period_after = ?
        """,
        [(r[0], r[1], r[2]) for r in rows],
    )
    con.executemany(
        """
        INSERT INTO ref.corporate_action (
            cusip, period_before, period_after, action_type,
            factor_num, factor_den, factor, confidence, method,
            holders, priced_holders, supporting_holders, median_share_ratio,
            support_share, unchanged_share, exact_multiple_share,
            median_price_ratio, adjusted_price_move, price_improvement,
            old_basis_share, flags
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return len(rows)


def _action_row(a: CorporateAction) -> tuple[object, ...]:
    e = a.evidence
    return (
        a.cusip,
        a.period_before,
        a.period_after,
        a.action_type,
        a.numerator,
        a.denominator,
        a.factor,
        a.confidence,
        a.method,
        e.holders,
        e.priced_holders,
        e.supporting_holders,
        e.median_share_ratio,
        e.support_share,
        e.unchanged_share,
        e.exact_multiple_share,
        e.median_price_ratio,
        e.adjusted_price_move,
        e.price_improvement,
        e.old_basis_share,
        list(a.flags),
    )


def load_calendar(
    con: duckdb.DuckDBPyConnection,
    *,
    cusip: str | None = None,
    period_after: date | None = None,
    min_confidence: float = 0.0,
) -> SplitCalendar:
    """Read recorded actions back into an adjustable calendar.

    Never creates anything: the shared store is opened read-only by every
    consumer, and DDL — even IF NOT EXISTS — fails on a read-only connection.
    A store that has not been scanned for corporate actions yet simply has no
    factors, which is the right answer rather than an error.
    """
    if not _table_exists(con):
        return SplitCalendar()
    sql = [
        "SELECT cusip, period_before, period_after, action_type, factor_num, factor_den,",
        "       confidence, method, holders, priced_holders, supporting_holders,",
        "       median_share_ratio, support_share, unchanged_share, exact_multiple_share,",
        "       median_price_ratio, adjusted_price_move, price_improvement,",
        "       old_basis_share, flags",
        "FROM ref.corporate_action WHERE confidence >= ?",
    ]
    params: list[object] = [min_confidence]
    if cusip:
        sql.append("AND cusip = ?")
        params.append(cusip.strip().upper())
    if period_after:
        sql.append("AND period_after = ?")
        params.append(period_after)
    sql.append("ORDER BY period_after, cusip")
    rows = con.execute("\n".join(sql), params).fetchall()

    # What the filter hid. Without this the boundary stays in `scanned` while
    # its action vanishes, and the span reports "scanned, no action" for a
    # boundary where an action was in fact found.
    suppressed: tuple[tuple[str, date, date], ...] = ()
    if min_confidence > 0:
        # Built from scratch rather than by editing the list above. The first
        # version spliced that list and appended the scoping filters, which put
        # them AFTER the ORDER BY: DuckDB then parses `ORDER BY period_after,
        # cusip AND cusip = ?` as a boolean sort key rather than rejecting it,
        # so the filter silently vanishes and the statement only fails -- with a
        # cast error, not a syntax one -- once a row actually comes back.
        #
        # The action types are the module constants, not literals. Typing
        # 'REVERSE_SPLIT' where the stored value is REVERSE_SPLIT == "REVERSE-SPLIT"
        # meant no reverse split was ever reported as suppressed, which is
        # precisely the "withheld looks like absent" bug this exists to prevent,
        # left live for the class with the largest ratio distortion.
        hidden = [
            "SELECT cusip, period_before, period_after",
            "FROM ref.corporate_action",
            "WHERE confidence < ? AND action_type IN (?, ?)",
        ]
        hidden_params: list[object] = [min_confidence, SPLIT, REVERSE_SPLIT]
        if cusip:
            hidden.append("AND cusip = ?")
            hidden_params.append(cusip.strip().upper())
        if period_after:
            hidden.append("AND period_after = ?")
            hidden_params.append(period_after)
        hidden.append("ORDER BY period_after, cusip")
        suppressed = tuple(
            (str(r[0]).strip().upper(), r[1], r[2])
            for r in con.execute("\n".join(hidden), hidden_params).fetchall()
        )

    scanned: tuple[tuple[date, date], ...] = ()
    if _table_exists(con, "corporate_action_scan"):
        scanned = tuple(
            (r[0], r[1])
            for r in con.execute(
                "SELECT period_before, period_after FROM ref.corporate_action_scan "
                "ORDER BY period_before, period_after"
            ).fetchall()
        )
    return SplitCalendar(tuple(_row_to_action(r) for r in rows), scanned, suppressed)


def _row_to_action(row: Sequence[object]) -> CorporateAction:
    return CorporateAction(
        cusip=str(row[0]),
        period_before=row[1],  # type: ignore[arg-type]
        period_after=row[2],  # type: ignore[arg-type]
        action_type=str(row[3]),
        numerator=int(row[4]),  # type: ignore[arg-type]
        denominator=int(row[5]),  # type: ignore[arg-type]
        confidence=float(row[6]),  # type: ignore[arg-type]
        method=str(row[7]),
        evidence=SplitEvidence(
            holders=int(row[8]),  # type: ignore[arg-type]
            priced_holders=int(row[9]),  # type: ignore[arg-type]
            supporting_holders=int(row[10]),  # type: ignore[arg-type]
            median_share_ratio=None if row[11] is None else float(row[11]),  # type: ignore[arg-type]
            support_share=float(row[12]),  # type: ignore[arg-type]
            unchanged_share=float(row[13]),  # type: ignore[arg-type]
            exact_multiple_share=float(row[14]),  # type: ignore[arg-type]
            median_price_ratio=None if row[15] is None else float(row[15]),  # type: ignore[arg-type]
            adjusted_price_move=None if row[16] is None else float(row[16]),  # type: ignore[arg-type]
            price_improvement=None if row[17] is None else float(row[17]),  # type: ignore[arg-type]
            old_basis_share=0.0 if row[18] is None else float(row[18]),  # type: ignore[arg-type]
        ),
        flags=tuple(row[19] or ()),  # type: ignore[arg-type]
    )
