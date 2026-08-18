"""§8.3 — affiliated filers, and the two different things "duplicate" means.

There are two distinct problems, and conflating them produces opposite errors.

**Within one filing**, the same CUSIP legitimately appears on several rows: a
manager filing for multiple sub-advisers reports each entity's lot separately.
Berkshire's Q2 2026 filing has 89 rows covering 29 securities. Those rows are
*not* duplicates — they must be summed to get the manager's real position, and
deduplicating them would understate the book.

**Across filings**, a parent and its sub-adviser may both report the same shares:
the parent files a combined report naming the sub-adviser, and the sub-adviser
files its own report as well. Summing both into "total institutional ownership of
AAPL" counts those shares twice, sometimes badly.

The cover page carries enough information to tell them apart:
`provideInfoForInstruction5`, `otherIncludedManagersCount`, and the other-manager
lists with their Form 13F file numbers.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date

from filingscope.parse.models import Filing, Holding

_FILE_NUMBER_RE = re.compile(r"^\s*0*(\d+)\s*-\s*0*(\d+)\s*$")


def normalize_file_number(value: str | None) -> str | None:
    """Canonicalise a Form 13F file number for matching.

    The same entity is written `028-04545` on its own cover page and `28-4545`
    when another manager names it, so zero-padding must be stripped from both
    halves before comparison. Getting this wrong makes every affiliate lookup
    miss, and the dedup silently does nothing.
    """
    if not value:
        return None
    match = _FILE_NUMBER_RE.match(value)
    if not match:
        cleaned = " ".join(value.split()).upper()
        return cleaned or None
    return f"{int(match.group(1))}-{int(match.group(2))}"


@dataclass(frozen=True, slots=True)
class FilerIdentity:
    """What one filing says about itself and whose holdings it includes."""

    accession: str
    cik: str
    manager_name: str | None
    file_number: str | None
    period: date | None
    other_file_numbers: frozenset[str] = frozenset()
    other_ciks: frozenset[str] = frozenset()
    provide_info_for_instruction5: bool | None = None
    other_included_managers_count: int | None = None
    reported_value: int = 0
    row_count: int = 0
    # Whether this filing is a holdings report at all. Taken from the submission
    # type, not from how many rows the caller happened to pass in: a 13F-NT has
    # no information table by definition, and the distinction decides which way
    # an affiliate relationship points.
    reports_holdings: bool = True


def identity_of(
    filing: Filing, holdings: Sequence[Holding] = (), *, reported_value: int | None = None
) -> FilerIdentity:
    others = filing.other_managers
    return FilerIdentity(
        accession=filing.accession,
        cik=filing.cik,
        manager_name=filing.filing_manager_name,
        file_number=normalize_file_number(filing.form_13f_file_number),
        period=filing.period_of_report,
        other_file_numbers=frozenset(
            fn for fn in (normalize_file_number(o.form_13f_file_number) for o in others) if fn
        ),
        other_ciks=frozenset(o.cik for o in others if o.cik),
        provide_info_for_instruction5=filing.provide_info_for_instruction5,
        other_included_managers_count=filing.other_included_managers_count,
        reported_value=(
            reported_value
            if reported_value is not None
            else (filing.table_value_total or sum(h.value_raw or 0 for h in holdings))
        ),
        row_count=len(holdings),
        reports_holdings=filing.has_holdings,
    )


@dataclass(frozen=True, slots=True)
class AffiliateGraph:
    """Who includes whose holdings, for one period."""

    period: date | None
    covered_by: dict[str, frozenset[str]] = field(default_factory=dict)
    primary_accessions: frozenset[str] = frozenset()
    covered_accessions: frozenset[str] = frozenset()
    flags: tuple[str, ...] = ()

    def is_covered(self, accession: str) -> bool:
        return accession in self.covered_accessions


def build_affiliate_graph(identities: Iterable[FilerIdentity]) -> AffiliateGraph:
    """Work out which filings are already included inside another filing.

    A filing is "covered" when some other filing for the same period names it —
    by Form 13F file number or by CIK — in its other-manager list. Covered
    filings must be excluded from cross-manager aggregates, though they remain
    perfectly valid on their own manager's page.
    """
    items = list(identities)
    period = next((i.period for i in items if i.period is not None), None)

    by_file_number: dict[str, list[FilerIdentity]] = {}
    by_cik: dict[str, list[FilerIdentity]] = {}
    for item in items:
        if item.file_number:
            by_file_number.setdefault(item.file_number, []).append(item)
        if item.cik:
            by_cik.setdefault(item.cik, []).append(item)

    covered_by: dict[str, set[str]] = {}
    flags: list[str] = []

    for item in items:
        targets: list[FilerIdentity] = []
        for fn in item.other_file_numbers:
            targets.extend(by_file_number.get(fn, []))
        for cik in item.other_ciks:
            targets.extend(by_cik.get(cik, []))
        targets = [t for t in targets if t.accession != item.accession]

        if not item.reports_holdings:
            # A 13F-NT has no information table, so it cannot contain anybody
            # else's holdings — the arrow points the other way. It names the
            # manager who reports ON ITS BEHALF, which makes the notice the
            # covered party, not the coverer.
            #
            # Getting this backwards is costly: in 2026Q1 eleven Fidelity
            # sub-advisers file notices naming FMR LLC, so reading them as
            # coverage would mark a $1.9tn filer — the largest in the dataset —
            # as a duplicate and drop it from every cross-manager aggregate.
            for target in targets:
                covered_by.setdefault(item.accession, set()).add(target.accession)
            continue

        for target in targets:
            covered_by.setdefault(target.accession, set()).add(item.accession)

        declared = item.other_included_managers_count
        if declared and len(item.other_file_numbers) + len(item.other_ciks) == 0:
            # The filer says it includes other managers but named none we can
            # resolve. Their holdings are still combined in this filing, so any
            # separate filing by those managers may double count invisibly.
            flags.append(
                f"unresolvable_other_managers: {item.accession} declares "
                f"{declared} included manager(s) but names none we can match"
            )

    # Mutual coverage: two filings each claim to include the other. Keep the
    # larger book as primary so the result is deterministic and the bigger,
    # more complete report survives.
    for accession, coverers in list(covered_by.items()):
        for coverer in list(coverers):
            if coverer in covered_by and accession in covered_by[coverer]:
                a = next((i for i in items if i.accession == accession), None)
                b = next((i for i in items if i.accession == coverer), None)
                if a is None or b is None:
                    continue
                keep, drop = (a, b) if a.reported_value >= b.reported_value else (b, a)
                covered_by.get(keep.accession, set()).discard(drop.accession)
                if not covered_by.get(keep.accession):
                    covered_by.pop(keep.accession, None)
                flags.append(
                    f"mutual_coverage: {a.accession} and {b.accession} each include the "
                    f"other; kept {keep.accession} (larger reported value) as primary"
                )

    all_accessions = {i.accession for i in items}
    covered = set(covered_by)
    return AffiliateGraph(
        period=period,
        covered_by={k: frozenset(v) for k, v in covered_by.items()},
        primary_accessions=frozenset(all_accessions - covered),
        covered_accessions=frozenset(covered),
        flags=tuple(dict.fromkeys(flags)),
    )


# ---------------------------------------------------------------------------
# Within-filing aggregation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AggregatedPosition:
    """One manager's total position in one security, for one period.

    Option and share rows are aggregated separately and never merged: their
    quantities and values are not the same kind of number (§8.4).
    """

    cusip: str
    is_option: bool
    put_call: str | None
    shares: int
    value: int
    row_count: int
    issuer_names: tuple[str, ...]
    title_of_class: str | None
    discretions: tuple[str, ...]
    other_manager_sequences: tuple[int, ...]
    voting_sole: int
    voting_shared: int
    voting_none: int

    @property
    def display_issuer(self) -> str | None:
        """Longest reported spelling — never used for grouping, only display.

        Grouping on `nameOfIssuer` is the §8.7 mistake; the canonical entity
        comes from the CUSIP.
        """
        return max(self.issuer_names, key=len) if self.issuer_names else None


def aggregate_positions(holdings: Iterable[Holding]) -> tuple[AggregatedPosition, ...]:
    """Sum a filing's rows into one position per (CUSIP, option leg).

    This is the correct treatment of intra-filing duplication: the rows are
    separate sub-adviser lots of the same holding, not double counting.
    """
    buckets: dict[tuple[str, bool, str | None], list[Holding]] = {}
    for h in holdings:
        key = (h.cusip or "", h.is_option, h.put_call)
        buckets.setdefault(key, []).append(h)

    out: list[AggregatedPosition] = []
    for (cusip, is_option, put_call), rows in buckets.items():
        names = tuple(dict.fromkeys(r.name_of_issuer for r in rows if r.name_of_issuer))
        discretions = tuple(
            dict.fromkeys(r.investment_discretion for r in rows if r.investment_discretion)
        )
        sequences: list[int] = []
        for r in rows:
            sequences.extend(r.other_manager_sequences)

        out.append(
            AggregatedPosition(
                cusip=cusip,
                is_option=is_option,
                put_call=put_call,
                shares=sum(r.ssh_prnamt or 0 for r in rows),
                value=sum(r.value_raw or 0 for r in rows),
                row_count=len(rows),
                issuer_names=names,
                title_of_class=next((r.title_of_class for r in rows if r.title_of_class), None),
                discretions=discretions,
                other_manager_sequences=tuple(sorted(set(sequences))),
                voting_sole=sum(r.voting_sole or 0 for r in rows),
                voting_shared=sum(r.voting_shared or 0 for r in rows),
                voting_none=sum(r.voting_none or 0 for r in rows),
            )
        )

    out.sort(key=lambda p: (-p.value, p.cusip, p.is_option))
    return tuple(out)
