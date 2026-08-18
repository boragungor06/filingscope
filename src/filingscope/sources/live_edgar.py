"""Live EDGAR ingest — the freshest path, used for the current quarter and for
amendments that arrive after a bulk dataset was published.

Two facts drive the design:

* The information table is not reliably named. Filing agents name it whatever
  they like; Berkshire's Q2 2026 table is `56757.xml`. It must be identified
  structurally, from the filing's own directory listing.
* Amendments trickle in for roughly six months after a quarter closes, so a
  refresh must be able to re-scan periods that already look complete.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date

from filingscope.parse.coerce import to_date
from filingscope.parse.infotable import looks_like_infotable, parse_infotable
from filingscope.parse.models import ParsedFiling
from filingscope.parse.primary_doc import parse_primary_doc
from filingscope.sources.sec_client import NotFound, SecClient

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE_BASE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}"

FORM_13F = ("13F-HR", "13F-HR/A", "13F-NT", "13F-NT/A")


@dataclass(frozen=True, slots=True)
class FilingRef:
    """A filing located in EDGAR's index, before its documents are fetched."""

    cik: str
    accession: str
    form: str
    filed_at: date | None
    period: date | None
    primary_document: str | None = None

    @property
    def base_url(self) -> str:
        return ARCHIVE_BASE.format(
            cik=str(int(self.cik)), acc_nodash=self.accession.replace("-", "")
        )

    @property
    def index_url(self) -> str:
        return f"{self.base_url}/index.json"


def pad_cik(cik: str | int) -> str:
    digits = "".join(ch for ch in str(cik) if ch.isdigit())
    return digits.zfill(10)


def iter_filings(
    client: SecClient,
    cik: str | int,
    *,
    forms: tuple[str, ...] = FORM_13F,
    since: date | None = None,
    force: bool = False,
) -> Iterator[FilingRef]:
    """Yield a manager's filings from the EDGAR submissions index.

    `force` re-fetches the index, which a refresh run wants: the submissions
    JSON is how new filings and amendments become visible at all, so serving it
    from the archive would make the refresh a no-op.
    """
    padded = pad_cik(cik)
    url = SUBMISSIONS_URL.format(cik=padded)
    try:
        payload = json.loads(client.get(url, force=force).content)
    except NotFound:
        return

    wanted = {f.upper() for f in forms}

    for block in _submission_blocks(client, payload, force=force):
        form_list = block.get("form") or []
        for i, form in enumerate(form_list):
            if form.upper() not in wanted:
                continue
            filed = to_date(_at(block, "filingDate", i))
            if since is not None and filed is not None and filed < since:
                continue
            yield FilingRef(
                cik=padded,
                accession=_at(block, "accessionNumber", i) or "",
                form=form.upper(),
                filed_at=filed,
                period=to_date(_at(block, "reportDate", i)),
                primary_document=_at(block, "primaryDocument", i),
            )


def _submission_blocks(client: SecClient, payload: dict, *, force: bool) -> Iterator[dict]:
    """The `recent` block plus any overflow files.

    EDGAR caps the inline `recent` block at 1,000 filings and spills the rest
    into separate JSON files. A prolific filer's older 13Fs live only in the
    overflow, so a backfill that reads `recent` alone silently starts partway
    through their history.
    """
    filings = payload.get("filings") or {}
    recent = filings.get("recent")
    if recent:
        yield recent
    for extra in filings.get("files") or []:
        name = extra.get("name")
        if not name:
            continue
        try:
            body = client.get(f"https://data.sec.gov/submissions/{name}", force=force).content
        except NotFound:
            continue
        block = json.loads(body)
        # Overflow files are the bare column block, not wrapped in `filings`.
        yield block.get("filings", {}).get("recent", block)


def _at(block: dict, key: str, index: int) -> str | None:
    values = block.get(key)
    if not values or index >= len(values):
        return None
    value = values[index]
    return value if value else None


@dataclass(frozen=True, slots=True)
class ResolvedDocuments:
    """Where a filing's documents live, plus the table bytes already in hand.

    Identifying the information table means downloading it — its filename is not
    dependable, so the only way to recognise it is to parse it. Carrying those
    bytes forward is what stops `fetch_filing` from requesting the same document
    twice, which on a forced refresh was a second real round trip against the
    shared SEC rate budget (44 KB twice, for Berkshire).
    """

    primary_url: str
    infotable_url: str | None
    infotable_body: bytes | None = None


def fetch_filing(client: SecClient, ref: FilingRef, *, force: bool = False) -> ParsedFiling:
    """Fetch and parse one 13F: cover page plus information table."""
    resolved = resolve(client, ref, force=force)

    filing = parse_primary_doc(
        client.get(resolved.primary_url, force=force).content,
        accession=ref.accession,
        cik=ref.cik,
    )

    warnings: list[str] = []
    holdings: tuple = ()

    if filing.is_notice:
        # 13F-NT declares that an affiliate reports these holdings. There is no
        # information table to fetch, and inventing an empty portfolio for the
        # manager would corrupt coverage statistics (§8.8).
        warnings.append("notice_filing: holdings reported by an affiliate")
    elif resolved.infotable_body is None:
        warnings.append("infotable_not_found: no information table in the filing directory")
    else:
        holdings = parse_infotable(resolved.infotable_body)

    return ParsedFiling(filing=filing, holdings=holdings, warnings=tuple(warnings))


def resolve_documents(
    client: SecClient, ref: FilingRef, *, force: bool = False
) -> tuple[str, str | None]:
    """(primary_doc_url, infotable_url) for a filing. See `resolve` for the bytes."""
    found = resolve(client, ref, force=force)
    return found.primary_url, found.infotable_url


def resolve(client: SecClient, ref: FilingRef, *, force: bool = False) -> ResolvedDocuments:
    """Locate the cover page and information table inside the filing directory.

    The information table is found by parsing candidate XML documents and
    checking their structure, because the filename is not dependable: Berkshire's
    Q2 2026 table is `56757.xml`.
    """
    listing = json.loads(client.get(ref.index_url, force=force).content)
    names = [
        item.get("name", "")
        for item in listing.get("directory", {}).get("item", [])
        if item.get("name", "").lower().endswith(".xml")
    ]

    primary_name = next((n for n in names if n.lower() == "primary_doc.xml"), None)
    if primary_name is None and ref.primary_document:
        primary_name = ref.primary_document
    if primary_name is None:
        raise NotFound(f"no primary_doc.xml in {ref.index_url}")
    primary_url = f"{ref.base_url}/{primary_name}"

    if ref.form.startswith("13F-NT"):
        return ResolvedDocuments(primary_url, None)

    # Prefer the conventional name, then fall back to structural identification.
    candidates = [n for n in names if n.lower() != (primary_name or "").lower()]
    candidates.sort(key=lambda n: (n.lower() != "infotable.xml", n.lower()))

    for name in candidates:
        url = f"{ref.base_url}/{name}"
        try:
            body = client.get(url, force=force).content
        except NotFound:
            continue
        if looks_like_infotable(body):
            return ResolvedDocuments(primary_url, url, body)

    return ResolvedDocuments(primary_url, None)
