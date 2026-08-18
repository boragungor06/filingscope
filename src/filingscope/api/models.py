"""Response shapes.

These are declared rather than inferred so the OpenAPI schema is stable enough
to generate a typed client from. A consumer runs `openapi-typescript` against
`/openapi.json` and gets types that break loudly when this changes, instead of
`any` that quietly reads a renamed field as undefined.
"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, Field, field_validator


class _Base(BaseModel):
    """Shared coercion.

    A list-valued column is NULL when a row has no entries, and a consumer
    should never have to distinguish "no quality flags" from "the field was
    absent". Every list field is normalised to an empty list here rather than at
    each call site.
    """

    @field_validator("*", mode="before")
    @classmethod
    def _none_lists_become_empty(cls, value, info):
        if value is None and info.field_name and info.field_name.endswith("_flags"):
            return []
        return value


class Disclosure(BaseModel):
    """Carried on every response that returns numbers.

    Duplicated deliberately: a consumer holding one response must not have to
    know to fetch something else for the caveats that make it honest.
    """

    covers: str
    timing: str
    change: str
    options: str
    advice: str


class Manager(_Base):
    cik: str
    name: str | None = None
    period: date
    filed_at: date | None = None
    equity_value_usd: int | None = None
    option_value_usd: int | None = None
    equity_position_count: int | None = None
    option_position_count: int | None = None

    value_scale: int | None = Field(
        default=None,
        description="1 for whole dollars, 1000 when the filer reported thousands and the "
        "values here have been multiplied up.",
    )
    is_covered_by_affiliate: bool | None = Field(
        default=None,
        description="True when another filer's report already includes these holdings. "
        "Such a manager is valid on its own page but must be excluded from any "
        "cross-manager aggregate, or the same shares are counted twice.",
    )
    is_confidential_omitted: bool | None = Field(
        default=None,
        description="True when the filer petitioned to withhold positions. The portfolio "
        "is incomplete and must never be presented as whole.",
    )
    is_notice_only: bool | None = None
    staleness_days_min: int | None = Field(
        default=None, description="Days between the quarter end and the filing."
    )
    staleness_days_max: int | None = Field(
        default=None,
        description="Days between the earliest day a position could have existed and the "
        "filing. Typically 134 — the honest upper bound on how old this is.",
    )
    quality_flags: list[str] = Field(default_factory=list)


class Position(_Base):
    cusip: str
    ticker: str | None = None
    leg: str = Field(description="EQUITY, PUT or CALL. Option legs never enter a weight.")
    issuer_cusip6: str | None = None
    display_name: str | None = None
    title_of_class: str | None = None
    shares: int | None = None
    value_usd: int | None = None
    weight: float | None = Field(
        default=None,
        description="Share of the equity book. Null for an option leg, whose reported "
        "value is inconsistently premium or notional and so is not comparable.",
    )
    implied_price: float | None = None
    option_value_basis: str | None = Field(
        default=None,
        description="notional | premium | contracts-suspected | unknown.",
    )
    row_count: int | None = Field(
        default=None, description="Sub-adviser lots summed into this position."
    )
    quality_flags: list[str] = Field(default_factory=list)


class PositionChange(_Base):
    cusip: str
    ticker: str | None = None
    leg: str
    display_name: str | None = None
    classification: str = Field(description="NEW | ADDED | HELD | TRIMMED | EXITED")
    raw_classification: str | None = Field(
        default=None,
        description="What reading the filed share counts alone would have concluded.",
    )
    shares: int | None = None
    prev_shares_raw: int | None = None
    prev_shares_adjusted: int | None = Field(
        default=None, description="The earlier share count restated into this boundary's basis."
    )
    share_delta: int | None = None
    share_delta_pct: float | None = None
    value_usd: int | None = None
    prev_value_usd: int | None = None
    value_delta_usd: int | None = None
    position_change_usd: float | None = Field(
        default=None,
        description="The share-count change valued at the later price: how the reported "
        "book differs. Rank on this, not on the value change, which price dominates.",
    )
    price_change_usd: float | None = Field(
        default=None,
        description="The shares already reported, re-marked to the later price: what the "
        "market did. Sums with position_change_usd to the reported value change.",
    )
    weight_delta: float | None = None
    is_split_corrupted: bool = False
    is_identity_change: bool = False
    prev_cusip: str | None = None
    split_factor: float | None = None
    quality_flags: list[str] = Field(default_factory=list)


class Crowding(_Base):
    cusip: str
    display_name: str | None = None
    holder_count: int
    prev_holder_count: int
    holder_delta: int
    buyers: int
    sellers: int
    value_usd: int | None = None
    value_delta_usd: int | None = None
    corporate_action_suspected: bool | None = Field(
        default=None,
        description="True when the move looks like a rename, acquisition or delisting "
        "rather than a change of view. Excluded from screens by default.",
    )
    corporate_action_reason: str | None = None
    excluded_holder_count: int | None = Field(
        default=None, description="Holders removed as affiliate-covered."
    )


class ManagerDetail(BaseModel):
    manager: Manager
    positions: list[Position]
    total_positions: int
    disclosure: Disclosure


class ManagerChanges(BaseModel):
    cik: str
    period: date
    prev_period: date | None = None
    changes: list[PositionChange]
    total_changes: int
    disclosure: Disclosure


class Holder(BaseModel):
    cik: str
    name: str | None = None
    shares: int | None = None
    value_usd: int | None = None
    weight: float | None = None
    is_covered_by_affiliate: bool | None = None


class SecurityHolders(BaseModel):
    cusip: str
    display_name: str | None = None
    period: date
    holders: list[Holder]
    total_holders: int
    disclosure: Disclosure


class Coverage(BaseModel):
    """What this dataset is, in a form a consumer can render verbatim."""

    periods: list[date]
    delta_boundaries: list[dict[str, date]]
    managers: int
    positions: int
    securities: int
    notice_only_managers: int
    affiliate_covered_managers: int
    unit_corrected_managers: int
    disclosure: Disclosure
