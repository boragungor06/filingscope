"""Live-EDGAR ingest tests. No network: a fake client stands in for SecClient.

Every function under test takes the client as an argument and only ever calls
`.get(url, force=...)`, so the real code paths can be driven end to end with a
dict of URL -> bytes. Nothing here monkeypatches httpx, and nothing here talks
to sec.gov.

The bodies are the real shapes: EDGAR's submissions JSON (column-oriented, with
the `recent` block capped and the remainder spilled into `filings.files[]`), the
`index.json` directory listing, and Berkshire's Q2 2026 documents — whose
information table is named `56757.xml`, not `infotable.xml`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pytest

from filingscope.sources.live_edgar import (
    FilingRef,
    fetch_filing,
    iter_filings,
    pad_cik,
    resolve_documents,
)
from filingscope.sources.sec_client import NotFound

FIXTURES = Path(__file__).parent / "fixtures"

CIK = "0001067983"
ACC = "0001193125-26-352200"
BASE = "https://www.sec.gov/Archives/edgar/data/1067983/000119312526352200"
INDEX = f"{BASE}/index.json"
SUBMISSIONS = f"https://data.sec.gov/submissions/CIK{CIK}.json"
OVERFLOW_NAME = "CIK0001067983-submissions-001.json"
OVERFLOW_URL = f"https://data.sec.gov/submissions/{OVERFLOW_NAME}"


# --- fake client ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FakeResponse:
    """The only part of ArchivedResponse that live_edgar touches."""

    url: str
    content: bytes


class FakeSecClient:
    """A SecClient stand-in: same `.get(url, force=False)` contract, no sockets.

    Unknown URLs raise NotFound, exactly as the real client does on a 404, so
    the "this document does not exist" paths are exercised for real. Every call
    is recorded, which lets tests assert on what was *not* fetched — the only
    way to prove a lookup short-circuits instead of crawling a whole directory.
    """

    def __init__(self, bodies: dict[str, bytes]) -> None:
        self.bodies = dict(bodies)
        self.requested: list[str] = []
        self.forced: list[bool] = []

    def get(self, url: str, *, force: bool = False) -> FakeResponse:
        self.requested.append(url)
        self.forced.append(force)
        if url not in self.bodies:
            raise NotFound(url)
        return FakeResponse(url=url, content=self.bodies[url])

    @property
    def requested_names(self) -> list[str]:
        return [u.rsplit("/", 1)[-1] for u in self.requested]


# --- body builders --------------------------------------------------------

_COLUMNS = ("accessionNumber", "filingDate", "reportDate", "form", "primaryDocument")

Row = tuple[str, str, str, str, str]


def _block(rows: Sequence[Row]) -> dict[str, list[str]]:
    """EDGAR's submissions JSON is column-oriented: parallel lists, not records."""
    return {key: [row[i] for row in rows] for i, key in enumerate(_COLUMNS)}


def _submissions(rows: Sequence[Row], *, files: Sequence[dict] = ()) -> bytes:
    return json.dumps(
        {
            "cik": "1067983",
            "name": "BERKSHIRE HATHAWAY INC",
            "filings": {"recent": _block(rows), "files": list(files)},
        }
    ).encode()


def _overflow(rows: Sequence[Row]) -> bytes:
    """Overflow files are the bare column block, not wrapped in `filings`."""
    return json.dumps(_block(rows)).encode()


def _index(*names: str) -> bytes:
    items = [{"name": n, "type": "text.gif", "size": "4096"} for n in names]
    return json.dumps(
        {
            "directory": {
                "name": "/Archives/edgar/data/1067983/000119312526352200",
                "parent-dir": "/Archives/edgar/data/1067983/",
                "item": items,
            }
        }
    ).encode()


def _row(form: str, *, acc: str, filed: str, period: str = "2026-06-30") -> Row:
    return (acc, filed, period, form, "primary_doc.xml")


PRIMARY_DOC = (FIXTURES / "berkshire_2026q2_primary_doc.xml").read_bytes()
INFOTABLE = (FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes()

# A 13F-NT: the manager declares that an affiliate reports the positions. There
# is no information table in the filing directory at all.
NOTICE_DOC = b"""<?xml version="1.0" encoding="UTF-8"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/thirteenffiler"
                 xmlns:ns1="http://www.sec.gov/edgar/common">
  <headerData>
    <submissionType>13F-NT</submissionType>
    <filerInfo>
      <filer><credentials><cik>0001067983</cik></credentials></filer>
      <periodOfReport>06-30-2026</periodOfReport>
    </filerInfo>
  </headerData>
  <formData>
    <coverPage>
      <reportCalendarOrQuarter>06-30-2026</reportCalendarOrQuarter>
      <isAmendment>false</isAmendment>
      <filingManager><name>Example Advisers LLC</name></filingManager>
      <reportType>13F NOTICE</reportType>
      <form13FFileNumber>028-09999</form13FFileNumber>
    </coverPage>
    <signatureBlock>
      <name>Jane Filer</name>
      <title>Chief Compliance Officer</title>
      <signatureDate>08-14-2026</signatureDate>
    </signatureBlock>
  </formData>
</edgarSubmission>
"""

# Well-formed XML that is emphatically not an information table — filing agents
# do attach cover letters and correspondence as .xml.
NOT_A_TABLE = b'<?xml version="1.0"?><correspondence><body>See attached.</body></correspondence>'


def _ref(form: str = "13F-HR", *, primary_document: str | None = "primary_doc.xml") -> FilingRef:
    return FilingRef(
        cik=CIK,
        accession=ACC,
        form=form,
        filed_at=date(2026, 8, 14),
        period=date(2026, 6, 30),
        primary_document=primary_document,
    )


# --- pad_cik --------------------------------------------------------------


def test_pad_cik_normalises_every_input_form_to_ten_digits() -> None:
    """The submissions endpoint only answers to CIK{10-digit-zero-padded}.json.

    CIKs arrive bare from Archives paths, padded from submissions JSON, as ints
    from ticker maps, and prefixed from user input. Any of them reaching the URL
    unpadded is a 404, which iter_filings turns into "this manager has never
    filed" — a silent hole in coverage rather than an error.
    """
    assert pad_cik("1067983") == "0001067983"
    assert pad_cik("0001067983") == "0001067983"
    assert pad_cik(1067983) == "0001067983"
    assert pad_cik(320193) == "0000320193"
    assert pad_cik("CIK0001067983") == "0001067983"
    assert pad_cik("cik 1067983") == "0001067983"
    assert len({pad_cik(v) for v in ("1067983", "0001067983", 1067983, "CIK1067983")}) == 1


# --- FilingRef URLs -------------------------------------------------------


def test_base_url_drops_accession_dashes_and_leaves_the_cik_unpadded() -> None:
    """Archives paths use the *integer* CIK; only data.sec.gov wants it padded.

    https://www.sec.gov/Archives/edgar/data/1067983/000119312526352200 is the
    real shape. Zero-padding the directory segment or keeping the accession's
    dashes both produce a 404 on every document in the filing.
    """
    ref = _ref()
    assert ref.base_url == "https://www.sec.gov/Archives/edgar/data/1067983/000119312526352200"
    assert "0001067983" not in ref.base_url
    assert "-" not in ref.base_url.rsplit("/", 1)[-1]
    assert ref.index_url == f"{ref.base_url}/index.json"


def test_base_url_accepts_an_already_unpadded_cik() -> None:
    """Refs built from an Archives crawl carry the bare CIK; the URL must not shift."""
    bare = FilingRef(cik="1067983", accession=ACC, form="13F-HR", filed_at=None, period=None)
    assert bare.base_url == _ref().base_url


# --- iter_filings ---------------------------------------------------------


def test_iter_filings_keeps_only_13f_forms() -> None:
    """A prolific filer's index is mostly Forms 4 and 8-K.

    Everything that is not a 13F must be dropped before it reaches the parser,
    which would otherwise be handed an ownership form and produce a filing row
    with no holdings.
    """
    client = FakeSecClient(
        {
            SUBMISSIONS: _submissions(
                [
                    _row("4", acc="0001067983-26-000101", filed="2026-08-01", period=""),
                    _row("13F-HR", acc="0001193125-26-352200", filed="2026-08-14"),
                    _row("8-K", acc="0001067983-26-000102", filed="2026-08-05", period=""),
                    _row("13F-HR/A", acc="0001193125-26-360000", filed="2026-09-02"),
                    _row("13F-NT", acc="0001193125-26-370000", filed="2026-09-10"),
                    _row("NT 10-K", acc="0001067983-26-000103", filed="2026-03-01", period=""),
                    _row("13F-NT/A", acc="0001193125-26-380000", filed="2026-09-20"),
                    _row("SC 13G/A", acc="0001067983-26-000104", filed="2026-02-14", period=""),
                ]
            )
        }
    )

    refs = list(iter_filings(client, CIK))

    assert [r.form for r in refs] == ["13F-HR", "13F-HR/A", "13F-NT", "13F-NT/A"]
    assert all(r.cik == CIK for r in refs), "refs must carry the padded CIK"


def test_iter_filings_honours_since() -> None:
    """A refresh re-scans only recent quarters; `since` is what bounds the work."""
    client = FakeSecClient(
        {
            SUBMISSIONS: _submissions(
                [
                    _row("13F-HR", acc="0001193125-26-352200", filed="2026-08-14"),
                    _row("13F-HR", acc="0001193125-26-200000", filed="2026-05-15"),
                    _row("13F-HR", acc="0001193125-26-100000", filed="2026-02-14"),
                    _row("13F-HR", acc="0001193125-25-900000", filed="2025-11-14"),
                ]
            )
        }
    )

    recent = list(iter_filings(client, CIK, since=date(2026, 5, 1)))

    assert [r.accession for r in recent] == [
        "0001193125-26-352200",
        "0001193125-26-200000",
    ]
    assert len(list(iter_filings(client, CIK))) == 4, "no `since` means no filtering"


def test_iter_filings_returns_period_and_filed_at_as_dates() -> None:
    """`period` is the quarter the holdings describe; `filed_at` is when it landed.

    They are weeks or months apart, and the whole engine keys on period, so a
    ref that carried only one of them would silently misdate a quarter.
    """
    client = FakeSecClient(
        {
            SUBMISSIONS: _submissions(
                [
                    ("0001193125-26-352200", "2026-08-14", "2026-06-30", "13F-HR", "primary.xml"),
                ]
            )
        }
    )

    (ref,) = list(iter_filings(client, CIK))

    assert ref.filed_at == date(2026, 8, 14)
    assert ref.period == date(2026, 6, 30)
    assert ref.accession == "0001193125-26-352200"
    assert ref.primary_document == "primary.xml"


def test_iter_filings_tolerates_a_blank_report_date() -> None:
    """EDGAR emits "" rather than null for a missing reportDate; that is None, not ''."""
    client = FakeSecClient(
        {SUBMISSIONS: _submissions([_row("13F-HR", acc=ACC, filed="2026-08-14", period="")])}
    )

    (ref,) = list(iter_filings(client, CIK))

    assert ref.period is None
    assert ref.filed_at == date(2026, 8, 14)


def test_iter_filings_reads_13fs_that_exist_only_in_the_overflow_file() -> None:
    """EDGAR caps `recent` at 1,000 filings and spills the rest into filings.files[].

    THIS IS THE BUG THAT SILENTLY TRUNCATES A BACKFILL. A prolific filer (a bank
    that files a Form 4 every other day) burns the entire 1,000-row `recent`
    block on non-13F forms, so every one of its 13Fs lives in the overflow. Code
    that reads `recent` alone reports "this manager has no 13F history" and the
    run finishes green with a fraction of the filings.

    Here `recent` is a full 1,000 Form 4s and contains zero 13Fs; the only 13Fs
    in existence are in the overflow file.
    """
    recent_rows = [
        _row("4", acc=f"0001067983-26-{i:06d}", filed="2026-08-01", period="") for i in range(1000)
    ]
    overflow_rows = [
        _row("13F-HR", acc="0001193125-20-100000", filed="2020-02-14", period="2019-12-31"),
        _row("13F-HR", acc="0001193125-19-800000", filed="2019-11-14", period="2019-09-30"),
        _row("13F-HR/A", acc="0001193125-19-700000", filed="2019-08-20", period="2019-06-30"),
    ]
    client = FakeSecClient(
        {
            SUBMISSIONS: _submissions(
                recent_rows,
                files=[
                    {
                        "name": OVERFLOW_NAME,
                        "filingCount": len(overflow_rows),
                        "filingFrom": "2019-06-30",
                        "filingTo": "2020-02-14",
                    }
                ],
            ),
            OVERFLOW_URL: _overflow(overflow_rows),
        }
    )

    refs = list(iter_filings(client, CIK))

    assert len(recent_rows) == 1000, "the fixture must reproduce EDGAR's cap"
    assert [r.accession for r in refs] == [
        "0001193125-20-100000",
        "0001193125-19-800000",
        "0001193125-19-700000",
    ], "13Fs living only in the overflow file were dropped — backfill is truncated"
    assert [r.period for r in refs] == [
        date(2019, 12, 31),
        date(2019, 9, 30),
        date(2019, 6, 30),
    ]
    assert OVERFLOW_URL in client.requested, "the overflow file was never fetched"


def test_iter_filings_merges_recent_and_overflow_without_dropping_either() -> None:
    """The current quarter is in `recent`; the history is in the overflow. Need both."""
    client = FakeSecClient(
        {
            SUBMISSIONS: _submissions(
                [_row("13F-HR", acc="0001193125-26-352200", filed="2026-08-14")],
                files=[{"name": OVERFLOW_NAME, "filingCount": 1}],
            ),
            OVERFLOW_URL: _overflow(
                [
                    _row(
                        "13F-HR",
                        acc="0001193125-19-700000",
                        filed="2019-08-20",
                        period="2019-06-30",
                    )
                ]
            ),
        }
    )

    refs = list(iter_filings(client, CIK))

    assert [r.accession for r in refs] == [
        "0001193125-26-352200",
        "0001193125-19-700000",
    ]


def test_iter_filings_reads_an_overflow_file_wrapped_in_filings_recent() -> None:
    """Some overflow bodies repeat the `filings.recent` wrapper. Accept both shapes."""
    wrapped = json.dumps(
        {
            "filings": {
                "recent": _block([_row("13F-HR", acc="0001193125-19-700000", filed="2019-08-20")])
            }
        }
    ).encode()
    client = FakeSecClient(
        {
            SUBMISSIONS: _submissions([], files=[{"name": OVERFLOW_NAME}]),
            OVERFLOW_URL: wrapped,
        }
    )

    assert [r.accession for r in iter_filings(client, CIK)] == ["0001193125-19-700000"]


def test_iter_filings_survives_a_missing_overflow_file() -> None:
    """A 404 on one overflow shard must not cost us the filings we already have."""
    client = FakeSecClient(
        {
            SUBMISSIONS: _submissions(
                [_row("13F-HR", acc=ACC, filed="2026-08-14")],
                files=[{"name": "CIK0001067983-submissions-999.json"}, {"name": ""}],
            )
        }
    )

    assert [r.accession for r in iter_filings(client, CIK)] == [ACC]


def test_iter_filings_is_empty_when_the_cik_404s() -> None:
    """Most CIKs have never filed a 13F; that is a normal answer, not a failure.

    A backfill walks tens of thousands of CIKs. If a missing submissions index
    raised, the run would abort on the first operating company in the list.
    """
    client = FakeSecClient({})

    assert list(iter_filings(client, "0000000001")) == []
    assert client.requested == ["https://data.sec.gov/submissions/CIK0000000001.json"]


def test_iter_filings_requests_the_padded_submissions_url() -> None:
    """The caller may pass a bare CIK or an int; the URL must still be padded."""
    client = FakeSecClient({SUBMISSIONS: _submissions([])})

    assert list(iter_filings(client, 1067983)) == []
    assert client.requested == [SUBMISSIONS]


def test_iter_filings_force_propagates_to_the_overflow_fetch() -> None:
    """A refresh must bypass the Layer 0 archive on *every* index request.

    New filings and amendments only become visible through the submissions JSON,
    so a cached overflow shard would make the refresh a no-op for older shards.
    """
    client = FakeSecClient(
        {
            SUBMISSIONS: _submissions([], files=[{"name": OVERFLOW_NAME}]),
            OVERFLOW_URL: _overflow([]),
        }
    )

    list(iter_filings(client, CIK, force=True))

    assert client.requested == [SUBMISSIONS, OVERFLOW_URL]
    assert client.forced == [True, True]


# --- resolve_documents ----------------------------------------------------


def test_resolve_documents_finds_an_infotable_that_is_not_named_infotable() -> None:
    """Berkshire's Q2 2026 information table is `56757.xml`.

    Filing agents name the table whatever they like. Matching on the filename
    would drop the largest 13F in the market, so the table has to be identified
    from the document's own structure — and a non-table XML that sorts ahead of
    it must be rejected on structure too, not skipped by luck of the name.
    """
    decoy = "0001193125-26-352200.xml"  # sorts before 56757.xml, is not a table
    client = FakeSecClient(
        {
            INDEX: _index(
                "0001193125-26-352200-index.htm",
                "0001193125-26-352200.txt",
                decoy,
                "primary_doc.xml",
                "56757.xml",
            ),
            f"{BASE}/{decoy}": NOT_A_TABLE,
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
            f"{BASE}/56757.xml": INFOTABLE,
        }
    )

    primary_url, infotable_url = resolve_documents(client, _ref())

    assert primary_url == f"{BASE}/primary_doc.xml"
    assert infotable_url == f"{BASE}/56757.xml"
    assert client.requested_names == ["index.json", decoy, "56757.xml"], (
        "the decoy must be fetched and rejected structurally, then the real table accepted"
    )
    assert "primary_doc.xml" not in client.requested_names[1:], (
        "the cover page is never a table candidate"
    )


def test_resolve_documents_prefers_infotable_xml_without_fetching_other_xml() -> None:
    """When the conventional name is present, take it — do not crawl the folder.

    Every speculative fetch is a request against a shared ~10 req/s budget, and
    a directory can hold a dozen XML documents. `aaa-decoy.xml` sorts before
    `infotable.xml`, so if it is fetched at all, the preference is not working.
    """
    client = FakeSecClient(
        {
            INDEX: _index("aaa-decoy.xml", "infotable.xml", "primary_doc.xml", "zzz-extra.xml"),
            f"{BASE}/aaa-decoy.xml": INFOTABLE,
            f"{BASE}/infotable.xml": INFOTABLE,
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
            f"{BASE}/zzz-extra.xml": INFOTABLE,
        }
    )

    primary_url, infotable_url = resolve_documents(client, _ref())

    assert (primary_url, infotable_url) == (
        f"{BASE}/primary_doc.xml",
        f"{BASE}/infotable.xml",
    )
    assert client.requested_names == ["index.json", "infotable.xml"]
    assert "aaa-decoy.xml" not in client.requested_names
    assert "zzz-extra.xml" not in client.requested_names


def test_resolve_documents_matches_infotable_xml_case_insensitively() -> None:
    """Some agents upload `InfoTable.XML`; that is still the conventional name."""
    client = FakeSecClient(
        {
            INDEX: _index("InfoTable.XML", "primary_doc.xml", "aaa-decoy.xml"),
            f"{BASE}/InfoTable.XML": INFOTABLE,
            f"{BASE}/aaa-decoy.xml": NOT_A_TABLE,
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
        }
    )

    _, infotable_url = resolve_documents(client, _ref())

    assert infotable_url == f"{BASE}/InfoTable.XML"
    assert client.requested_names == ["index.json", "InfoTable.XML"]


def test_resolve_documents_ignores_non_xml_directory_entries() -> None:
    """A filing folder is mostly .htm/.txt/.jpg. Fetching those wastes the budget."""
    client = FakeSecClient(
        {
            INDEX: _index(
                "0001193125-26-352200-index.htm",
                "form13fInfoTable.html",
                "logo.jpg",
                "primary_doc.xml",
                "56757.xml",
            ),
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
            f"{BASE}/56757.xml": INFOTABLE,
        }
    )

    resolve_documents(client, _ref())

    assert client.requested_names == ["index.json", "56757.xml"]


def test_resolve_documents_returns_no_table_for_a_13f_nt_without_hunting() -> None:
    """A 13F-NT has no information table by definition (§8.8).

    Its directory can still contain other XML. Probing it would burn requests
    and risk attaching an unrelated table to a notice filing, which would invent
    a portfolio for a manager that reported none.
    """
    client = FakeSecClient(
        {
            INDEX: _index("primary_doc.xml", "aaa-something.xml"),
            f"{BASE}/primary_doc.xml": NOTICE_DOC,
            f"{BASE}/aaa-something.xml": INFOTABLE,
        }
    )

    primary_url, infotable_url = resolve_documents(client, _ref("13F-NT"))

    assert primary_url == f"{BASE}/primary_doc.xml"
    assert infotable_url is None
    assert client.requested == [INDEX], "a notice filing must cost exactly one request"


def test_resolve_documents_short_circuits_for_an_amended_notice_too() -> None:
    """13F-NT/A is a notice as well; the prefix check must cover the amendment."""
    client = FakeSecClient(
        {
            INDEX: _index("primary_doc.xml", "aaa-something.xml"),
            f"{BASE}/aaa-something.xml": INFOTABLE,
        }
    )

    assert resolve_documents(client, _ref("13F-NT/A"))[1] is None
    assert client.requested == [INDEX]


def test_resolve_documents_raises_not_found_without_a_primary_doc() -> None:
    """No cover page means no period, no manager, no amendment flag.

    There is nothing to stage, and quietly returning a table with no cover page
    would produce holdings attached to an unknown quarter.
    """
    client = FakeSecClient(
        {
            INDEX: _index("56757.xml", "0001193125-26-352200-index.htm"),
            f"{BASE}/56757.xml": INFOTABLE,
        }
    )

    with pytest.raises(NotFound):
        resolve_documents(client, _ref(primary_document=None))


def test_resolve_documents_falls_back_to_the_indexs_primary_document_name() -> None:
    """Older filings name the cover page after the accession, not primary_doc.xml.

    The submissions index tells us which document is primary; use it rather than
    giving up on a filing that is perfectly readable.
    """
    named = "0001193125-26-352200.xml"
    client = FakeSecClient(
        {
            INDEX: _index(named, "56757.xml"),
            f"{BASE}/{named}": PRIMARY_DOC,
            f"{BASE}/56757.xml": INFOTABLE,
        }
    )

    primary_url, infotable_url = resolve_documents(client, _ref(primary_document=named))

    assert primary_url == f"{BASE}/{named}"
    assert infotable_url == f"{BASE}/56757.xml"
    assert f"{BASE}/{named}" not in client.requested, "the cover page is not a table candidate"


def test_resolve_documents_returns_none_when_no_xml_is_a_table() -> None:
    """Report the absence; do not raise. fetch_filing turns this into a warning."""
    client = FakeSecClient(
        {
            INDEX: _index("primary_doc.xml", "correspondence.xml"),
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
            f"{BASE}/correspondence.xml": NOT_A_TABLE,
        }
    )

    assert resolve_documents(client, _ref()) == (f"{BASE}/primary_doc.xml", None)


def test_resolve_documents_skips_a_candidate_that_404s() -> None:
    """index.json can list a document the Archives no longer serves."""
    client = FakeSecClient(
        {
            # 13fInfoTable.xml is listed but not served, and sorts first.
            INDEX: _index("primary_doc.xml", "13fInfoTable.xml", "56757.xml"),
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
            f"{BASE}/56757.xml": INFOTABLE,
        }
    )

    _, infotable_url = resolve_documents(client, _ref())

    assert infotable_url == f"{BASE}/56757.xml"
    assert client.requested_names == ["index.json", "13fInfoTable.xml", "56757.xml"]


# --- fetch_filing ---------------------------------------------------------


def test_fetch_filing_parses_cover_page_and_table_together() -> None:
    """The baseline: a real 13F-HR whose table is structurally identified."""
    client = FakeSecClient(
        {
            INDEX: _index("primary_doc.xml", "56757.xml"),
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
            f"{BASE}/56757.xml": INFOTABLE,
        }
    )

    parsed = fetch_filing(client, _ref())

    assert parsed.filing.accession == ACC
    assert parsed.filing.cik == CIK
    assert parsed.filing.period_of_report == date(2026, 6, 30)
    assert parsed.filing.has_holdings is True
    assert len(parsed.holdings) == 89
    assert parsed.holdings[0].name_of_issuer == "ALLY FINL INC"
    assert parsed.warnings == ()


def test_fetch_filing_notice_yields_no_holdings_and_warns_about_the_affiliate() -> None:
    """A 13F-NT means an affiliate reports these positions — not a zero portfolio.

    Staging an empty holdings list without a warning is how "the manager went to
    cash this quarter" gets fabricated and how coverage statistics (§8.8) start
    lying. The warning is the record that the positions exist elsewhere.
    """
    client = FakeSecClient(
        {
            INDEX: _index("primary_doc.xml"),
            f"{BASE}/primary_doc.xml": NOTICE_DOC,
        }
    )

    parsed = fetch_filing(client, _ref("13F-NT"))

    assert parsed.filing.is_notice is True
    assert parsed.filing.has_holdings is False
    assert parsed.holdings == ()
    assert len(parsed.warnings) == 1
    (warning,) = parsed.warnings
    assert warning.startswith("notice_filing")
    assert "affiliate" in warning, "an empty portfolio must never be staged silently"


def test_fetch_filing_warns_instead_of_raising_when_no_table_is_found() -> None:
    """One unreadable filing must not abort a backfill of thousands.

    The cover page still parses, so the filing is staged with a flag and can be
    reprocessed from the Layer 0 archive once the parser learns the new shape.
    """
    client = FakeSecClient(
        {
            INDEX: _index("primary_doc.xml", "correspondence.xml"),
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
            f"{BASE}/correspondence.xml": NOT_A_TABLE,
        }
    )

    parsed = fetch_filing(client, _ref())

    assert parsed.holdings == ()
    assert parsed.filing.filing_manager_name == "Berkshire Hathaway Inc"
    assert len(parsed.warnings) == 1
    assert parsed.warnings[0].startswith("infotable_not_found")
    assert "notice_filing" not in parsed.warnings[0], (
        "a 13F-HR with no table is a defect, not an affiliate arrangement"
    )


def test_fetch_filing_propagates_force_to_every_request() -> None:
    """A refresh that re-reads any document from the archive cannot see corrections.

    Each document is requested exactly once. Identifying the table structurally
    already downloads it, and those bytes are carried forward rather than
    re-requested — under `force` a second request would be a real extra round
    trip against the shared SEC rate budget.
    """
    client = FakeSecClient(
        {
            INDEX: _index("primary_doc.xml", "56757.xml"),
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
            f"{BASE}/56757.xml": INFOTABLE,
        }
    )

    fetch_filing(client, _ref(), force=True)

    assert client.requested_names == [
        "index.json",
        "56757.xml",
        "primary_doc.xml",
    ]
    assert client.forced == [True] * 3
    assert client.requested_names.count("56757.xml") == 1, "no duplicate table fetch"


def test_fetch_filing_default_does_not_force_refetches() -> None:
    """The normal path must be servable from Layer 0 — reprocessing never re-crawls."""
    client = FakeSecClient(
        {
            INDEX: _index("primary_doc.xml", "56757.xml"),
            f"{BASE}/primary_doc.xml": PRIMARY_DOC,
            f"{BASE}/56757.xml": INFOTABLE,
        }
    )

    fetch_filing(client, _ref())

    assert client.forced == [False] * 3
