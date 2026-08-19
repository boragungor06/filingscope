"""§8.5 — CUSIPs are not stable, and an identifier change is indistinguishable
from a full exit unless you look across managers.

TEEKAY TANKERS LTD was domesticated out of the Republic of the Marshall Islands
and continued as a Bermuda exempted company on 2024-10-01. Every share converted
one-for-one, the NYSE listing never lapsed, the ticker stayed TNK, and filers
kept typing the identical `nameOfIssuer`. Only the identifier moved::

    period 2024-09-30   Y8565N300   TEEKAY TANKERS LTD CL A   (CINS prefix Y = Marshall Is.)
    period 2024-12-31   G8726X106   TEEKAY TANKERS LTD CL A   (CINS prefix G = Bermuda)

Because §8.7 correctly forbids grouping on `nameOfIssuer`, a CUSIP-keyed
quarter-over-quarter diff reads that as a 100% exit plus a brand-new position —
for every single holder, in the same quarter, with the share count unchanged.
Estabrook Capital Management (CIK 0001344717) held exactly 1,200 shares in all
nine quarters from 2024-06-30 to 2026-06-30 and did nothing whatsoever; a naive
diff scores them as one of 16 exits and one of 5 initiations. Market-wide, the
SEC's own 2024Q3 and 2024Q4 datasets show 157 managers on Y8565N300 and 195 on
G8726X106, and the naive diff reports 159 exits and 180 initiations for the
name — 114 of each being the same unbroken position seen twice. Its sibling
TEEKAY CORP (Y8564W103 -> G8726T105) redomiciled the same day and adds 100 more.

No string heuristic can link Y8565N300 to G8726X106: they share no characters,
because the CINS country prefix is part of the six-character issuer base. And
this is not the reverse-split flavour of a CUSIP change (CHARGEPOINT
15961R105 -> 15961R303) where the base survives and the share count scales, so a
split calendar (§8.6) does not catch it either.

**The signal that does not require a purchased CUSIP-history database is
cross-manager consensus.** One manager swapping Y8565N300 for G8726X106 is
noise — a sale and an unrelated purchase. A hundred managers doing it in the
same quarter, at the same share counts, is a corporate action. Everything else
here only corroborates:

======================================  ======  ====================================
signal                                  weight  why it cannot decide alone
======================================  ======  ====================================
cross-manager overlap (the consensus)     0.50  hard gate as well as a score
share-count continuity across switchers   0.20  managers also trade; ratios vary
issuer-name agreement / similarity        0.15  free text (§8.7); two firms collide
aggregate position-value continuity       0.08  prices move; §8.1 scale noise
CINS country prefix changed              +0.07  bonus — most changes are not redomiciliations
======================================  ======  ====================================

The three false positives that must survive this rule:

* **Two share classes of one issuer.** ALPHABET 02079K107 and 02079K305 share a
  CUSIP-6, have near-identical names, and thousands of managers hold both. They
  *coexist*, so a shared holder above :data:`MAX_COEXIST_SHARE` of the smaller
  book vetoes the pair outright — after the vanished/emerged filters have had
  their say, not instead of them.
* **One manager exits, another initiates.** Zero overlap, so the consensus gate
  never opens.
* **An acquisition.** Holders migrate to the acquirer's *existing* CUSIP, which
  already had a large holder base before the boundary — so a candidate successor
  must be genuinely new, not merely growing. That test is a *share* of the
  successor's post-boundary base, which a widely held target can dilute below
  the threshold all by itself, so it is backed by a second, ratio-based one: the
  managers who already held the successor before the boundary must convert with
  everybody else. An acquirer's own holders do not — their share counts carry
  straight through the exchange ratio the target's holders were paid at.

Identifier changes are also not clean cutovers. CIK 0000312069 filed 13F-HR/A
amendments for period 2025-09-30 still carrying the stale Y8565N300, a year
after the event, so both sides tolerate a minority of stragglers rather than
requiring the old identifier to vanish exactly.

**A CUSIP change is often caused by a split, and then the share counts are not
comparable across it.** LAM RESEARCH 512807108 -> 512807306 (10-for-1),
ARISTA 040413106 -> 040413205 (4-for-1) and SUPER MICRO 86800U104 -> 86800U302
(10-for-1) are all real successions on the 2024Q3 -> 2024Q4 boundary. Merely
suppressing the exit and the buy would replace two obviously suspicious rows
with one silently wrong one: a 10x share count read as a 900% purchase, for
2,546 manager-positions in that single boundary. So every succession records the
exchange ratio it observed (:attr:`SuccessionEvidence.conversion_factor`) and
:func:`classify_changes` restates the earlier side in the later identifier's
terms before differencing. `share_delta` is therefore split-adjusted, and
`from_shares` / `to_shares` stay exactly as filed.

What this deliberately cannot do, because holdings are the only evidence:

* **Thinly held securities.** A micro-cap with six institutional holders that
  reincorporates leaves no consensus to find. The rule is silent, not wrong.
* **Micro-caps generally.** Precision is a function of cohort size, and the
  gates are the same at both ends of the market. Over the whole 2024Q3 ->
  2024Q4 boundary this accepts 62 successions; the two known to be wrong
  (SEELOS 81577F406 -> QUALIGEN 74754R301 at 0.669, and a pair of unrelated SPAC
  rights lines at 0.674) are both in the smallest cohort band, ~8-10 switchers,
  and both clear :data:`MIN_CONFIDENCE` by under 0.03 on partial credit from
  corroborators that individually agree less than a quarter of the time. Raising
  the bar until those two disappear would be fitting the rule to two known
  cases; they are documented, not tuned away, and the first of them additionally
  claims 74754R301 and so blocks the true 74754R202 -> 74754R301 reverse split —
  which scores 0.579 on its own, below the bar, so preferring the pairing that
  orphans no better candidate would not have recovered it either. Both wrong
  pairs are the only accepted ones with *no* issuer-name agreement in a cohort
  of ten or fewer, which looks like a rule until you notice that five genuine
  successions on the same boundary also have none: a SPAC that completes its
  merger really is renamed (ACASTI PHARMA -> GRACE THERAPEUTICS, SWIFTMERGE ->
  ALEANNA, EXCELFIN -> BAIRD MEDICAL, THUNDER BRIDGE IV -> COINCHECK, PIERIS ->
  PALVELLA). Every threshold that separates the two wrong pairs from those five
  does so by less than one switcher or less than 0.01 of name similarity.
* **SPAC units, rights and warrants.** These are ordinary equity lines to a 13F
  and to :func:`read_positions`. They separate from their units, expire and
  convert en masse across a small shared holder base of specialists, which is
  the same shape a succession has. The second known false positive above is one
  of these. Nothing here identifies them — the leg is not in the data.
* **Fund families.** Direxion moved its whole shelf from CUSIP base 25460G to
  25461A in 2024Q4 and the same managers hold several of its series, so which
  old series became which new one is not identifiable from holdings alone.
  :data:`AMBIGUITY_MARGIN` refuses a pairing only when a *rival* pair scores
  within 0.05 of it, and shelf reissues usually do not collide that closely:
  the same boundary produced twelve accepted fund-family pairings (four
  ProShares 74347G, two ProShares TR II, one more ProShares, GraniteShares,
  ETF Series Solutions, Investment Managers Series Trust and two Series
  Portfolios Trust -> Tidal ETF Trust) and the margin fired on none of them.
  Spot checks of `titleOfClass` say most of those guesses are right, but they
  are guesses: within a shelf the corroborators are weak, because the issuer
  name is the trust's for every series and the share ratio is whatever the
  fund's own reverse split was.
* **A one-for-one merger with a lightly held acquirer.** The ratio test above
  has no power when the exchange ratio is itself 1.0, because then converting
  and not converting look identical. A stock-for-stock merger at parity into an
  acquirer held by fewer than :data:`MAX_PRECURSOR_SHARE` of the combined base
  is indistinguishable from a rename in 13F data alone.
* **Perfect precision.** Two unrelated micro-caps that both reissue in the same
  quarter and share a small-cap holder base can look like one security renamed.
  The corroborators make it rare, not impossible, which is why every accepted
  succession carries its evidence and a confidence rather than a bare boolean.
"""

from __future__ import annotations

import bisect
import math
import statistics
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher

import duckdb

from filingscope.normalize.issuers import (
    choose_display_name,
    cusip6,
    has_valid_check_digit,
    normalize_issuer_name,
    strip_class_suffix,
)
from filingscope.normalize.units import implied_price

# --- position change vocabulary -------------------------------------------

EXITED = "EXITED"
NEW = "NEW"
CONTINUED = "CONTINUED"

# --- detection thresholds --------------------------------------------------

#: A candidate identifier must have this many distinct managers behind it.
#: Below it the "consensus" is a handful of filers and the evidence is anecdote.
#: The cost is real: a micro-cap held by six managers that reincorporates is not
#: detectable this way at all.
MIN_HOLDERS = 10

#: How many managers must be seen making the same swap across the boundary.
MIN_SWITCHERS = 8

#: Each side's holder base must overlap the switchers by at least this share.
#: Both directions matter: if only 5% of the old holders moved to B, B is a
#: different security that a few ex-holders happened to buy.
MIN_OVERLAP_SHARE = 0.25

#: Overlap at or above this is treated as total. Half of a security's holders
#: moving in lockstep is already overwhelming, and the remainder is ordinary
#: quarter-over-quarter manager turnover, not evidence against.
CONSENSUS_SATURATION = 0.50

#: Stragglers. The old identifier may keep a minority of holders after the
#: boundary (late filings, amendments restating an old quarter, filers working
#: from a stale security master), and the new identifier may already have a few
#: early adopters before it.
MAX_STRAGGLER_SHARE = 0.15
MAX_PRECURSOR_SHARE = 0.15

#: Managers may hold both identifiers at once only by accounting accident. Above
#: this share of the smaller holder base the two CUSIPs are coexisting
#: securities — two share classes, not one security renamed.
MAX_COEXIST_SHARE = 0.02

#: How close a switcher's share ratio must sit to the cohort median to count as
#: agreeing with it, *relative* to the median. Relative rather than absolute
#: because both flavours of change must be judged the same way: a 1-for-1
#: conversion has a median of 1.0 and a 1-for-20 reverse split a median of 0.05,
#: and an absolute window would be strict on one and meaningless on the other.
SHARE_RATIO_TOLERANCE = 0.02

#: A cluster of one manager is not an agreement. Below this many switchers on
#: the same ratio there is no observable exchange ratio, the succession records
#: none, and share counts are left exactly as filed rather than restated by a
#: number one filer's rounding produced.
MIN_CONVERSION_CLUSTER = 2

#: How far the switchers' aggregate position value may move across one quarter
#: and still corroborate. Wide on purpose: this is the weakest signal, prices
#: move, and raw values carry §8.1 scale noise that would otherwise veto a
#: correct match. Note this is value, not price — a reverse split multiplies the
#: price by design and must not be penalised for it.
VALUE_RATIO_FLOOR = 0.15
VALUE_RATIO_PLAIN_LOW = 0.40
VALUE_RATIO_PLAIN_HIGH = 2.50
VALUE_RATIO_CEILING = 6.00

WEIGHT_CONSENSUS = 0.50
WEIGHT_SHARES = 0.20
WEIGHT_NAME = 0.15
WEIGHT_VALUE = 0.08
BONUS_CINS_PREFIX = 0.07

#: Characters 1-6 of a CUSIP *are* the issuer; only 7-8 identify the issue. Two
#: identifiers sharing that base are therefore two securities of one company,
#: which is exactly what a reverse split or a new share class produces — and it
#: is a structural fact, not a heuristic like a name or a holder overlap.
#:
#: Measured across eight boundaries and 431 recorded successions: where the base
#: matches, the issuer *name* also matches 98.4% of the time; where it differs,
#: 47.8%. That is a stronger signal than the CINS prefix already bonused above,
#: so it is weighted above it.
#:
#: It buys recall, not precision. Genuine same-issuer successions were clustering
#: just under the gate — SOS LIMITED, LUXURBAN HOTELS, SOBR SAFE, URBAN ONE,
#: GEOVAX LABS, all name-identical on both sides, all scoring 0.61-0.64 against
#: MIN_CONFIDENCE 0.65. A de-SPAC gets nothing here, correctly: a blank-cheque
#: company merging into a target genuinely changes issuer, so the bases differ.
BONUS_SAME_ISSUER = 0.10

#: A CUSIP that fails its own check digit is probably a transcription error
#: (§8.7), and the "succession" of a typo is a data-entry artefact rather than a
#: corporate action. Halve rather than veto: the consensus may still be real.
BAD_CHECK_DIGIT_PENALTY = 0.5

#: An identifier's successor must be the clear best explanation. If a second
#: candidate scores within this of the winner, the assignment is a coin flip and
#: nothing is recorded. This is what a fund family costs you: Direxion moved its
#: whole shelf from base 25460G to 25461A in 2024Q4 and the same managers hold
#: several of its series, so the switcher sets of different funds overlap and the
#: pairing between them is not identifiable from holdings alone.
AMBIGUITY_MARGIN = 0.05

#: Accept threshold. Deliberately above the consensus weight plus the value
#: weight (0.58): a perfect holder overlap and a plausible value move are not
#: enough on their own, because two unrelated micro-caps that both reissue in
#: the same quarter and share a handful of small-cap holders can produce exactly
#: that pattern. Something about the *security* — its share ratio or its
#: name — has to agree as well. Conversely nothing can be accepted on a matching
#: name alone, since consensus is a hard gate before the score is even computed.
MIN_CONFIDENCE = 0.65


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PeriodPosition:
    """One manager's position in one security for one period.

    Deliberately not tied to :class:`~filingscope.parse.models.Holding`: the
    detector runs over whole periods of many managers, which is a Layer 2/3
    shape, and it must be equally feedable from `norm.position` or from a raw
    bulk TSV query.
    """

    period: date
    cik: str
    cusip: str
    shares: int
    value: int
    issuer_name: str | None = None


def _index(positions: Iterable[PeriodPosition]) -> dict[str, dict[str, PeriodPosition]]:
    """`cusip -> cik -> position`, summing a manager's rows for one security.

    Sub-adviser lots (§8.3) arrive as separate rows and must be one position
    here, or a manager appears in the holder count once per lot and the
    consensus counts are inflated.
    """
    out: dict[str, dict[str, PeriodPosition]] = {}
    for p in positions:
        if not p.cusip or not p.cik:
            continue
        by_cik = out.setdefault(p.cusip.upper(), {})
        existing = by_cik.get(p.cik)
        if existing is None:
            by_cik[p.cik] = PeriodPosition(
                period=p.period,
                cik=p.cik,
                cusip=p.cusip.upper(),
                shares=p.shares or 0,
                value=p.value or 0,
                issuer_name=p.issuer_name,
            )
        else:
            by_cik[p.cik] = PeriodPosition(
                period=existing.period,
                cik=existing.cik,
                cusip=existing.cusip,
                shares=existing.shares + (p.shares or 0),
                value=existing.value + (p.value or 0),
                issuer_name=existing.issuer_name or p.issuer_name,
            )
    return out


def _lone_period(positions: Sequence[PeriodPosition], label: str) -> date | None:
    """The one period on this side of a boundary, or None if there are no rows.

    A whole side may legitimately be empty — a manager's first or last filing —
    but it may never hold two periods: the diff sums them into one position and
    then reports the difference against the other side as a trade.
    """
    periods = {p.period for p in positions}
    if len(periods) > 1:
        raise ValueError(
            f"{label} must contain exactly one period, got {sorted(periods)}. "
            "Mixing periods on one side of a boundary destroys the diff — use "
            "detect_successions_over_periods() for a multi-period series."
        )
    return periods.pop() if periods else None


def _sole_period(positions: Sequence[PeriodPosition], label: str) -> date:
    period = _lone_period(positions, label)
    if period is None:
        raise ValueError(f"{label} must contain exactly one period, got none")
    return period


# ---------------------------------------------------------------------------
# Evidence and verdicts
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SuccessionEvidence:
    """Everything the decision was made from, kept so it can be argued with."""

    holders_before: int
    holders_after: int
    switching_managers: int
    coexisting_holders: int
    straggler_holders: int  # still filing the old identifier after the boundary
    precursor_holders: int  # already filing the new identifier before it
    overlap_old: float
    overlap_new: float
    share_ratio: float | None
    share_ratio_agreement: float
    value_ratio: float | None
    price_ratio: float | None
    name_agreement: float
    name_similarity: float
    cins_prefix_changed: bool
    check_digits_ok: bool | None
    shares_one_for_one: bool
    #: The exchange ratio itself, estimated as the largest cluster of switchers
    #: on one value rather than as the median. See :func:`_conversion_factor`.
    conversion_factor: float | None = None
    conversion_agreement: float = 0.0
    #: Managers already on the new identifier before the boundary who are still
    #: on it after, and never held the old one — and what their own share counts
    #: did. In a reissue they convert with everybody else; an acquirer's own
    #: holders do not.
    #: Whether both identifiers share CUSIP 1-6. Recorded because it now
    #: carries the largest single bonus, and an unrecorded bonus cannot be
    #: audited or re-measured without recomputing it from raw cusips.
    same_issuer_base: bool = False
    carryover_holders: int = 0
    carryover_ratio: float | None = None


@dataclass(frozen=True, slots=True)
class CusipSuccession:
    """CUSIP A became CUSIP B between two periods, on cross-manager evidence."""

    old_cusip: str
    new_cusip: str
    from_period: date
    to_period: date
    confidence: float
    evidence: SuccessionEvidence
    old_name: str | None = None
    new_name: str | None = None
    reasons: tuple[str, ...] = ()

    @property
    def issuer_base_changed(self) -> bool:
        """True when the six-character issuer base moved too, as in a
        redomiciliation. False for a same-issuer reissue (a reverse split)."""
        return cusip6(self.old_cusip) != cusip6(self.new_cusip)

    @property
    def share_factor(self) -> float:
        """Multiplier putting a share count filed under `old_cusip` into
        `new_cusip` terms.

        1.0 when no exchange ratio was observed, so an unmeasured conversion
        leaves the numbers alone instead of scaling them by a guess. Ratios
        within :data:`SHARE_RATIO_TOLERANCE` of parity snap to exactly 1.0:
        inside that window the module already calls the change one-for-one, and
        multiplying an unchanged position by 1.0069 would invent a delta.
        """
        factor = self.evidence.conversion_factor
        if factor is None or factor <= 0 or abs(factor - 1.0) <= SHARE_RATIO_TOLERANCE:
            return 1.0
        return factor


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _comparison_name(name: str | None) -> str | None:
    """§8.7's comparison key, with the class suffix removed first.

    `TEEKAY TANKERS LTD CL A` and `TEEKAY TANKERS LTD` must collide, and
    `TEEKAY CORPORATION` must collide with `TEEKAY CORPORATION LTD` — the
    redomiciliation changed the legal form in the sibling case, which is exactly
    what defeats naive name matching.
    """
    return normalize_issuer_name(strip_class_suffix(name))


def _name_similarity(left: str | None, right: str | None) -> float:
    a, b = _comparison_name(left), _comparison_name(right)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _modal_name(holders: dict[str, PeriodPosition]) -> str | None:
    return choose_display_name(p.issuer_name for p in holders.values())


def _price_ratio(
    before: Iterable[PeriodPosition], after: Iterable[PeriodPosition]
) -> tuple[float | None, float | None]:
    """Aggregate value ratio and implied-price ratio across the switchers.

    The price ratio is the informative one: a 1-for-1 conversion leaves the
    implied price alone except for the market's own move, whereas the value
    ratio also absorbs any share-count change.
    """
    before = list(before)
    after = list(after)
    value_before = sum(p.value for p in before)
    value_after = sum(p.value for p in after)
    shares_before = sum(p.shares for p in before)
    shares_after = sum(p.shares for p in after)

    value_ratio = (value_after / value_before) if value_before > 0 else None
    price_before = implied_price(value_before, shares_before)
    price_after = implied_price(value_after, shares_after)
    price_ratio = (price_after / price_before) if price_before and price_after else None
    return value_ratio, price_ratio


def _value_score(value_ratio: float | None) -> float:
    """1.0 for a plausible one-quarter move in aggregate position value.

    Scored on value rather than implied price on purpose. A reverse split
    multiplies the price by the split factor by construction, so a price-based
    score would veto every reverse-split reissue — which is the single most
    common kind of CUSIP change there is.
    """
    if value_ratio is None or value_ratio <= 0:
        return 0.0
    if VALUE_RATIO_PLAIN_LOW <= value_ratio <= VALUE_RATIO_PLAIN_HIGH:
        return 1.0
    if value_ratio < VALUE_RATIO_PLAIN_LOW:
        span = VALUE_RATIO_PLAIN_LOW - VALUE_RATIO_FLOOR
        return _clamp((value_ratio - VALUE_RATIO_FLOOR) / span)
    span = VALUE_RATIO_CEILING - VALUE_RATIO_PLAIN_HIGH
    return _clamp((VALUE_RATIO_CEILING - value_ratio) / span)


def _conversion_factor(ratios: Sequence[float]) -> tuple[float | None, float]:
    """The exchange ratio the switchers agree on, as a cluster rather than an average.

    A corporate action applies one factor to everybody; managers who also traded
    scatter away from it in both directions. So the median is the wrong
    estimator as soon as more than half the cohort traded, and that is not a
    corner case: SUPER MICRO's 10-for-1 split shows a median of 9.4369 across
    369 switchers, while the largest agreeing cluster sits on exactly 10.0. Same
    for APTIV's 1-for-1 redomiciliation, median 0.9484 against a cluster at 1.0.
    Taking the densest window and reporting *its* median keeps the estimate on
    the corporate action instead of on the trading around it.

    Returns `(factor, agreement)`, agreement being the share of switchers inside
    the winning window. A window of one manager is not an agreement, so it
    returns `(None, 0.0)` and the caller leaves share counts alone.
    """
    ordered = sorted(ratios)
    if len(ordered) < MIN_CONVERSION_CLUSTER:
        return None, 0.0
    best: tuple[int, int] = (0, 0)
    for center in ordered:
        # Same membership test as the agreement score: |r / center - 1| <= tol.
        window = (
            bisect.bisect_left(ordered, center * (1.0 - SHARE_RATIO_TOLERANCE)),
            bisect.bisect_right(ordered, center * (1.0 + SHARE_RATIO_TOLERANCE)),
        )
        if window[1] - window[0] > best[1] - best[0]:
            best = window
    size = best[1] - best[0]
    if size < MIN_CONVERSION_CLUSTER:
        return None, 0.0
    return statistics.median(ordered[best[0] : best[1]]), size / len(ordered)


def _converted_with_the_cohort(ratio: float, factor: float) -> bool:
    """Did this cohort's share counts move with the exchange ratio, or not at all?

    Compared in log space so that a 10-for-1 and a 1-for-10 are judged
    symmetrically. "Not at all" is the acquirer's signature: its own holders are
    paid nothing and restate nothing, so they sit on 1.0 while the target's
    holders sit on the exchange ratio.
    """
    if ratio <= 0 or factor <= 0:
        return True
    return abs(math.log(ratio / factor)) < abs(math.log(ratio))


def _candidate_pairs(
    before: dict[str, dict[str, PeriodPosition]],
    after: dict[str, dict[str, PeriodPosition]],
    vanished: Sequence[str],
    emerged: Sequence[str],
) -> Counter[tuple[str, str]]:
    """Count managers who swapped a vanished identifier for an emerged one.

    Walked manager-first rather than pair-first: only the swaps somebody
    actually made are ever scored, so the market-wide cross product of a few
    thousand disappearing and appearing CUSIPs never gets built.
    """
    vanished_set, emerged_set = set(vanished), set(emerged)
    held_before: dict[str, list[str]] = {}
    held_after: dict[str, list[str]] = {}
    for cusip in vanished_set:
        for cik in before[cusip]:
            held_before.setdefault(cik, []).append(cusip)
    for cusip in emerged_set:
        for cik in after[cusip]:
            held_after.setdefault(cik, []).append(cusip)

    pairs: Counter[tuple[str, str]] = Counter()
    for cik, olds in held_before.items():
        news = held_after.get(cik)
        if not news:
            continue
        for old in olds:
            for new in news:
                pairs[(old, new)] += 1
    return pairs


def _score_pair(
    old: str,
    new: str,
    before: dict[str, dict[str, PeriodPosition]],
    after: dict[str, dict[str, PeriodPosition]],
    from_period: date,
    to_period: date,
    *,
    min_switchers: int,
    min_overlap: float,
) -> CusipSuccession | None:
    """Score one candidate swap, or return None if a hard gate rejects it."""
    old_before = before.get(old, {})
    new_after = after.get(new, {})
    switchers = sorted(set(old_before) & set(new_after))

    if len(switchers) < min_switchers:
        return None

    overlap_old = len(switchers) / len(old_before)
    overlap_new = len(switchers) / len(new_after)
    if overlap_old < min_overlap or overlap_new < min_overlap:
        return None

    # Coexistence is the share-class veto. Two classes of one issuer are held
    # together by many managers in the same period; one security renamed is
    # never held twice at once except by accounting accident.
    coexisting = len(set(old_before) & set(before.get(new, {}))) + len(
        set(after.get(old, {})) & set(new_after)
    )
    allowed_coexist = int(MAX_COEXIST_SHARE * min(len(old_before), len(new_after)))
    if coexisting > allowed_coexist:
        return None

    ratios = [
        new_after[cik].shares / old_before[cik].shares
        for cik in switchers
        if old_before[cik].shares > 0 and new_after[cik].shares > 0
    ]
    share_ratio = statistics.median(ratios) if ratios else None
    if share_ratio:
        agreeing = sum(1 for r in ratios if abs(r / share_ratio - 1.0) <= SHARE_RATIO_TOLERANCE)
        share_agreement = agreeing / len(ratios)
    else:
        share_agreement = 0.0
    conversion, conversion_agreement = _conversion_factor(ratios)

    # The other half of the acquisition guard. `emerged` measures the successor's
    # pre-existing holders as a share of its post-boundary base, which a widely
    # held target dilutes below the threshold on its own: 200 target holders
    # arriving at a 25-holder acquirer make those 25 only 13% of the result. But
    # a reissued identifier belongs to the same security, so the managers who
    # were already filing it convert exactly like the switchers do (LAM RESEARCH:
    # 116 of them, median 10.0 against a cohort factor of 10.0). An acquirer's
    # own holders keep their share counts through the exchange, so they sit on
    # 1.0 while the arrivals sit on the ratio. A cohort below `min_switchers` is
    # anecdote here for the same reason it is anecdote in the consensus.
    new_before = before.get(new, {})
    carryover = (set(new_before) & set(new_after)) - set(old_before)
    carry_ratios = [
        new_after[cik].shares / new_before[cik].shares
        for cik in carryover
        if new_before[cik].shares > 0 and new_after[cik].shares > 0
    ]
    carry_ratio = statistics.median(carry_ratios) if carry_ratios else None
    if (
        conversion is not None
        and abs(conversion - 1.0) > SHARE_RATIO_TOLERANCE
        and carry_ratio is not None
        and len(carry_ratios) >= min_switchers
        and not _converted_with_the_cohort(carry_ratio, conversion)
    ):
        return None

    value_ratio, price_ratio = _price_ratio(
        (old_before[cik] for cik in switchers), (new_after[cik] for cik in switchers)
    )

    # Per-manager name agreement beats comparing two modal strings: it asks
    # whether each switcher called both identifiers the same thing.
    matched_names = sum(
        1
        for cik in switchers
        if (n := _comparison_name(old_before[cik].issuer_name))
        and n == _comparison_name(new_after[cik].issuer_name)
    )
    name_agreement = matched_names / len(switchers)
    old_name = _modal_name(old_before)
    new_name = _modal_name(new_after)
    name_similarity = _name_similarity(old_name, new_name)

    consensus = _clamp(min(overlap_old, overlap_new) / CONSENSUS_SATURATION)
    name_score = max(name_agreement, _clamp((name_similarity - 0.5) / 0.5))
    value_score = _value_score(value_ratio)
    cins_changed = old[:1].isalpha() and new[:1].isalpha() and old[:1].upper() != new[:1].upper()
    same_issuer = old[:6].upper() == new[:6].upper()

    confidence = (
        WEIGHT_CONSENSUS * consensus
        + WEIGHT_SHARES * share_agreement
        + WEIGHT_NAME * name_score
        + WEIGHT_VALUE * value_score
        + (BONUS_CINS_PREFIX if cins_changed else 0.0)
        + (BONUS_SAME_ISSUER if same_issuer else 0.0)
    )

    old_ok = has_valid_check_digit(old)
    new_ok = has_valid_check_digit(new)
    check_digits_ok = None if old_ok is None or new_ok is None else (old_ok and new_ok)
    if check_digits_ok is not True:
        # The same-issuer bonus is withdrawn first, not merely scaled. A CUSIP
        # transcription slip is almost always in characters 7-9 -- the issue code
        # or the check digit -- which leaves 1-6 untouched, so `same_issuer` is
        # True for essentially every typo pair. Scaling the bonus along with the
        # rest leaves `(base + 0.10) * 0.5 = base*0.5 + 0.05`, a net lift on
        # precisely the class §8.7 exists to discount: a filer mis-keying
        # 037833100 as 037833108 would score half a penalty step *closer* to
        # being recorded as a corporate action.
        if same_issuer:
            confidence -= BONUS_SAME_ISSUER
        confidence *= BAD_CHECK_DIGIT_PENALTY

    one_for_one = share_ratio is not None and abs(share_ratio - 1.0) <= SHARE_RATIO_TOLERANCE

    evidence = SuccessionEvidence(
        holders_before=len(old_before),
        holders_after=len(new_after),
        switching_managers=len(switchers),
        coexisting_holders=coexisting,
        straggler_holders=len(after.get(old, {})),
        precursor_holders=len(before.get(new, {})),
        overlap_old=overlap_old,
        overlap_new=overlap_new,
        share_ratio=share_ratio,
        share_ratio_agreement=share_agreement,
        value_ratio=value_ratio,
        price_ratio=price_ratio,
        name_agreement=name_agreement,
        name_similarity=name_similarity,
        cins_prefix_changed=cins_changed,
        same_issuer_base=same_issuer,
        check_digits_ok=check_digits_ok,
        shares_one_for_one=one_for_one,
        conversion_factor=conversion,
        conversion_agreement=conversion_agreement,
        carryover_holders=len(carryover),
        carryover_ratio=carry_ratio,
    )

    return CusipSuccession(
        old_cusip=old,
        new_cusip=new,
        from_period=from_period,
        to_period=to_period,
        confidence=_clamp(confidence),
        evidence=evidence,
        old_name=old_name,
        new_name=new_name,
        reasons=_reasons(old, new, evidence),
    )


def _reasons(old: str, new: str, e: SuccessionEvidence) -> tuple[str, ...]:
    """The evidence as sentences, to be attached to the CONTINUED position.

    A suppressed exit is a claim about a corporate action the engine inferred
    rather than read, so it has to be able to show its work to whoever is
    staring at a position that did not move.
    """
    out = [
        f"cross_manager_consensus: {e.switching_managers} manager(s) replaced {old} with "
        f"{new} across the boundary — {e.overlap_old:.0%} of the {e.holders_before} holders "
        f"of {old} and {e.overlap_new:.0%} of the {e.holders_after} holders of {new}"
    ]
    if e.shares_one_for_one:
        out.append(
            f"share_continuity: median share ratio 1.00 with "
            f"{e.share_ratio_agreement:.0%} of switchers on it — a one-for-one conversion"
        )
    elif e.share_ratio is not None:
        out.append(
            f"share_continuity: median share ratio {e.share_ratio:.4f} with "
            f"{e.share_ratio_agreement:.0%} of switchers on it"
        )
    if e.conversion_factor is not None and abs(e.conversion_factor - 1.0) > SHARE_RATIO_TOLERANCE:
        out.append(
            f"share_conversion: {e.conversion_factor:.4f} share(s) of {new} per share of {old}, "
            f"the ratio {e.conversion_agreement:.0%} of switchers agree on — share counts before "
            "the boundary are restated by it, so the change in size is not the change in shares"
        )
    if e.name_agreement > 0:
        out.append(
            f"issuer_name_agreement: {e.name_agreement:.0%} of switchers reported the same "
            "issuer name for both identifiers (supporting only — names are free text, §8.7)"
        )
    if e.value_ratio is not None:
        priced = f", implied price {e.price_ratio:.2f}x" if e.price_ratio is not None else ""
        out.append(
            f"value_continuity: the switchers' aggregate position value moved "
            f"{e.value_ratio:.2f}x across the boundary{priced}"
        )
    if e.same_issuer_base:
        out.append(
            f"same_issuer_base: both identifiers are {old[:6]}xxx — CUSIP 1-6 is the issuer "
            "and only 7-8 the issue, so this is one company's security being reissued"
        )
    if e.cins_prefix_changed:
        out.append(
            f"cins_prefix_change: {old[0]} -> {new[0]} — the country block moved, which is "
            "characteristic of a redomiciliation rather than a new security"
        )
    if e.straggler_holders:
        out.append(
            f"stragglers: {e.straggler_holders} manager(s) still filed {old} after the "
            "boundary; late filings and amendments keep the old identifier alive"
        )
    if e.check_digits_ok is not True:
        out.append(
            f"check_digit_suspect: {old} and/or {new} does not satisfy its own check digit, "
            "so one of them may be a transcription error rather than a real identifier"
        )
    return tuple(out)


def detect_successions(
    before: Sequence[PeriodPosition],
    after: Sequence[PeriodPosition],
    *,
    min_holders: int = MIN_HOLDERS,
    min_switchers: int = MIN_SWITCHERS,
    min_overlap: float = MIN_OVERLAP_SHARE,
    min_confidence: float = MIN_CONFIDENCE,
    ambiguity_margin: float = AMBIGUITY_MARGIN,
) -> tuple[CusipSuccession, ...]:
    """Find identifier changes across one period boundary, from consensus alone.

    `before` and `after` are every manager's positions for two adjacent periods.
    A candidate is a CUSIP that all but vanished paired with one that all but
    appeared; it survives only if a large, overlapping set of managers made the
    same swap and the two never coexist in one manager's book.
    """
    if not before or not after:
        return ()
    from_period = _sole_period(before, "before")
    to_period = _sole_period(after, "after")

    before_idx = _index(before)
    after_idx = _index(after)

    vanished = [
        cusip
        for cusip, holders in before_idx.items()
        if len(holders) >= min_holders
        and len(after_idx.get(cusip, {})) / len(holders) <= MAX_STRAGGLER_SHARE
    ]
    # A successor must be genuinely new. An acquirer's CUSIP already carries a
    # large holder base before the boundary and is excluded here, which is what
    # keeps a takeover from being reported as the target being renamed.
    emerged = [
        cusip
        for cusip, holders in after_idx.items()
        if len(holders) >= min_holders
        and len(before_idx.get(cusip, {})) / len(holders) <= MAX_PRECURSOR_SHARE
    ]
    if not vanished or not emerged:
        return ()

    scored: list[CusipSuccession] = []
    for (old, new), switchers in _candidate_pairs(before_idx, after_idx, vanished, emerged).items():
        if switchers < min_switchers:
            continue
        verdict = _score_pair(
            old,
            new,
            before_idx,
            after_idx,
            from_period,
            to_period,
            min_switchers=min_switchers,
            min_overlap=min_overlap,
        )
        if verdict is not None:
            scored.append(verdict)

    # One identifier can have only one successor, and one successor only one
    # predecessor. Competitors are counted across *every* pair that cleared the
    # hard gates, including ones below the accept threshold: a near-miss rival
    # still means the pairing is not identifiable, and a genuine one-to-many
    # split (a spin-off) is out of scope rather than guessed at.
    by_old: dict[str, list[CusipSuccession]] = {}
    by_new: dict[str, list[CusipSuccession]] = {}
    for s in scored:
        by_old.setdefault(s.old_cusip, []).append(s)
        by_new.setdefault(s.new_cusip, []).append(s)

    # Within the ambiguity margin — and only there — a candidate that shares its
    # successor's issuer base takes precedence over one that does not. CUSIP 1-6
    # *is* the issuer, so such a pair is one company reissuing its own security
    # while its rival is two companies that merely share holders. Two candidates
    # inside the margin are indistinguishable on score by definition; this says
    # which to believe when exactly one of them is structurally supported.
    #
    # Expressed as a sort bump of exactly `ambiguity_margin`: enough to overtake
    # any rival inside the margin, never enough to overtake one outside it, so
    # it cannot promote a candidate over a clearly better answer.
    #
    # Requires *exactly one* same-issuer candidate. Several means the choice is
    # between securities of one issuer, which is the case AMBIGUITY_MARGIN exists
    # for — Direxion's shelf move is unaffected, since every candidate there is
    # cross-issuer.
    #
    # That `== 1` is defensive rather than load-bearing, and mutation testing
    # says so: relaxing it to `>= 1` changes no outcome, because the rival
    # exclusion below drops only *cross-issuer* rivals, so a second same-issuer
    # candidate keeps the pairing ambiguous on its own. Kept because it states
    # the intent at the point the set is built, rather than leaving the property
    # to be re-derived from the exclusion twenty lines later.
    preferred: set[int] = set()
    for successor, candidates in by_new.items():
        best = max(c.confidence for c in candidates)
        near = [c for c in candidates if best - c.confidence <= ambiguity_margin]
        same = [c for c in near if c.old_cusip[:6].upper() == successor[:6].upper()]
        if len(same) == 1 and len(near) > 1:
            preferred.add(id(same[0]))

    scored.sort(
        key=lambda s: (
            -(s.confidence + (ambiguity_margin if id(s) in preferred else 0.0)),
            s.old_cusip,
            s.new_cusip,
        )
    )
    claimed: set[str] = set()
    accepted: list[CusipSuccession] = []
    for s in scored:
        if s.confidence < min_confidence:
            continue
        if s.old_cusip in claimed or s.new_cusip in claimed:
            continue
        rival = max(
            (
                other.confidence
                for other in by_old[s.old_cusip] + by_new[s.new_cusip]
                if other is not s
                # A cross-issuer rival does not make a same-issuer pairing
                # ambiguous: they are claims about different companies.
                and not (
                    id(s) in preferred
                    and other.new_cusip == s.new_cusip
                    and other.old_cusip[:6].upper() != s.new_cusip[:6].upper()
                )
            ),
            default=0.0,
        )
        # Claim both identifiers either way: an ambiguous winner must not leave
        # its runner-up free to be recorded as the answer instead.
        claimed.add(s.old_cusip)
        claimed.add(s.new_cusip)
        if rival > s.confidence - ambiguity_margin:
            continue
        accepted.append(s)

    accepted.sort(key=lambda s: (s.from_period, s.old_cusip))
    return tuple(accepted)


def detect_successions_over_periods(
    positions: Iterable[PeriodPosition],
    *,
    min_holders: int = MIN_HOLDERS,
    min_switchers: int = MIN_SWITCHERS,
    min_overlap: float = MIN_OVERLAP_SHARE,
    min_confidence: float = MIN_CONFIDENCE,
    ambiguity_margin: float = AMBIGUITY_MARGIN,
) -> tuple[CusipSuccession, ...]:
    """Run the detector over every adjacent boundary in a multi-period series.

    Boundaries are taken between consecutive *observed* periods, not consecutive
    calendar quarters: a gap in the loaded history still gets compared, which is
    what makes the rule usable before the whole archive is ingested. The cost is
    that a wide gap weakens the consensus — over seven quarters only 113 of
    Teekay's 203 holders are still there to be seen switching, against 114 of
    157 across the single quarter the change actually happened in.
    """
    by_period: dict[date, list[PeriodPosition]] = {}
    for p in positions:
        by_period.setdefault(p.period, []).append(p)

    out: list[CusipSuccession] = []
    ordered = sorted(by_period)
    for earlier, later in zip(ordered, ordered[1:], strict=False):
        out.extend(
            detect_successions(
                by_period[earlier],
                by_period[later],
                min_holders=min_holders,
                min_switchers=min_switchers,
                min_overlap=min_overlap,
                min_confidence=min_confidence,
                ambiguity_margin=ambiguity_margin,
            )
        )
    return tuple(out)


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SuccessionResolver:
    """Maps any CUSIP — old, current, or unknown — onto one stable entity id.

    The id is derived from the *earliest* identifier the chain is known to have
    had, not the current one, because history is normally extended forwards:
    ingesting another quarter appends successors and leaves every existing id
    alone. Discovering an *earlier* predecessor does re-root a chain, which is
    the honest tradeoff — the alternative, keying on the current identifier,
    re-ids every entity on every corporate action instead.
    """

    successions: tuple[CusipSuccession, ...] = ()
    successor: dict[str, CusipSuccession] = field(default_factory=dict)
    predecessor: dict[str, CusipSuccession] = field(default_factory=dict)

    def origin(self, cusip: str) -> str:
        """Walk back to the earliest known identifier for this security."""
        current = (cusip or "").upper()
        seen = {current}
        while (edge := self.predecessor.get(current)) is not None:
            if edge.old_cusip in seen:  # defensive: a cycle would hang the walk
                break
            current = edge.old_cusip
            seen.add(current)
        return current

    def current(self, cusip: str) -> str:
        """Walk forward to the identifier the security trades under today."""
        node = (cusip or "").upper()
        seen = {node}
        while (edge := self.successor.get(node)) is not None:
            if edge.new_cusip in seen:
                break
            node = edge.new_cusip
            seen.add(node)
        return node

    def entity_id(self, cusip: str) -> str:
        """A stable key for the security across every identifier it has had.

        Unknown CUSIPs resolve to themselves, so this is safe to apply to the
        whole book rather than only to securities with a known succession.
        """
        return f"E:{self.origin(cusip)}"

    def chain(self, cusip: str) -> tuple[str, ...]:
        """Every identifier this security has carried, oldest first."""
        node = self.origin(cusip)
        out = [node]
        while (edge := self.successor.get(node)) is not None:
            if edge.new_cusip in out:
                break
            node = edge.new_cusip
            out.append(node)
        return tuple(out)

    def edge_between(self, old: str, new: str) -> CusipSuccession | None:
        """The succession record linking two identifiers, directly or via a chain.

        Carries the same `seen` guard as every other walk here. Without it a
        cycle in the stored table hangs the caller rather than answering wrongly,
        and :func:`classify_changes` calls this for every position whose CUSIP
        set moved — one bad edge would stall a whole diff.
        """
        old, new = (old or "").upper(), (new or "").upper()
        node = old
        seen = {node}
        while (edge := self.successor.get(node)) is not None:
            if edge.new_cusip == new:
                return edge
            if edge.new_cusip in seen:
                break
            node = edge.new_cusip
            seen.add(node)
        return None

    def share_factor(self, cusip: str) -> float:
        """Multiplier putting a share count filed under `cusip` into the terms of
        the identifier the security trades under now.

        The product along the chain, so a security that reverse-split and then
        split again is still comparable with itself. 1.0 for anything unknown,
        which is what makes it safe to apply to every row in the book.
        """
        node = (cusip or "").upper()
        seen = {node}
        factor = 1.0
        while (edge := self.successor.get(node)) is not None:
            if edge.new_cusip in seen:
                break
            factor *= edge.share_factor
            node = edge.new_cusip
            seen.add(node)
        return factor


def _breaks_a_cycle(edge: CusipSuccession, forward: dict[str, CusipSuccession]) -> bool:
    """Would adding `edge` to `forward` close a loop?"""
    target = edge.old_cusip.upper()
    node = edge.new_cusip.upper()
    seen = {node}
    while node != target:
        nxt = forward.get(node)
        if nxt is None:
            return False
        node = nxt.new_cusip.upper()
        if node in seen:
            return False
        seen.add(node)
    return True


def build_resolver(successions: Iterable[CusipSuccession]) -> SuccessionResolver:
    """Index successions into a resolver, keeping the best edge on a conflict."""
    best_forward: dict[str, CusipSuccession] = {}
    best_backward: dict[str, CusipSuccession] = {}
    for s in successions:
        old, new = s.old_cusip.upper(), s.new_cusip.upper()
        incumbent = best_forward.get(old)
        if incumbent is None or s.confidence > incumbent.confidence:
            best_forward[old] = s
        incumbent = best_backward.get(new)
        if incumbent is None or s.confidence > incumbent.confidence:
            best_backward[new] = s

    # Keep only edges both maps agree on, so the chain is a simple path and
    # origin()/current() cannot disagree about which way a fork goes.
    agreed = [s for old, s in best_forward.items() if best_backward.get(s.new_cusip.upper()) is s]
    # Mutual agreement is not enough: A -> B and B -> A agree with each other,
    # and a cycle has no earliest identifier at all, so origin() would answer
    # "B" for A and "A" for B and hand one security two entity ids without
    # raising anything. Time can only run one way, so the weaker edge of a cycle
    # is the one that is wrong; insert strongest first and drop any edge that
    # closes a loop.
    forward: dict[str, CusipSuccession] = {}
    for s in sorted(agreed, key=lambda s: (-s.confidence, s.old_cusip, s.new_cusip)):
        if not _breaks_a_cycle(s, forward):
            forward[s.old_cusip.upper()] = s
    backward = {s.new_cusip.upper(): s for s in forward.values()}
    return SuccessionResolver(
        successions=tuple(sorted(forward.values(), key=lambda s: (s.from_period, s.old_cusip))),
        successor=forward,
        predecessor=backward,
    )


# ---------------------------------------------------------------------------
# Period-over-period position changes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PositionChange:
    """What one manager did to one security between two periods.

    Keyed on the resolved entity rather than the CUSIP, so an identifier change
    is a CONTINUED position carrying the evidence for that claim instead of an
    EXITED row next to a NEW one.
    """

    cik: str
    entity_id: str
    status: str
    from_period: date | None
    to_period: date | None
    from_cusips: tuple[str, ...]
    to_cusips: tuple[str, ...]
    from_shares: int
    to_shares: int
    from_value: int
    to_value: int
    issuer_name: str | None = None
    succession: CusipSuccession | None = None
    #: Both sides restated into the terms of the identifier the security ends
    #: the chain under, so that they can be subtracted. Equal to the raw counts
    #: unless a succession carried an exchange ratio. `from_shares` and
    #: `to_shares` stay exactly as filed — a split is a correction to make the
    #: comparison meaningful, not a licence to rewrite what a manager reported.
    adjusted_from_shares: int = 0
    adjusted_to_shares: int = 0
    #: The exchange ratio applied, `None` when no succession explains this row.
    share_factor: float | None = None

    @property
    def identifier_changed(self) -> bool:
        if not self.from_cusips or not self.to_cusips:
            return False
        return self.from_cusips != self.to_cusips

    @property
    def split_adjusted(self) -> bool:
        """True when the two sides were on different share bases.

        The flag consumers need: without it a 10-for-1 split that also changed
        the CUSIP turns a suppressed exit into a silent 900% purchase.
        """
        return self.share_factor is not None and self.share_factor != 1.0

    @property
    def share_delta(self) -> int:
        """Change in shares, on one share basis. Zero for a manager who did
        nothing across a split, not +900%."""
        return self.adjusted_to_shares - self.adjusted_from_shares

    @property
    def evidence(self) -> tuple[str, ...]:
        return self.succession.reasons if self.succession is not None else ()


@dataclass(frozen=True, slots=True)
class ChangeReport:
    """The corrected diff, alongside what a CUSIP-keyed diff would have said.

    Both counts are kept because the difference is the whole point: it is the
    number of exits and initiations that were never real.
    """

    from_period: date | None
    to_period: date | None
    changes: tuple[PositionChange, ...]
    naive_exits: int
    naive_new: int
    successions_applied: tuple[CusipSuccession, ...]

    @property
    def exits(self) -> tuple[PositionChange, ...]:
        return tuple(c for c in self.changes if c.status == EXITED)

    @property
    def new_positions(self) -> tuple[PositionChange, ...]:
        return tuple(c for c in self.changes if c.status == NEW)

    @property
    def suppressed(self) -> tuple[PositionChange, ...]:
        """Positions a CUSIP-keyed diff would have split into an exit and a buy."""
        return tuple(c for c in self.changes if c.status == CONTINUED and c.succession is not None)

    @property
    def suppressed_exits(self) -> int:
        return self.naive_exits - len(self.exits)

    @property
    def suppressed_new(self) -> int:
        return self.naive_new - len(self.new_positions)


def classify_changes(
    before: Sequence[PeriodPosition],
    after: Sequence[PeriodPosition],
    resolver: SuccessionResolver | None = None,
) -> tuple[PositionChange, ...]:
    """Diff two periods per manager, on resolved entities rather than CUSIPs.

    With `resolver=None` this is the naive CUSIP-keyed diff — the one that
    reports Estabrook as exiting Teekay and buying it back. Pass a resolver and
    the same input yields one CONTINUED position with the evidence attached.
    """
    resolver = resolver or SuccessionResolver()
    # Same validation detect_successions has, and for the same reason: one side
    # holding two quarters sums a 100-share position into 200 and then reports a
    # -100 delta against the other side. Empty is fine — that is an entire book
    # arriving or leaving — so this permits none, not only exactly one.
    from_period = _lone_period(before, "before")
    to_period = _lone_period(after, "after")

    def bucket(
        positions: Sequence[PeriodPosition],
    ) -> dict[tuple[str, str], list[PeriodPosition]]:
        out: dict[tuple[str, str], list[PeriodPosition]] = {}
        for p in positions:
            if not p.cusip or not p.cik:
                continue
            out.setdefault((p.cik, resolver.entity_id(p.cusip)), []).append(p)
        return out

    before_b, after_b = bucket(before), bucket(after)

    def restated(rows: Sequence[PeriodPosition]) -> int:
        """Share counts on the chain's final basis, so the two sides subtract."""
        return round(sum((p.shares or 0) * resolver.share_factor(p.cusip) for p in rows))

    changes: list[PositionChange] = []
    for key in sorted(set(before_b) | set(after_b)):
        cik, entity = key
        olds = before_b.get(key, [])
        news = after_b.get(key, [])
        old_cusips = tuple(sorted({p.cusip.upper() for p in olds}))
        new_cusips = tuple(sorted({p.cusip.upper() for p in news}))

        if olds and news:
            status = CONTINUED
        elif news:
            status = NEW
        else:
            status = EXITED

        succession = None
        if status == CONTINUED and old_cusips != new_cusips:
            # Attach the edge for the actual pair this manager moved between,
            # so the evidence shown is the evidence for this switch.
            for old in old_cusips:
                for new in new_cusips:
                    if old == new:
                        continue
                    succession = resolver.edge_between(old, new)
                    if succession is not None:
                        break
                if succession is not None:
                    break

        share_factor = None
        if succession is not None:
            # The product along the chain rather than this one edge's ratio, so
            # two hops between the periods compose instead of the last one
            # winning.
            share_factor = resolver.share_factor(succession.old_cusip) / resolver.share_factor(
                succession.new_cusip
            )

        names = [p.issuer_name for p in (news or olds) if p.issuer_name]
        changes.append(
            PositionChange(
                cik=cik,
                entity_id=entity,
                status=status,
                from_period=olds[0].period if olds else from_period,
                to_period=news[0].period if news else to_period,
                from_cusips=old_cusips,
                to_cusips=new_cusips,
                from_shares=sum(p.shares or 0 for p in olds),
                to_shares=sum(p.shares or 0 for p in news),
                from_value=sum(p.value or 0 for p in olds),
                to_value=sum(p.value or 0 for p in news),
                issuer_name=choose_display_name(names),
                succession=succession,
                adjusted_from_shares=restated(olds),
                adjusted_to_shares=restated(news),
                share_factor=share_factor,
            )
        )
    return tuple(changes)


def diff_positions(
    before: Sequence[PeriodPosition],
    after: Sequence[PeriodPosition],
    *,
    resolver: SuccessionResolver | None = None,
) -> ChangeReport:
    """Corrected period-over-period diff plus the naive counts it replaces."""
    naive = classify_changes(before, after, None)
    corrected = classify_changes(before, after, resolver)
    applied = tuple(
        dict.fromkeys(
            c.succession for c in corrected if c.succession is not None
        )  # dedup, order-preserving
    )
    return ChangeReport(
        from_period=_lone_period(before, "before"),
        to_period=_lone_period(after, "after"),
        changes=corrected,
        naive_exits=sum(1 for c in naive if c.status == EXITED),
        naive_new=sum(1 for c in naive if c.status == NEW),
        successions_applied=applied,
    )


# ---------------------------------------------------------------------------
# ref.cusip_succession
# ---------------------------------------------------------------------------

SUCCESSION_TABLE = "ref.cusip_succession"

_CREATE_SQL = """
CREATE SCHEMA IF NOT EXISTS ref;

-- §8.5 — inferred identifier successions.
--
-- `ref` rather than `norm`: this is reference data about securities, derived
-- from every manager at once rather than from any one filing, and it is an
-- input to the position diff rather than an output of the per-filing pipeline.
-- It is still fully rebuildable from Layer 1 — nothing here is hand-curated,
-- and no CUSIP-history vendor is involved.
CREATE TABLE IF NOT EXISTS ref.cusip_succession (
    old_cusip             VARCHAR NOT NULL,
    new_cusip             VARCHAR NOT NULL,
    from_period           DATE    NOT NULL,
    to_period             DATE    NOT NULL,
    confidence            DOUBLE,

    old_name              VARCHAR,
    new_name              VARCHAR,

    holders_before        INTEGER,
    holders_after         INTEGER,
    switching_managers    INTEGER,
    coexisting_holders    INTEGER,
    straggler_holders     INTEGER,
    precursor_holders     INTEGER,
    overlap_old           DOUBLE,
    overlap_new           DOUBLE,
    share_ratio           DOUBLE,
    share_ratio_agreement DOUBLE,
    value_ratio           DOUBLE,
    price_ratio           DOUBLE,
    name_agreement        DOUBLE,
    name_similarity       DOUBLE,
    cins_prefix_changed   BOOLEAN,
    same_issuer_base      BOOLEAN,
    check_digits_ok       BOOLEAN,
    shares_one_for_one    BOOLEAN,
    conversion_factor     DOUBLE,
    conversion_agreement  DOUBLE,
    carryover_holders     INTEGER,
    carryover_ratio       DOUBLE,

    reasons               VARCHAR[],
    detected_at           TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (old_cusip, new_cusip, from_period)
);

-- No secondary index: this table holds tens of rows, so a scan beats a lookup.
"""


def create_succession_table(con: duckdb.DuckDBPyConnection) -> None:
    """Create `ref.cusip_succession` if it is not already there.

    Owned here rather than in the shared schema files because the table is
    meaningless without the detector that fills it, and because a rebuild of
    Layer 2 must be able to recreate it without a migration.
    """
    con.execute(_CREATE_SQL)
    # `CREATE TABLE IF NOT EXISTS` will not widen a table that already exists,
    # and this one is written by a scan that people re-run against long-lived
    # stores. Without this an older store loads with a positional mismatch --
    # every field after the new column shifted by one -- rather than an error.
    con.execute(f"ALTER TABLE {SUCCESSION_TABLE} ADD COLUMN IF NOT EXISTS same_issuer_base BOOLEAN")


def store_successions(
    con: duckdb.DuckDBPyConnection, successions: Iterable[CusipSuccession]
) -> int:
    """Replace the stored succession for each key. Idempotent by construction."""
    create_succession_table(con)
    rows = list(successions)
    for s in rows:
        e = s.evidence
        con.execute(
            f"DELETE FROM {SUCCESSION_TABLE} WHERE old_cusip = ? AND new_cusip = ? "
            "AND from_period = ?",
            [s.old_cusip, s.new_cusip, s.from_period],
        )
        con.execute(
            f"INSERT INTO {SUCCESSION_TABLE} ("
            "old_cusip, new_cusip, from_period, to_period, confidence, old_name, new_name, "
            "holders_before, holders_after, switching_managers, coexisting_holders, "
            "straggler_holders, precursor_holders, overlap_old, overlap_new, share_ratio, "
            "share_ratio_agreement, value_ratio, price_ratio, name_agreement, name_similarity, "
            "cins_prefix_changed, same_issuer_base, check_digits_ok, shares_one_for_one, "
            "conversion_factor, "
            "conversion_agreement, carryover_holders, carryover_ratio, reasons"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?)",
            [
                s.old_cusip,
                s.new_cusip,
                s.from_period,
                s.to_period,
                s.confidence,
                s.old_name,
                s.new_name,
                e.holders_before,
                e.holders_after,
                e.switching_managers,
                e.coexisting_holders,
                e.straggler_holders,
                e.precursor_holders,
                e.overlap_old,
                e.overlap_new,
                e.share_ratio,
                e.share_ratio_agreement,
                e.value_ratio,
                e.price_ratio,
                e.name_agreement,
                e.name_similarity,
                e.cins_prefix_changed,
                e.same_issuer_base,
                e.check_digits_ok,
                e.shares_one_for_one,
                e.conversion_factor,
                e.conversion_agreement,
                e.carryover_holders,
                e.carryover_ratio,
                list(s.reasons),
            ],
        )
    return len(rows)


def _succession_table_exists(con: duckdb.DuckDBPyConnection) -> bool:
    schema, _, name = SUCCESSION_TABLE.partition(".")
    return bool(
        con.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE schema_name = ? AND table_name = ?",
            [schema, name],
        ).fetchone()[0]
    )


def load_successions(con: duckdb.DuckDBPyConnection) -> tuple[CusipSuccession, ...]:
    """Read back everything stored, oldest boundary first.

    Creates nothing. `load_calendar` in `splits.py` already documents why -- the
    shared store is opened read-only by most consumers, and DDL fails there even
    for `IF NOT EXISTS` -- and this loader had the opposite behaviour, so a
    read-only caller got an InvalidInputException instead of an empty result.
    A store that was never scanned simply has no successions.
    """
    if not _succession_table_exists(con):
        return ()
    rows = con.execute(
        "SELECT old_cusip, new_cusip, from_period, to_period, confidence, old_name, new_name, "
        "holders_before, holders_after, switching_managers, coexisting_holders, "
        "straggler_holders, precursor_holders, overlap_old, overlap_new, share_ratio, "
        "share_ratio_agreement, value_ratio, price_ratio, name_agreement, name_similarity, "
        "cins_prefix_changed, same_issuer_base, check_digits_ok, shares_one_for_one, "
        "conversion_factor, conversion_agreement, carryover_holders, carryover_ratio, "
        "reasons "
        f"FROM {SUCCESSION_TABLE} ORDER BY from_period, old_cusip"
    ).fetchall()

    out: list[CusipSuccession] = []
    for r in rows:
        out.append(
            CusipSuccession(
                old_cusip=r[0],
                new_cusip=r[1],
                from_period=r[2],
                to_period=r[3],
                confidence=r[4],
                old_name=r[5],
                new_name=r[6],
                evidence=SuccessionEvidence(
                    holders_before=r[7],
                    holders_after=r[8],
                    switching_managers=r[9],
                    coexisting_holders=r[10],
                    straggler_holders=r[11],
                    precursor_holders=r[12],
                    overlap_old=r[13],
                    overlap_new=r[14],
                    share_ratio=r[15],
                    share_ratio_agreement=r[16],
                    value_ratio=r[17],
                    price_ratio=r[18],
                    name_agreement=r[19],
                    name_similarity=r[20],
                    cins_prefix_changed=r[21],
                    same_issuer_base=bool(r[22]),
                    check_digits_ok=r[23],
                    shares_one_for_one=r[24],
                    conversion_factor=r[25],
                    conversion_agreement=r[26],
                    carryover_holders=r[27],
                    carryover_ratio=r[28],
                ),
                reasons=tuple(r[29] or ()),
            )
        )
    return tuple(out)


def load_resolver(con: duckdb.DuckDBPyConnection) -> SuccessionResolver:
    """The resolver every consumer should use, built from the stored table."""
    return build_resolver(load_successions(con))


def read_positions(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    table: str = "norm.position",
    leg: str = "EQUITY",
) -> tuple[PeriodPosition, ...]:
    """Load one period of equity positions from a Layer 2 table.

    Option legs are excluded by default: their `value` is inconsistently premium
    or notional (§8.4), so an option row's implied price carries no information
    about whether a security was renamed.
    """
    # `table` is a caller-chosen identifier, not user input, so it is
    # interpolated; the period and leg are bound as parameters.
    rows = con.execute(
        f"SELECT cik, cusip, shares, value_usd, display_name FROM {table} "
        "WHERE period = ? AND leg = ?",
        [period, leg],
    ).fetchall()
    return tuple(
        PeriodPosition(
            period=period,
            cik=r[0],
            cusip=r[1],
            shares=int(r[2] or 0),
            value=int(r[3] or 0),
            issuer_name=r[4],
        )
        for r in rows
    )
