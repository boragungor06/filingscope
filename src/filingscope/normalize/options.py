"""§8.4 — segregate option rows and work out what their `value` actually means.

When `putCall` is populated, two things stop being true:

* `sshPrnamt` is the **underlying share count**, not a contract count.
* `value` is inconsistently either the option's **market value** (premium) or the
  **notional value of the underlying**. The form does not say which, and filers
  are not consistent.

Blending those rows into share-count deltas or portfolio weights can inflate a
manager's apparent position in a name by an order of magnitude. So option rows
live in their own table and never enter a weight or a delta without the caller
explicitly asking for them.

The value basis can often be recovered without any market data, because a filing
that holds both the common stock and options on it states the share price itself:
compare the option row's implied price against the equity row's for the same
CUSIP. A notional-basis row implies roughly the share price; a premium-basis row
implies a small fraction of it.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from filingscope.normalize.units import implied_price
from filingscope.parse.models import Holding

NOTIONAL = "notional"
PREMIUM = "premium"
CONTRACTS_SUSPECTED = "contracts-suspected"
UNKNOWN = "unknown"

# An option row whose implied price is at least this share of the underlying's
# price is reporting notional value, not premium.
NOTIONAL_FLOOR = 0.55
# Below this share it is premium. Between the two the evidence is not decisive:
# a deep in-the-money option's premium genuinely approaches the share price.
PREMIUM_CEILING = 0.30
# A standard equity option contract covers 100 shares. An implied price near 100x
# the share price means the filer reported contracts where the form asks for
# underlying shares.
CONTRACT_MULTIPLIER = 100
CONTRACT_TOLERANCE = 0.35

# Option exposure above this share of reported value makes portfolio weights
# computed on the raw table materially misleading.
MATERIAL_OPTION_SHARE = 0.10


@dataclass(frozen=True, slots=True)
class OptionRow:
    holding: Holding
    value_basis: str
    reference_share_price: float | None
    implied_price: float | None
    reason: str

    @property
    def ratio(self) -> float | None:
        if self.implied_price is None or not self.reference_share_price:
            return None
        return self.implied_price / self.reference_share_price


@dataclass(frozen=True, slots=True)
class OptionSummary:
    """Filing-level option exposure, for the coverage and conviction scores."""

    option_row_count: int
    equity_row_count: int
    option_value: int
    total_value: int
    put_rows: int
    call_rows: int
    basis_counts: dict[str, int]
    flags: tuple[str, ...]

    @property
    def option_value_share(self) -> float:
        return self.option_value / self.total_value if self.total_value else 0.0

    @property
    def is_material(self) -> bool:
        return self.option_value_share >= MATERIAL_OPTION_SHARE

    @property
    def uses_options(self) -> bool:
        """A Tier A risk-taker signal (§13.2): index funds and nearly all wealth
        managers never hold puts."""
        return self.option_row_count > 0


def partition(holdings: Iterable[Holding]) -> tuple[tuple[Holding, ...], tuple[Holding, ...]]:
    """Split into (equity rows, option rows). The default view is equity only."""
    equity: list[Holding] = []
    options: list[Holding] = []
    for h in holdings:
        (options if h.is_option else equity).append(h)
    return tuple(equity), tuple(options)


def equity_price_index(holdings: Iterable[Holding]) -> dict[str, float]:
    """Share price per CUSIP, taken from the filing's own non-option rows.

    The median is used rather than the mean because a manager filing for several
    sub-advisers reports the same security several times, and one botched row
    among them should not move the reference.
    """
    by_cusip: dict[str, list[float]] = {}
    for h in holdings:
        if h.is_option or not h.cusip:
            continue
        if (h.ssh_prnamt_type or "SH").upper() != "SH":
            continue
        price = implied_price(h.value_raw, h.ssh_prnamt)
        if price is not None:
            by_cusip.setdefault(h.cusip, []).append(price)
    return {cusip: statistics.median(prices) for cusip, prices in by_cusip.items()}


def classify_option_row(
    holding: Holding,
    reference_price: float | None,
) -> OptionRow:
    """Decide whether an option row's `value` is notional or premium."""
    implied = implied_price(holding.value_raw, holding.ssh_prnamt)

    if implied is None:
        return OptionRow(holding, UNKNOWN, reference_price, None, "no usable value or quantity")
    if not reference_price:
        return OptionRow(
            holding,
            UNKNOWN,
            None,
            implied,
            "no equity row for this CUSIP in the same filing to compare against",
        )

    ratio = implied / reference_price

    if abs(ratio - CONTRACT_MULTIPLIER) / CONTRACT_MULTIPLIER <= CONTRACT_TOLERANCE:
        return OptionRow(
            holding,
            CONTRACTS_SUSPECTED,
            reference_price,
            implied,
            f"implied price is {ratio:.0f}x the share price; quantity looks like "
            "contracts rather than the underlying shares the form asks for",
        )
    if ratio >= NOTIONAL_FLOOR:
        return OptionRow(
            holding,
            NOTIONAL,
            reference_price,
            implied,
            f"implied price is {ratio:.2f}x the share price; value is the notional "
            "of the underlying, not the option premium",
        )
    if ratio <= PREMIUM_CEILING:
        return OptionRow(
            holding,
            PREMIUM,
            reference_price,
            implied,
            f"implied price is {ratio:.2f}x the share price; value is option premium",
        )
    return OptionRow(
        holding,
        UNKNOWN,
        reference_price,
        implied,
        f"implied price is {ratio:.2f}x the share price — between the premium and "
        "notional bands; a deep in-the-money option is genuinely ambiguous here",
    )


def classify_options(holdings: Sequence[Holding]) -> tuple[OptionRow, ...]:
    prices = equity_price_index(holdings)
    _, options = partition(holdings)
    return tuple(classify_option_row(h, prices.get(h.cusip or "")) for h in options)


def summarize(holdings: Sequence[Holding]) -> OptionSummary:
    equity, options = partition(holdings)
    classified = classify_options(holdings)

    basis_counts: dict[str, int] = {}
    for row in classified:
        basis_counts[row.value_basis] = basis_counts.get(row.value_basis, 0) + 1

    option_value = sum(h.value_raw or 0 for h in options)
    total_value = sum(h.value_raw or 0 for h in holdings)

    flags: list[str] = []
    summary = OptionSummary(
        option_row_count=len(options),
        equity_row_count=len(equity),
        option_value=option_value,
        total_value=total_value,
        put_rows=sum(1 for h in options if h.put_call == "Put"),
        call_rows=sum(1 for h in options if h.put_call == "Call"),
        basis_counts=basis_counts,
        flags=(),
    )

    if summary.is_material:
        flags.append(
            f"material_option_exposure: option rows are {summary.option_value_share:.1%} "
            "of reported value; portfolio weights computed on the raw table are misleading"
        )
    if basis_counts.get(NOTIONAL):
        flags.append(
            f"notional_valued_options: {basis_counts[NOTIONAL]} row(s) report the "
            "notional of the underlying rather than option premium"
        )
    if basis_counts.get(CONTRACTS_SUSPECTED):
        flags.append(
            f"contract_quantities_suspected: {basis_counts[CONTRACTS_SUSPECTED]} row(s) "
            "appear to report contracts rather than underlying shares"
        )
    if basis_counts.get(UNKNOWN) and summary.option_row_count:
        flags.append(
            f"option_basis_undetermined: {basis_counts[UNKNOWN]} of "
            f"{summary.option_row_count} option row(s) could not be classified"
        )

    return OptionSummary(
        option_row_count=summary.option_row_count,
        equity_row_count=summary.equity_row_count,
        option_value=summary.option_value,
        total_value=summary.total_value,
        put_rows=summary.put_rows,
        call_rows=summary.call_rows,
        basis_counts=basis_counts,
        flags=tuple(flags),
    )


def portfolio_value(holdings: Iterable[Holding], *, include_options: bool = False) -> int:
    """Total reported value, excluding option rows unless explicitly asked.

    The default is the honest one. `tableValueTotal` includes options, so a fund
    page that quotes it while showing an options-excluded holdings list is
    quietly inconsistent — a real and common defect.
    """
    return sum(h.value_raw or 0 for h in holdings if include_options or not h.is_option)


def weights(
    holdings: Sequence[Holding], *, include_options: bool = False
) -> dict[tuple[str, int], float]:
    """Portfolio weight per (cusip, row_num), on the equity book by default."""
    rows = [h for h in holdings if include_options or not h.is_option]
    total = sum(h.value_raw or 0 for h in rows)
    if total <= 0:
        return {}
    return {(h.cusip or "", h.row_num): (h.value_raw or 0) / total for h in rows}
