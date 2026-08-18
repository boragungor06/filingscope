"""§8.1 — recover the unit a filer actually used for `value`.

Pre-2023 filings report `value` in thousands; from early 2023 the SEC switched to
whole dollars. Filers botched the transition in both directions, and raw EDGAR
filings inconsistently mix the two conventions well after the changeover. A
filing read at the wrong scale is off by 1000x — the single most damaging silent
error available in this dataset, and the one that puts $0 portfolios and
1600%-return figures into shipped competitor products.

The convention is therefore treated as a *prior*, never as truth. The evidence is
the filing's own internal consistency: implied price = value / shares. A filing
reported in thousands yields implied prices around a thousandth of a real share
price, and that is visible without any external market data. Prices from a
provider refine this later; they are not required for it to work.

Deliberately excluded from the inference:
  * option rows (§8.4) — `value` there is inconsistently premium or notional, so
    their implied price is meaningless;
  * PRN rows — principal amounts, priced per unit of face value, not per share;
  * rows with non-positive shares or value — no information, and a division trap.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from filingscope.parse.models import Holding

DOLLARS = 1
THOUSANDS = 1000

# The SEC's whole-dollar requirement applies to filings made from 2023 onward.
# Keyed on filing date rather than period: the rule follows when the document was
# submitted, not which quarter it describes.
DOLLAR_ERA_BEGINS = date(2023, 1, 1)

# Any US-listed equity plausibly trades in this band. Outside it, something is
# wrong with the row.
PLAUSIBLE_MIN = 0.10
PLAUSIBLE_MAX = 10_000.0

# The great majority of 13(f)-eligible securities trade in this tighter band. Used
# only to break ties, never to reject a row: an $0.80 stock and a $3,000 stock are
# both real.
TYPICAL_MIN = 1.0
TYPICAL_MAX = 2_000.0

# How much better the winning scale must score before the evidence is treated as
# decisive rather than falling back to the filing-date convention.
DECISIVE_MARGIN = 0.20

# Below this many usable rows the empirical signal is too thin to trust.
MIN_ROWS_FOR_INFERENCE = 4


@dataclass(frozen=True, slots=True)
class UnitVerdict:
    """What scale converts this filing's `value` column into whole dollars."""

    scale: int
    method: str  # "empirical" | "convention" | "insufficient-data"
    confidence: float
    rows_considered: int
    plausible_share: float
    contradicts_convention: bool
    flags: tuple[str, ...] = ()

    @property
    def is_thousands(self) -> bool:
        return self.scale == THOUSANDS

    def to_dollars(self, value: int | float | None) -> float | None:
        if value is None:
            return None
        return float(value) * self.scale


def expected_scale_for(filed_at: date | None) -> int | None:
    """The convention a filing of this vintage is *supposed* to follow."""
    if filed_at is None:
        return None
    return DOLLARS if filed_at >= DOLLAR_ERA_BEGINS else THOUSANDS


def implied_price(value: int | float | None, shares: int | float | None) -> float | None:
    """`value / shares` — the filing's own statement of what it paid per share."""
    if value is None or shares is None:
        return None
    if shares <= 0 or value <= 0:
        return None
    return float(value) / float(shares)


def eligible_rows(holdings: Iterable[Holding]) -> list[Holding]:
    """Rows whose implied price carries information about the value scale."""
    return [
        h
        for h in holdings
        if not h.is_option
        and (h.ssh_prnamt_type or "SH").upper() == "SH"
        and h.ssh_prnamt is not None
        and h.ssh_prnamt > 0
        and h.value_raw is not None
        and h.value_raw > 0
    ]


def _share_within(prices: Sequence[float], scale: int, low: float, high: float) -> float:
    if not prices:
        return 0.0
    hits = sum(1 for p in prices if low <= p * scale <= high)
    return hits / len(prices)


def detect_scale(
    holdings: Iterable[Holding],
    *,
    filed_at: date | None = None,
    plausible_min: float = PLAUSIBLE_MIN,
    plausible_max: float = PLAUSIBLE_MAX,
) -> UnitVerdict:
    """Infer the multiplier that turns this filing's `value` into whole dollars.

    Returns DOLLARS (1) or THOUSANDS (1000). The filing-date convention is used
    only when the rows themselves cannot decide.
    """
    convention = expected_scale_for(filed_at)
    rows = eligible_rows(holdings)
    prices = [p for p in (implied_price(h.value_raw, h.ssh_prnamt) for h in rows) if p is not None]

    if len(prices) < MIN_ROWS_FOR_INFERENCE:
        scale = convention if convention is not None else DOLLARS
        flags = ["insufficient_rows_for_unit_inference"]
        if convention is None:
            flags.append("no_filing_date_assumed_dollars")
        return UnitVerdict(
            scale=scale,
            method="insufficient-data",
            confidence=0.0,
            rows_considered=len(prices),
            plausible_share=_share_within(prices, scale, plausible_min, plausible_max),
            contradicts_convention=False,
            flags=tuple(flags),
        )

    scores = {
        scale: _share_within(prices, scale, plausible_min, plausible_max)
        for scale in (DOLLARS, THOUSANDS)
    }
    best, runner_up = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    flags: list[str] = []
    margin = best[1] - runner_up[1]

    if margin >= DECISIVE_MARGIN:
        scale, method, confidence = best[0], "empirical", best[1]
    else:
        # Both scales land inside the plausible band — a portfolio of $1–$10 stocks
        # reads as $1,000–$10,000 stocks when multiplied. Break the tie on the
        # tighter typical band, which those two cases do separate.
        typical = {
            s: _share_within(prices, s, TYPICAL_MIN, TYPICAL_MAX) for s in (DOLLARS, THOUSANDS)
        }
        t_best, t_runner = sorted(typical.items(), key=lambda kv: kv[1], reverse=True)
        if t_best[1] - t_runner[1] >= DECISIVE_MARGIN:
            scale, method, confidence = t_best[0], "empirical", t_best[1]
            flags.append("unit_scale_resolved_on_typical_price_band")
        elif convention is not None:
            scale, method, confidence = convention, "convention", scores[convention]
            flags.append("unit_scale_ambiguous_used_filing_date_convention")
        else:
            scale, method, confidence = best[0], "empirical", best[1]
            flags.append("unit_scale_ambiguous_no_filing_date")

    contradicts = convention is not None and scale != convention
    if contradicts:
        # Worth surfacing: the filer ignored the convention for their vintage. The
        # evidence still wins, but a human should be able to find these.
        inferred_name = "thousands" if scale == THOUSANDS else "dollars"
        expected_name = "dollars" if convention == DOLLARS else "thousands"
        flags.append(
            f"unit_scale_contradicts_convention: inferred {inferred_name}, "
            f"but a filing dated {filed_at} should report {expected_name}"
        )

    median_price = statistics.median(p * scale for p in prices)
    if not (plausible_min <= median_price <= plausible_max):
        flags.append(f"median_implied_price_implausible: {median_price:,.2f}")

    return UnitVerdict(
        scale=scale,
        method=method,
        confidence=confidence,
        rows_considered=len(prices),
        plausible_share=scores[scale],
        contradicts_convention=contradicts,
        flags=tuple(flags),
    )


@dataclass(frozen=True, slots=True)
class RowPrice:
    """Per-row price check, applied after the filing-level scale is settled."""

    row_num: int
    implied_price: float | None
    plausible: bool
    reason: str | None = None


def check_rows(
    holdings: Iterable[Holding],
    verdict: UnitVerdict,
    *,
    plausible_min: float = PLAUSIBLE_MIN,
    plausible_max: float = PLAUSIBLE_MAX,
) -> list[RowPrice]:
    """Flag individual rows that stay implausible after scale correction.

    A filing-level scale fixes the common case. Individual botched rows survive
    it, and they are exactly what inflates a single position by 1000x on an
    otherwise clean fund page.
    """
    out: list[RowPrice] = []
    for h in holdings:
        if h.is_option:
            out.append(RowPrice(h.row_num, None, True, "option_row_excluded_from_price_check"))
            continue
        if (h.ssh_prnamt_type or "SH").upper() == "PRN":
            out.append(RowPrice(h.row_num, None, True, "principal_amount_not_share_priced"))
            continue

        price = implied_price(h.value_raw, h.ssh_prnamt)
        if price is None:
            reason = "non_positive_or_missing_quantity_or_value"
            out.append(RowPrice(h.row_num, None, False, reason))
            continue

        corrected = price * verdict.scale
        ok = plausible_min <= corrected <= plausible_max
        out.append(
            RowPrice(
                row_num=h.row_num,
                implied_price=corrected,
                plausible=ok,
                reason=None if ok else f"implied_price_out_of_range: {corrected:,.2f}",
            )
        )
    return out
