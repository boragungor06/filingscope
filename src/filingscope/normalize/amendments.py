"""§8.2 — resolve a manager-quarter by replaying its amendments in filing order.

A 13F-HR/A is two different operations wearing one form type:

    RESTATEMENT   replaces the original filing entirely
    NEW HOLDINGS  appends to the original filing

Treating them identically breaks in both directions. Applying the common
"keep the most recent filing per manager-quarter" shortcut to a NEW HOLDINGS
amendment silently deletes the original book — a manager with 200 positions
becomes a manager with 3. Applying "union everything" to a RESTATEMENT
double-counts the entire portfolio.

The resolution is therefore a replay: order the filings, then apply each one
according to its own declared type. The replay is deterministic and idempotent,
which is what lets ingest re-run safely as amendments trickle in for roughly six
months after a quarter closes.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from filingscope.parse.models import (
    NEW_HOLDINGS,
    RESTATEMENT,
    Filing,
    Holding,
    ParsedFiling,
)

# When an amendment declares no type, decide from its size relative to the book
# it is amending. An amendment carrying at least this share of the accumulated
# position count or value is treated as a restatement of the whole book; a small
# one is treated as an increment.
RESTATEMENT_SIZE_THRESHOLD = 0.5


@dataclass(frozen=True, slots=True)
class ResolvedHolding:
    """A holding plus the accession it came from.

    Provenance is mandatory here: `row_num` is only unique within one filing, so
    after a NEW HOLDINGS append the pair (accession, row_num) is the only stable
    identity a row has.
    """

    accession: str
    row_num: int
    holding: Holding


@dataclass(frozen=True, slots=True)
class ReplayStep:
    """One filing's contribution, kept so the outcome can be explained."""

    accession: str
    submission_type: str | None
    action: str  # "base" | "replace" | "append" | "skip"
    reason: str
    rows_in: int
    rows_before: int
    rows_after: int


@dataclass(frozen=True, slots=True)
class ResolvedPeriod:
    cik: str
    period: date | None
    holdings: tuple[ResolvedHolding, ...]
    steps: tuple[ReplayStep, ...]
    flags: tuple[str, ...]

    @property
    def source_accessions(self) -> tuple[str, ...]:
        return tuple(s.accession for s in self.steps if s.action != "skip")

    @property
    def effective_accession(self) -> str | None:
        """The last filing that replaced the book — what a naive pipeline would
        have used as 'the' filing for this quarter."""
        replacing = [s.accession for s in self.steps if s.action in {"base", "replace"}]
        return replacing[-1] if replacing else None


def sort_key(filing: Filing, filed_at: date | None) -> tuple:
    """Filing order: when it was filed, then its amendment number, then accession.

    Amendment number breaks same-day ties, which are common when a filer submits
    a correction hours after the original. Accession is the final tiebreaker so
    the ordering is total and the replay is reproducible.
    """
    return (
        filed_at or date.min,
        filing.amendment_no or 0,
        filing.accession,
    )


def _declared_type(filing: Filing) -> str | None:
    raw = (filing.amendment_type or "").upper().strip()
    if raw in {RESTATEMENT, NEW_HOLDINGS}:
        return raw
    return None


def _infer_type(
    filing: Filing, holdings: Sequence[Holding], accumulated: Sequence[ResolvedHolding]
) -> tuple[str, str]:
    """Guess the operation for an amendment that failed to declare one.

    Neither default is safe in general, so the size of the amendment relative to
    the book it amends is used as evidence: a filer restating a portfolio
    re-sends the portfolio, while a filer adding a withheld position sends a
    handful of rows.
    """
    if not accumulated:
        return RESTATEMENT, "no prior filing to append to"

    row_ratio = len(holdings) / len(accumulated)
    if row_ratio >= RESTATEMENT_SIZE_THRESHOLD:
        return (
            RESTATEMENT,
            f"undeclared type; {len(holdings)} rows vs {len(accumulated)} accumulated "
            f"({row_ratio:.0%}) reads as a full restatement",
        )
    return (
        NEW_HOLDINGS,
        f"undeclared type; {len(holdings)} rows vs {len(accumulated)} accumulated "
        f"({row_ratio:.0%}) reads as an increment",
    )


def replay(
    filings: Iterable[tuple[ParsedFiling, date | None]],
    *,
    cik: str | None = None,
    period: date | None = None,
) -> ResolvedPeriod:
    """Resolve one manager-quarter from all of its filings.

    Each element is (parsed filing, filing date). The filing date comes from the
    EDGAR index rather than the document, because the signature date inside a
    filing is what the signatory typed and is not always the submission date.
    """
    items = list(filings)
    items.sort(key=lambda pair: sort_key(pair[0].filing, pair[1]))

    accumulated: list[ResolvedHolding] = []
    steps: list[ReplayStep] = []
    flags: list[str] = []

    resolved_cik = cik or (items[0][0].filing.cik if items else "")
    resolved_period = period or (items[0][0].filing.period_of_report if items else None)

    for parsed, _filed_at in items:
        filing = parsed.filing
        rows = parsed.holdings
        before = len(accumulated)

        if filing.is_notice:
            steps.append(
                ReplayStep(
                    filing.accession,
                    filing.submission_type,
                    "skip",
                    "13F-NT: holdings are reported by an affiliate, not here",
                    0,
                    before,
                    before,
                )
            )
            flags.append(f"notice_filing_present: {filing.accession}")
            continue

        is_amendment = bool(filing.is_amendment) or (filing.submission_type or "").endswith("/A")

        if not is_amendment:
            if accumulated:
                # Two originals for one manager-quarter. Rare and always worth a
                # human look; the later one wins so the result stays deterministic.
                flags.append(
                    f"multiple_original_filings: {filing.accession} follows an earlier original"
                )
            accumulated = [ResolvedHolding(filing.accession, h.row_num, h) for h in rows]
            steps.append(
                ReplayStep(
                    filing.accession,
                    filing.submission_type,
                    "base",
                    "original holdings report",
                    len(rows),
                    before,
                    len(accumulated),
                )
            )
            continue

        declared = _declared_type(filing)
        if declared is None:
            action_type, reason = _infer_type(filing, rows, accumulated)
            flags.append(
                f"amendment_type_inferred: {filing.accession} treated as {action_type} ({reason})"
            )
        else:
            action_type, reason = declared, f"declared {declared}"

        if action_type == RESTATEMENT:
            accumulated = [ResolvedHolding(filing.accession, h.row_num, h) for h in rows]
            steps.append(
                ReplayStep(
                    filing.accession,
                    filing.submission_type,
                    "replace",
                    reason,
                    len(rows),
                    before,
                    len(accumulated),
                )
            )
        else:
            accumulated = accumulated + [
                ResolvedHolding(filing.accession, h.row_num, h) for h in rows
            ]
            steps.append(
                ReplayStep(
                    filing.accession,
                    filing.submission_type,
                    "append",
                    reason,
                    len(rows),
                    before,
                    len(accumulated),
                )
            )

    if items and not steps:
        flags.append("no_filings_contributed_holdings")

    return ResolvedPeriod(
        cik=resolved_cik,
        period=resolved_period,
        holdings=tuple(accumulated),
        steps=tuple(steps),
        flags=tuple(flags),
    )


def naive_latest_only(
    filings: Iterable[tuple[ParsedFiling, date | None]],
) -> tuple[ResolvedHolding, ...]:
    """The shortcut this module exists to replace: keep only the latest filing.

    Retained so tests can demonstrate the divergence on a NEW HOLDINGS
    amendment. Never use it in the pipeline.
    """
    items = sorted(filings, key=lambda pair: sort_key(pair[0].filing, pair[1]))
    for parsed, _ in reversed(items):
        if not parsed.filing.is_notice:
            return tuple(
                ResolvedHolding(parsed.filing.accession, h.row_num, h) for h in parsed.holdings
            )
    return ()
