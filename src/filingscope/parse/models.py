"""Layer 1 record shapes — as-filed, uncorrected.

Nothing here interprets the data. `value_raw` keeps whatever unit the filer used,
option rows sit alongside share rows, and duplicate CUSIPs across sub-advisers
stay as separate rows. Every correction happens in Layer 2, where it can be
re-derived from the archive after a parser fix.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

PARSE_VERSION = 1
"""Bump to force a reparse of every staged filing from the Layer 0 archive."""

# Cover-page reportType values that carry holdings. A 13F-NT reports that an
# affiliate filed on this manager's behalf and contains no positions at all;
# leaving those in corrupts coverage and "manager went to cash" statistics.
HOLDINGS_SUBMISSION_TYPES = frozenset({"13F-HR", "13F-HR/A"})
NOTICE_SUBMISSION_TYPES = frozenset({"13F-NT", "13F-NT/A"})

RESTATEMENT = "RESTATEMENT"
NEW_HOLDINGS = "NEW HOLDINGS"


@dataclass(frozen=True, slots=True)
class OtherManager:
    """An affiliated manager named on the cover page or summary page.

    `sequence_number` is what infotable rows reference in their `otherManager`
    column, and it is scoped to the summary-page list. Cover-page entries
    (present when provideInfoForInstruction5 is Y) are a different list with
    their own numbering, so the origin is recorded.
    """

    sequence_number: int | None
    name: str | None
    form_13f_file_number: str | None = None
    cik: str | None = None
    origin: str = "summary"  # "summary" | "cover"


@dataclass(frozen=True, slots=True)
class Filing:
    """A parsed 13F cover page + summary page."""

    accession: str
    cik: str
    submission_type: str | None
    report_type: str | None
    period_of_report: date | None
    filing_manager_name: str | None

    # Amendment semantics — see §8.2. These two fields decide whether a later
    # filing replaces or appends to an earlier one.
    is_amendment: bool | None = None
    amendment_no: int | None = None
    amendment_type: str | None = None

    form_13f_file_number: str | None = None
    crd_number: str | None = None
    sec_file_number: str | None = None
    provide_info_for_instruction5: bool | None = None

    street1: str | None = None
    street2: str | None = None
    city: str | None = None
    state_or_country: str | None = None
    zip_code: str | None = None

    signature_name: str | None = None
    signature_title: str | None = None
    signature_phone: str | None = None
    signature_city: str | None = None
    signature_state: str | None = None
    signature_date: date | None = None

    other_included_managers_count: int | None = None
    table_entry_total: int | None = None
    table_value_total: int | None = None
    is_confidential_omitted: bool | None = None

    other_managers: tuple[OtherManager, ...] = ()

    @property
    def has_holdings(self) -> bool:
        return (self.submission_type or "").upper() in HOLDINGS_SUBMISSION_TYPES

    @property
    def is_notice(self) -> bool:
        return (self.submission_type or "").upper() in NOTICE_SUBMISSION_TYPES


@dataclass(frozen=True, slots=True)
class Holding:
    """One infotable line, verbatim.

    `row_num` exists because `(accession, cusip)` is not unique: a manager
    filing on behalf of several sub-advisers reports the same security once per
    discretion/other-manager combination. Berkshire's Q2 2026 filing has four
    separate ALLY FINL rows.
    """

    row_num: int
    name_of_issuer: str | None
    title_of_class: str | None
    cusip: str | None
    value_raw: int | None
    ssh_prnamt: int | None
    ssh_prnamt_type: str | None
    figi: str | None = None
    put_call: str | None = None
    investment_discretion: str | None = None
    other_manager: str | None = None  # raw, e.g. "2,4,11"
    voting_sole: int | None = None
    voting_shared: int | None = None
    voting_none: int | None = None

    @property
    def is_option(self) -> bool:
        """§8.4 — option rows must never be blended into share deltas or weights."""
        return bool(self.put_call)

    @property
    def other_manager_sequences(self) -> tuple[int, ...]:
        """Parse `otherManager` into the sequence numbers it references."""
        if not self.other_manager:
            return ()
        out: list[int] = []
        for part in self.other_manager.replace(" ", ",").split(","):
            part = part.strip()
            if part.isdigit():
                out.append(int(part))
        return tuple(out)


@dataclass(frozen=True, slots=True)
class ParsedFiling:
    """A filing and its holdings, as staged together."""

    filing: Filing
    holdings: tuple[Holding, ...] = ()
    warnings: tuple[str, ...] = field(default=())
