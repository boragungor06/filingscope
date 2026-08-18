"""Bulk Form 13F dataset ingest — the backfill path.

The SEC republishes every 13F it receives as a set of tab-separated files inside
one ZIP. Fetching a quarter of history is one HTTP request instead of ~35,000,
so this is how history gets loaded; `live_edgar` covers the current quarter and
the amendments that arrive after a dataset was cut.

Three things about these datasets drive the design:

* **The URL pattern changed.** The `{YYYY}q{N}_form13f.zip` form documented in
  §10 stops at ``2023q4``. From 2024 the SEC publishes overlapping three-month
  *filing-date* windows named ``01jun2024-31aug2024_form13f.zip``, and the
  changeover left a two-month stub (``01jan2024-29feb2024``). Nothing here
  hardcodes a quarter: :func:`discover_datasets` reads the landing page, and
  :func:`datasets_for_period` maps a period-of-report onto whichever windows can
  contain filings for it.

* **The window is the filing date, not the reporting period.** A dataset labelled
  ``01mar2026-31may2026`` is "filings received between those dates". It is
  dominated by the quarter that came due inside it (period 2026-03-31) but also
  carries late filings and amendments for periods years earlier. Treating the
  label as a reporting period silently mixes quarters.

* **The column set drifts.** ``FIGI`` only appears in later datasets, and the
  member list has grown. Required columns are validated on open and a format
  change raises :class:`BulkFormatChanged`; optional columns that are absent are
  substituted with SQL ``NULL`` rather than crashing.

Rows land in the same Layer 1 tables the live path writes, keyed on accession,
so Layer 2 has exactly one input shape. Coercion mirrors
:mod:`filingscope.parse.coerce` expression for expression, in SQL — the point is
that a filing staged from bulk and the same filing staged from XML are
indistinguishable downstream. Values are still verbatim: no unit correction, no
duplicate-CUSIP merge, no option rows dropped. Those belong to Layer 2.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import duckdb

from filingscope.parse.models import (
    NOTICE_SUBMISSION_TYPES,
    PARSE_VERSION,
)
from filingscope.sources.sec_client import SecClient

LANDING_URL = "https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets"
FILE_BASE = "https://www.sec.gov/files/structureddata/data/form-13f-data-sets/"
ZIP_SUFFIX = "_form13f.zip"

BULK_SUBDIR = "bulk"

#: Members we read. `OTHERMANAGER`/`OTHERMANAGER2` are tolerated as absent —
#: small datasets sometimes omit an empty member entirely.
MEMBERS: tuple[str, ...] = (
    "SUBMISSION",
    "COVERPAGE",
    "SUMMARYPAGE",
    "SIGNATURE",
    "OTHERMANAGER",
    "OTHERMANAGER2",
    "INFOTABLE",
)

REQUIRED_MEMBERS = frozenset({"SUBMISSION", "COVERPAGE", "INFOTABLE"})

#: Columns that must be present or the mapping below is not the mapping the SEC
#: is publishing any more. Anything not listed here degrades to NULL.
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "SUBMISSION": ("ACCESSION_NUMBER", "FILING_DATE", "SUBMISSIONTYPE", "CIK", "PERIODOFREPORT"),
    "COVERPAGE": ("ACCESSION_NUMBER", "FILINGMANAGER_NAME", "REPORTTYPE"),
    "SUMMARYPAGE": ("ACCESSION_NUMBER", "TABLEENTRYTOTAL", "TABLEVALUETOTAL"),
    "SIGNATURE": ("ACCESSION_NUMBER", "NAME"),
    "OTHERMANAGER": ("ACCESSION_NUMBER", "NAME"),
    "OTHERMANAGER2": ("ACCESSION_NUMBER", "SEQUENCENUMBER", "NAME"),
    "INFOTABLE": (
        "ACCESSION_NUMBER",
        "INFOTABLE_SK",
        "NAMEOFISSUER",
        "CUSIP",
        "VALUE",
        "SSHPRNAMT",
    ),
}

_MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}

_QUARTER_SLUG = re.compile(r"^(\d{4})q([1-4])$")
_WINDOW_SLUG = re.compile(r"^(\d{2})([a-z]{3})(\d{4})-(\d{2})([a-z]{3})(\d{4})$")
_ZIP_HREF = re.compile(r'href="([^"]*?/([^"/]+?)' + re.escape(ZIP_SUFFIX) + r')"', re.IGNORECASE)


class BulkError(RuntimeError):
    """Base class for bulk-dataset failures."""


class BulkFormatChanged(BulkError):
    """The ZIP no longer has the members or columns this module maps.

    Raised instead of silently producing NULL-filled rows: a dataset whose
    layout moved is a reason to reread the SEC's readme, not to keep ingesting.
    """


class DatasetNotFound(BulkError):
    """No published dataset matches the requested slug or period."""


# ---------------------------------------------------------------------------
# Dataset discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BulkDataset:
    """One published quarterly/rolling ZIP.

    `window_start`/`window_end` are **filing dates**, decoded from the slug. They
    are None when the SEC invents a slug shape we do not recognise, which is a
    signal to look rather than to guess.
    """

    slug: str
    url: str
    window_start: date | None = None
    window_end: date | None = None

    @property
    def window(self) -> tuple[date, date] | None:
        if self.window_start is None or self.window_end is None:
            return None
        return (self.window_start, self.window_end)

    def covers_filing_date(self, day: date) -> bool:
        w = self.window
        return w is not None and w[0] <= day <= w[1]


def dataset_url(slug: str) -> str:
    return f"{FILE_BASE}{slug}{ZIP_SUFFIX}"


def parse_slug(slug: str) -> tuple[date | None, date | None]:
    """Decode a dataset slug into its filing-date window.

    Two shapes are in use: ``2023q1`` (calendar quarter of receipt) and
    ``01jun2024-31aug2024`` (explicit range). Both are filing-date windows.
    """
    s = slug.strip().lower()

    q = _QUARTER_SLUG.match(s)
    if q:
        year, quarter = int(q.group(1)), int(q.group(2))
        start_month = 3 * (quarter - 1) + 1
        start = date(year, start_month, 1)
        end = _end_of_month(year, start_month + 2)
        return start, end

    w = _WINDOW_SLUG.match(s)
    if w:
        d1, m1, y1, d2, m2, y2 = w.groups()
        if m1 in _MONTHS and m2 in _MONTHS:
            return (
                date(int(y1), _MONTHS[m1], int(d1)),
                date(int(y2), _MONTHS[m2], int(d2)),
            )

    return None, None


def _end_of_month(year: int, month: int) -> date:
    if month == 12:
        return date(year, 12, 31)
    return date(year, month + 1, 1) - timedelta(days=1)


def make_dataset(slug: str) -> BulkDataset:
    start, end = parse_slug(slug)
    return BulkDataset(slug=slug, url=dataset_url(slug), window_start=start, window_end=end)


def discover_datasets(client: SecClient, *, force: bool = False) -> tuple[BulkDataset, ...]:
    """Read the landing page and return every published dataset, newest first.

    `force` re-fetches: the archived copy of the landing page is exactly how a
    newly published quarter would stay invisible.
    """
    html = client.get(LANDING_URL, force=force).text()
    return parse_landing_page(html)


def parse_landing_page(html: str) -> tuple[BulkDataset, ...]:
    seen: dict[str, BulkDataset] = {}
    for href, slug in _ZIP_HREF.findall(html):
        slug = slug.lower()
        if slug in seen:
            continue
        url = href if href.lower().startswith("http") else f"https://www.sec.gov{href}"
        start, end = parse_slug(slug)
        seen[slug] = BulkDataset(slug=slug, url=url, window_start=start, window_end=end)

    return tuple(
        sorted(
            seen.values(),
            key=lambda d: (d.window_start or date.min, d.slug),
            reverse=True,
        )
    )


def datasets_for_period(
    datasets: Iterable[BulkDataset],
    period: date,
    *,
    lag_days: int = 180,
) -> tuple[BulkDataset, ...]:
    """Datasets whose filing window can contain filings for `period`.

    A 13F is due 45 days after the period ends and amendments keep arriving for
    months, so the search window is ``[period, period + lag_days]``. More than
    one dataset is normal and both must be ingested for full coverage of a
    quarter — the original report and its later amendments routinely land in
    different windows.
    """
    lo, hi = period, period + timedelta(days=lag_days)
    hits = [d for d in datasets if d.window and d.window[0] <= hi and d.window[1] >= lo]
    return tuple(sorted(hits, key=lambda d: d.window_start or date.min))


# ---------------------------------------------------------------------------
# Download + extract
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExtractedDataset:
    """A dataset unpacked on disk, with its member files located and validated."""

    slug: str
    url: str
    directory: Path
    members: dict[str, Path]
    headers: dict[str, tuple[str, ...]]
    zip_bytes: int = 0
    notes: tuple[str, ...] = ()

    def has(self, member: str) -> bool:
        return member in self.members

    def header(self, member: str) -> frozenset[str]:
        return frozenset(self.headers.get(member, ()))


def bulk_dir(client_or_data_dir: SecClient | Path | str) -> Path:
    """Where extracted datasets live. Shared, so other agents can query them."""
    if isinstance(client_or_data_dir, SecClient):
        return Path(client_or_data_dir.settings.data_dir) / BULK_SUBDIR
    return Path(client_or_data_dir) / BULK_SUBDIR


def download_dataset(
    client: SecClient,
    dataset: BulkDataset | str,
    *,
    dest_dir: Path | None = None,
    refetch: bool = False,
    reextract: bool = False,
) -> ExtractedDataset:
    """Fetch a dataset ZIP through the Layer 0 archive and unpack its members.

    The ZIP goes through :class:`SecClient` like everything else, so it is rate
    limited, User-Agent'd and archived byte-for-byte. Re-running is cheap: the
    archive serves the bytes and extraction is skipped when the member files are
    already on disk at the size the ZIP declares.
    """
    ds = dataset if isinstance(dataset, BulkDataset) else make_dataset(dataset)
    dest = Path(dest_dir) if dest_dir is not None else bulk_dir(client)
    target = dest / ds.slug
    target.mkdir(parents=True, exist_ok=True)

    response = client.get(ds.url, force=refetch)
    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            out = target / Path(info.filename).name
            if not reextract and out.exists() and out.stat().st_size == info.file_size:
                continue
            out.write_bytes(zf.read(info))

    return open_extracted(target, slug=ds.slug, url=ds.url, zip_bytes=len(response.content))


def open_extracted(
    directory: Path | str,
    *,
    slug: str | None = None,
    url: str | None = None,
    zip_bytes: int = 0,
) -> ExtractedDataset:
    """Locate and validate the member TSVs of an already-extracted dataset."""
    directory = Path(directory)
    if not directory.is_dir():
        raise DatasetNotFound(f"no extracted dataset at {directory}")

    by_stem = {p.stem.upper(): p for p in sorted(directory.glob("*.tsv"))}
    by_stem.update({p.stem.upper(): p for p in sorted(directory.glob("*.TSV"))})

    members: dict[str, Path] = {}
    headers: dict[str, tuple[str, ...]] = {}
    notes: list[str] = []

    for member in MEMBERS:
        path = by_stem.get(member)
        if path is None:
            if member in REQUIRED_MEMBERS:
                raise BulkFormatChanged(
                    f"{directory}: required member {member}.tsv is missing "
                    f"(found {sorted(by_stem)})"
                )
            notes.append(f"missing_member: {member}.tsv")
            continue
        header = _read_header(path)
        missing = [c for c in REQUIRED_COLUMNS.get(member, ()) if c not in header]
        if missing:
            raise BulkFormatChanged(
                f"{path.name}: required column(s) {missing} absent. Header is {list(header)}. "
                "The SEC changed the dataset layout; re-read FORM13F_metadata.json "
                "before trusting this mapping."
            )
        members[member] = path
        headers[member] = header
        for optional in _OPTIONAL_COLUMNS.get(member, ()):
            if optional not in header:
                notes.append(f"absent_column: {member}.{optional} -> NULL")

    return ExtractedDataset(
        slug=slug or directory.name,
        url=url or dataset_url(slug or directory.name),
        directory=directory,
        members=members,
        headers=headers,
        zip_bytes=zip_bytes,
        notes=tuple(notes),
    )


#: Columns we map when present. Their absence is recorded, not fatal — `FIGI`
#: for instance only exists in datasets from 2024 onward.
_OPTIONAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "INFOTABLE": ("FIGI", "TITLEOFCLASS", "SSHPRNAMTTYPE", "PUTCALL", "OTHERMANAGER"),
    "COVERPAGE": ("CRDNUMBER", "SECFILENUMBER", "PROVIDEINFOFORINSTRUCTION5"),
    "SUMMARYPAGE": ("OTHERINCLUDEDMANAGERSCOUNT", "ISCONFIDENTIALOMITTED"),
    "OTHERMANAGER": ("OTHERMANAGER_SK", "CIK", "FORM13FFILENUMBER"),
    "OTHERMANAGER2": ("CIK", "FORM13FFILENUMBER"),
}


def _read_header(path: Path) -> tuple[str, ...]:
    with path.open("rb") as fh:
        first = fh.readline()
    line = first.decode("utf-8-sig", errors="replace").rstrip("\r\n")
    return tuple(c.strip().upper() for c in line.split("\t"))


# ---------------------------------------------------------------------------
# SQL coercion — mirrors filingscope.parse.coerce
# ---------------------------------------------------------------------------


def _q(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _read_csv(path: Path) -> str:
    """A read_csv call tuned for these files.

    `quote=''` matters: the TSVs are unquoted, and a default `"` quote character
    turns an issuer name containing an inch mark into a swallowed row. `all_varchar`
    keeps every value as filed so the coercion below — not DuckDB's sniffer —
    decides what a number is.
    """
    return (
        f"read_csv({_q(path)}, delim='\t', header=true, quote='', escape='', "
        "all_varchar=true, sample_size=-1)"
    )


def _col(header: frozenset[str], name: str, alias: str = "") -> str:
    """Reference a column, or NULL when this dataset vintage lacks it."""
    ref = f'{alias}."{name}"' if alias else f'"{name}"'
    return ref if name in header else "NULL"


def sql_to_str(expr: str) -> str:
    """`coerce.to_str`: collapse whitespace runs, strip, empty becomes NULL."""
    return f"nullif(trim(regexp_replace({expr}, '\\s+', ' ', 'g')), '')"


def sql_to_upper(expr: str) -> str:
    return f"upper({sql_to_str(expr)})"


def sql_to_int(expr: str) -> str:
    """`coerce.to_int`: tolerate separators, then a rounded decimal tail."""
    cleaned = f"nullif(regexp_replace({expr}, '[,\\s$_]', '', 'g'), '')"
    return (
        f"coalesce(try_cast({cleaned} AS BIGINT), "
        f"try_cast(round(try_cast({cleaned} AS DOUBLE)) AS BIGINT))"
    )


def sql_to_bool(expr: str) -> str:
    """`coerce.to_bool`: true/t/y/yes/1 and false/f/n/no/0, anything else NULL."""
    return (
        f"CASE lower(trim({expr})) "
        "WHEN 'true' THEN TRUE WHEN 't' THEN TRUE WHEN 'y' THEN TRUE "
        "WHEN 'yes' THEN TRUE WHEN '1' THEN TRUE "
        "WHEN 'false' THEN FALSE WHEN 'f' THEN FALSE WHEN 'n' THEN FALSE "
        "WHEN 'no' THEN FALSE WHEN '0' THEN FALSE ELSE NULL END"
    )


#: DD-MON-YYYY is what the bulk TSVs use (`31-MAR-2026`). `coerce.to_date` does
#: not accept it — it was written for the XML path — so the remaining formats it
#: does accept are appended here in its order, keeping the two paths agreed on
#: ambiguous values.
_DATE_FORMATS = ("%d-%b-%Y", "%m-%d-%Y", "%Y-%m-%d", "%m/%d/%Y", "%Y%m%d", "%d-%m-%Y")


def sql_to_date(expr: str) -> str:
    fmts = ", ".join(f"'{f}'" for f in _DATE_FORMATS)
    return f"try_cast(try_strptime(trim({expr}), [{fmts}]) AS DATE)"


def sql_to_cusip(expr: str) -> str:
    """`coerce.to_cusip`: uppercase, strip punctuation, left-pad a lost zero."""
    cleaned = f"nullif(regexp_replace({sql_to_upper(expr)}, '[^0-9A-Z]', '', 'g'), '')"
    return f"CASE WHEN length({cleaned}) = 8 THEN '0' || {cleaned} ELSE {cleaned} END"


def sql_put_call(expr: str) -> str:
    """`infotable._put_call`: normalise to exactly Put / Call, else NULL."""
    u = sql_to_upper(expr)
    return (
        f"CASE WHEN {u} IS NULL THEN NULL "
        f"WHEN starts_with({u}, 'P') THEN 'Put' "
        f"WHEN starts_with({u}, 'C') THEN 'Call' ELSE NULL END"
    )


def sql_pad_cik(expr: str) -> str:
    """`primary_doc._pad_cik`: 10-digit zero pad, and '' — not NULL — when empty.

    The empty string is a wart, faithfully reproduced: the live path stores '' for
    an other-manager with no CIK, and Layer 2 must not have to handle two
    spellings of "absent" depending on which ingest path ran.
    """
    digits = f"regexp_replace(coalesce({expr}, ''), '[^0-9]', '', 'g')"
    return (
        f"CASE WHEN {digits} = '' THEN '' "
        f"WHEN length({digits}) >= 10 THEN {digits} "
        f"ELSE lpad({digits}, 10, '0') END"
    )


def sql_amendment_type(expr: str) -> str:
    """`primary_doc._amendment_type`: squash separators, fold NEWHOLDINGS."""
    upper = sql_to_upper(expr)
    squashed = (
        f"nullif(trim(regexp_replace(replace(replace({upper}, '_', ' '), '-', ' '), "
        "'\\s+', ' ', 'g')), '')"
    )
    return (
        f"CASE WHEN {squashed} IS NULL THEN NULL "
        f"WHEN replace({squashed}, ' ', '') = 'NEWHOLDINGS' THEN 'NEW HOLDINGS' "
        f"ELSE {squashed} END"
    )


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BulkIngestResult:
    """What one dataset put into Layer 1."""

    slug: str
    url: str
    accessions: int = 0
    filings: int = 0
    holdings: int = 0
    other_managers: int = 0
    checks: int = 0
    skipped_existing: int = 0
    notes: tuple[str, ...] = field(default=())

    def __str__(self) -> str:  # pragma: no cover - reporting convenience
        return (
            f"{self.slug}: {self.filings:,} filings, {self.holdings:,} holdings, "
            f"{self.other_managers:,} other-manager rows"
        )


_ACC_TABLE = "_fs_bulk_accessions"


def ingest_dataset(
    con: duckdb.DuckDBPyConnection,
    extracted: ExtractedDataset,
    *,
    only_missing: bool = False,
) -> BulkIngestResult:
    """Land one extracted dataset in Layer 1, replacing anything already staged.

    Idempotent by accession: every accession the dataset mentions is deleted from
    all four staging tables before the inserts run, so re-ingesting a quarter
    replaces rather than duplicates. Set `only_missing` to leave accessions that
    are already staged alone — useful when the live path has already pulled the
    current quarter and you only want the backfill to fill gaps.
    """
    sub = extracted.members["SUBMISSION"]
    notes = list(extracted.notes)

    con.execute(
        f"CREATE OR REPLACE TEMP TABLE {_ACC_TABLE} AS "
        f'SELECT DISTINCT "ACCESSION_NUMBER" AS accession FROM {_read_csv(sub)} '
        'WHERE "ACCESSION_NUMBER" IS NOT NULL'
    )
    total = _scalar(con, f"SELECT count(*) FROM {_ACC_TABLE}")

    skipped = 0
    if only_missing:
        con.execute(
            f"DELETE FROM {_ACC_TABLE} WHERE accession IN "
            "(SELECT accession FROM staging.filing WHERE parse_version >= ?)",
            [PARSE_VERSION],
        )
        skipped = total - _scalar(con, f"SELECT count(*) FROM {_ACC_TABLE}")

    if _scalar(con, f"SELECT count(*) FROM {_ACC_TABLE}") == 0:
        con.execute(f"DROP TABLE IF EXISTS {_ACC_TABLE}")
        return BulkIngestResult(
            slug=extracted.slug,
            url=extracted.url,
            accessions=total,
            skipped_existing=skipped,
            notes=tuple(notes),
        )

    # Layer 1 is replace-by-accession. Children first so nothing is orphaned if
    # the run is interrupted between statements.
    for table in (
        "staging.holding",
        "staging.other_manager",
        "staging.filing_check",
        "staging.filing",
    ):
        con.execute(f"DELETE FROM {table} WHERE accession IN (SELECT accession FROM {_ACC_TABLE})")

    filings = _insert_filings(con, extracted)
    managers = _insert_other_managers(con, extracted)
    holdings = _insert_holdings(con, extracted)
    checks = _insert_checks(con, extracted)

    con.execute(
        """
        INSERT INTO meta.ingest_log
            (accession, cik, stage, status, detail, parse_version, source_url)
        VALUES (?, NULL, 'bulk_stage', 'ok', ?, ?, ?)
        """,
        [
            extracted.slug,
            f"filings={filings} holdings={holdings} other_managers={managers}",
            PARSE_VERSION,
            extracted.url,
        ],
    )

    con.execute(f"DROP TABLE IF EXISTS {_ACC_TABLE}")

    return BulkIngestResult(
        slug=extracted.slug,
        url=extracted.url,
        accessions=total,
        filings=filings,
        holdings=holdings,
        other_managers=managers,
        checks=checks,
        skipped_existing=skipped,
        notes=tuple(notes),
    )


def _scalar(con: duckdb.DuckDBPyConnection, sql: str) -> int:
    row = con.execute(sql).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _dedup(path: Path, header: tuple[str, ...], key: str = "ACCESSION_NUMBER") -> str:
    """One row per `key`, chosen deterministically.

    The SEC declares ACCESSION_NUMBER as the primary key of SUBMISSION,
    COVERPAGE, SUMMARYPAGE and SIGNATURE, and it holds today. Enforcing it here
    anyway means a future dataset that gains a second signatory row produces one
    filing row rather than a primary-key explosion halfway through a backfill.
    """
    order = ", ".join(f'"{c}" NULLS LAST' for c in header)
    return (
        f"(SELECT * FROM {_read_csv(path)} "
        f'QUALIFY row_number() OVER (PARTITION BY "{key}" ORDER BY {order}) = 1)'
    )


def _insert_filings(con: duckdb.DuckDBPyConnection, ex: ExtractedDataset) -> int:
    cov = ex.header("COVERPAGE")
    summ = ex.header("SUMMARYPAGE")
    sig = ex.header("SIGNATURE")

    cover_rel = _dedup(ex.members["COVERPAGE"], ex.headers["COVERPAGE"])
    summary_rel = (
        _dedup(ex.members["SUMMARYPAGE"], ex.headers["SUMMARYPAGE"])
        if ex.has("SUMMARYPAGE")
        else '(SELECT NULL AS "ACCESSION_NUMBER" WHERE FALSE)'
    )
    signature_rel = (
        _dedup(ex.members["SIGNATURE"], ex.headers["SIGNATURE"])
        if ex.has("SIGNATURE")
        else '(SELECT NULL AS "ACCESSION_NUMBER" WHERE FALSE)'
    )

    # The cover page's reportCalendarOrQuarter and the header's periodOfReport
    # agree in well-formed filings; prefer SUBMISSION and fall back, exactly as
    # parse_primary_doc does in reverse for the XML.
    period = (
        f"coalesce({sql_to_date('s."PERIODOFREPORT"')}, "
        f"{sql_to_date(_col(cov, 'REPORTCALENDARORQUARTER', 'c'))})"
    )

    sql = f"""
    INSERT INTO staging.filing (
        accession, cik, submission_type, report_type, period_of_report, filed_at,
        filing_manager_name, is_amendment, amendment_no, amendment_type,
        form_13f_file_number, crd_number, sec_file_number, provide_info_for_instruction5,
        street1, street2, city, state_or_country, zip_code,
        signature_name, signature_title, signature_phone, signature_city,
        signature_state, signature_date,
        other_included_managers_count, table_entry_total, table_value_total,
        is_confidential_omitted, source_url, infotable_url, parse_version
    )
    SELECT
        s."ACCESSION_NUMBER",
        {sql_pad_cik('s."CIK"')},
        {sql_to_upper('s."SUBMISSIONTYPE"')},
        {sql_to_upper(_col(cov, "REPORTTYPE", "c"))},
        {period},
        {sql_to_date('s."FILING_DATE"')},
        {sql_to_str(_col(cov, "FILINGMANAGER_NAME", "c"))},
        {sql_to_bool(_col(cov, "ISAMENDMENT", "c"))},
        {sql_to_int(_col(cov, "AMENDMENTNO", "c"))},
        {sql_amendment_type(_col(cov, "AMENDMENTTYPE", "c"))},
        {sql_to_str(_col(cov, "FORM13FFILENUMBER", "c"))},
        {sql_to_str(_col(cov, "CRDNUMBER", "c"))},
        {sql_to_str(_col(cov, "SECFILENUMBER", "c"))},
        {sql_to_bool(_col(cov, "PROVIDEINFOFORINSTRUCTION5", "c"))},
        {sql_to_str(_col(cov, "FILINGMANAGER_STREET1", "c"))},
        {sql_to_str(_col(cov, "FILINGMANAGER_STREET2", "c"))},
        {sql_to_str(_col(cov, "FILINGMANAGER_CITY", "c"))},
        {sql_to_upper(_col(cov, "FILINGMANAGER_STATEORCOUNTRY", "c"))},
        {sql_to_str(_col(cov, "FILINGMANAGER_ZIPCODE", "c"))},
        {sql_to_str(_col(sig, "NAME", "g"))},
        {sql_to_str(_col(sig, "TITLE", "g"))},
        {sql_to_str(_col(sig, "PHONE", "g"))},
        {sql_to_str(_col(sig, "CITY", "g"))},
        {sql_to_upper(_col(sig, "STATEORCOUNTRY", "g"))},
        {sql_to_date(_col(sig, "SIGNATUREDATE", "g"))},
        {sql_to_int(_col(summ, "OTHERINCLUDEDMANAGERSCOUNT", "m"))},
        {sql_to_int(_col(summ, "TABLEENTRYTOTAL", "m"))},
        {sql_to_int(_col(summ, "TABLEVALUETOTAL", "m"))},
        {sql_to_bool(_col(summ, "ISCONFIDENTIALOMITTED", "m"))},
        ?, ?, ?
    FROM {_read_csv(ex.members["SUBMISSION"])} s
    JOIN {_ACC_TABLE} a ON a.accession = s."ACCESSION_NUMBER"
    LEFT JOIN {cover_rel} c     ON c."ACCESSION_NUMBER" = s."ACCESSION_NUMBER"
    LEFT JOIN {summary_rel} m   ON m."ACCESSION_NUMBER" = s."ACCESSION_NUMBER"
    LEFT JOIN {signature_rel} g ON g."ACCESSION_NUMBER" = s."ACCESSION_NUMBER"
    """
    con.execute(sql, [ex.url, f"{ex.url}#INFOTABLE.tsv", PARSE_VERSION])
    return _scalar(
        con,
        f"SELECT count(*) FROM staging.filing WHERE accession IN "
        f"(SELECT accession FROM {_ACC_TABLE})",
    )


def _insert_other_managers(con: duckdb.DuckDBPyConnection, ex: ExtractedDataset) -> int:
    """Stage both affiliated-manager lists.

    `OTHERMANAGER2.tsv` is the summary-page list whose SEQUENCENUMBER the
    infotable's OTHERMANAGER column references; `OTHERMANAGER.tsv` is the
    separate cover-page list filed under Instruction 5. Conflating them would
    misattribute holdings, so they keep the same `origin` split the XML path uses.

    The cover-page list carries no sequence number in either the XML or the TSV,
    but `staging.other_manager` has it in the primary key, which DuckDB makes
    NOT NULL. A 1-based ordinal within the filing is substituted. It is positional
    bookkeeping, not filer-supplied data, and nothing references it.
    """
    inserted = 0

    if ex.has("OTHERMANAGER2"):
        h = ex.header("OTHERMANAGER2")
        cols = ex.headers["OTHERMANAGER2"]
        order = ", ".join(f'"{c}" NULLS LAST' for c in cols)
        name = f"coalesce({sql_to_str('o."NAME"')}, '')"
        seq = sql_to_int('o."SEQUENCENUMBER"')
        con.execute(
            f"""
            INSERT INTO staging.other_manager
                (accession, origin, sequence_number, name, form_13f_file_number, cik)
            SELECT accession, 'summary', sequence_number, name, form_13f_file_number, cik
            FROM (
                SELECT
                    o."ACCESSION_NUMBER" AS accession,
                    coalesce({seq}, row_number() OVER (
                        PARTITION BY o."ACCESSION_NUMBER" ORDER BY {order}
                    )) AS sequence_number,
                    {name} AS name,
                    {sql_to_str(_col(h, "FORM13FFILENUMBER", "o"))} AS form_13f_file_number,
                    {sql_pad_cik(_col(h, "CIK", "o"))} AS cik
                FROM {_read_csv(ex.members["OTHERMANAGER2"])} o
                JOIN {_ACC_TABLE} a ON a.accession = o."ACCESSION_NUMBER"
            )
            QUALIFY row_number() OVER (
                PARTITION BY accession, sequence_number, name
                ORDER BY form_13f_file_number NULLS LAST, cik NULLS LAST
            ) = 1
            """
        )

    if ex.has("OTHERMANAGER"):
        h = ex.header("OTHERMANAGER")
        cols = ex.headers["OTHERMANAGER"]
        order = ", ".join(f'"{c}" NULLS LAST' for c in cols)
        sk = _col(h, "OTHERMANAGER_SK", "o")
        ordinal_order = f"try_cast({sk} AS HUGEINT) NULLS LAST, {order}" if sk != "NULL" else order
        con.execute(
            f"""
            INSERT INTO staging.other_manager
                (accession, origin, sequence_number, name, form_13f_file_number, cik)
            SELECT accession, 'cover', sequence_number, name, form_13f_file_number, cik
            FROM (
                SELECT
                    o."ACCESSION_NUMBER" AS accession,
                    row_number() OVER (
                        PARTITION BY o."ACCESSION_NUMBER" ORDER BY {ordinal_order}
                    ) AS sequence_number,
                    coalesce({sql_to_str('o."NAME"')}, '') AS name,
                    {sql_to_str(_col(h, "FORM13FFILENUMBER", "o"))} AS form_13f_file_number,
                    {sql_pad_cik(_col(h, "CIK", "o"))} AS cik
                FROM {_read_csv(ex.members["OTHERMANAGER"])} o
                JOIN {_ACC_TABLE} a ON a.accession = o."ACCESSION_NUMBER"
            )
            QUALIFY row_number() OVER (
                PARTITION BY accession, sequence_number, name
                ORDER BY form_13f_file_number NULLS LAST, cik NULLS LAST
            ) = 1
            """
        )

    inserted = _scalar(
        con,
        "SELECT count(*) FROM staging.other_manager WHERE accession IN "
        f"(SELECT accession FROM {_ACC_TABLE})",
    )
    return inserted


def _insert_holdings(con: duckdb.DuckDBPyConnection, ex: ExtractedDataset) -> int:
    """Stage the information table verbatim.

    `row_num` is generated, not read: INFOTABLE_SK is a global surrogate key, not
    a per-filing line number. Ordering by it reproduces document order, which is
    what the XML path's enumerate() produces, so the same filing gets the same
    row numbers from either source.
    """
    h = ex.header("INFOTABLE")
    sk = 'i."INFOTABLE_SK"'
    con.execute(
        f"""
        INSERT INTO staging.holding (
            accession, row_num, name_of_issuer, title_of_class, cusip, figi,
            value_raw, ssh_prnamt, ssh_prnamt_type, put_call,
            investment_discretion, other_manager,
            voting_sole, voting_shared, voting_none, parse_version
        )
        SELECT
            i."ACCESSION_NUMBER",
            row_number() OVER (
                PARTITION BY i."ACCESSION_NUMBER"
                ORDER BY try_cast({sk} AS HUGEINT) NULLS LAST, {sk} NULLS LAST
            ),
            {sql_to_str('i."NAMEOFISSUER"')},
            {sql_to_str(_col(h, "TITLEOFCLASS", "i"))},
            {sql_to_cusip('i."CUSIP"')},
            {sql_to_upper(_col(h, "FIGI", "i"))},
            {sql_to_int('i."VALUE"')},
            {sql_to_int('i."SSHPRNAMT"')},
            {sql_to_upper(_col(h, "SSHPRNAMTTYPE", "i"))},
            {sql_put_call(_col(h, "PUTCALL", "i"))},
            {sql_to_upper(_col(h, "INVESTMENTDISCRETION", "i"))},
            {sql_to_str(_col(h, "OTHERMANAGER", "i"))},
            {sql_to_int(_col(h, "VOTING_AUTH_SOLE", "i"))},
            {sql_to_int(_col(h, "VOTING_AUTH_SHARED", "i"))},
            {sql_to_int(_col(h, "VOTING_AUTH_NONE", "i"))},
            {PARSE_VERSION}
        FROM {_read_csv(ex.members["INFOTABLE"])} i
        JOIN {_ACC_TABLE} a ON a.accession = i."ACCESSION_NUMBER"
        """
    )
    return _scalar(
        con,
        f"SELECT count(*) FROM staging.holding WHERE accession IN "
        f"(SELECT accession FROM {_ACC_TABLE})",
    )


def _insert_checks(con: duckdb.DuckDBPyConnection, ex: ExtractedDataset) -> int:
    """Reproduce `staging.check_filing` in SQL, over the rows just staged.

    The declared totals are the only self-validation a 13F offers, so they are
    recorded at stage time for both ingest paths. The 0.1% tolerance on the value
    total is the same one `FilingCheck.value_total_matches` applies, and for the
    same reason: filers round the declared total, and an exact-match flag that
    fires on a third of clean filings teaches everyone to ignore it.
    """
    notice = ", ".join(f"'{t}'" for t in sorted(NOTICE_SUBMISSION_TYPES))
    con.execute(
        f"""
        INSERT INTO staging.filing_check (
            accession, rows_parsed, entry_total_declared, entry_total_matches,
            value_sum_parsed, value_total_declared, value_total_matches, warnings
        )
        WITH agg AS (
            SELECT
                accession,
                count(*) AS rows_parsed,
                sum(coalesce(value_raw, 0))::HUGEINT AS value_sum,
                count(*) FILTER (
                    WHERE cusip IS NULL OR NOT regexp_matches(cusip, '^[0-9A-Z]{{9}}$')
                ) AS bad_cusips,
                count(*) FILTER (WHERE ssh_prnamt IS NULL) AS missing_qty,
                count(*) FILTER (WHERE put_call IS NOT NULL) AS option_rows
            FROM staging.holding
            WHERE accession IN (SELECT accession FROM {_ACC_TABLE})
            GROUP BY 1
        ),
        j AS (
            SELECT
                f.accession,
                coalesce(g.rows_parsed, 0) AS rows_parsed,
                f.table_entry_total,
                coalesce(g.value_sum, 0::HUGEINT) AS value_sum,
                f.table_value_total,
                coalesce(g.bad_cusips, 0) AS bad_cusips,
                coalesce(g.missing_qty, 0) AS missing_qty,
                coalesce(g.option_rows, 0) AS option_rows,
                f.is_confidential_omitted,
                f.period_of_report,
                upper(coalesce(f.submission_type, '')) AS stype
            FROM staging.filing f
            LEFT JOIN agg g USING (accession)
            WHERE f.accession IN (SELECT accession FROM {_ACC_TABLE})
        )
        SELECT
            accession,
            rows_parsed,
            table_entry_total,
            CASE WHEN table_entry_total IS NULL THEN NULL
                 ELSE rows_parsed = table_entry_total END,
            value_sum,
            table_value_total,
            CASE
                WHEN table_value_total IS NULL THEN NULL
                WHEN value_sum = table_value_total::HUGEINT THEN TRUE
                WHEN greatest(abs(value_sum), abs(table_value_total::HUGEINT)) = 0 THEN TRUE
                ELSE abs(value_sum - table_value_total::HUGEINT)::DOUBLE
                     / greatest(abs(value_sum), abs(table_value_total::HUGEINT))::DOUBLE
                     <= 0.001
            END,
            flatten([
                CASE WHEN is_confidential_omitted
                     THEN ['confidential_treatment: positions withheld from this filing']
                     ELSE []::VARCHAR[] END,
                CASE WHEN stype IN ({notice})
                     THEN ['notice_filing: 13F-NT carries no holdings']
                     ELSE []::VARCHAR[] END,
                CASE WHEN period_of_report IS NULL
                     THEN ['missing_period_of_report'] ELSE []::VARCHAR[] END,
                CASE WHEN bad_cusips > 0
                     THEN ['malformed_cusip: ' || bad_cusips || ' row(s)']
                     ELSE []::VARCHAR[] END,
                CASE WHEN missing_qty > 0
                     THEN ['missing_quantity: ' || missing_qty || ' row(s)']
                     ELSE []::VARCHAR[] END,
                CASE WHEN option_rows > 0
                     THEN ['option_rows: ' || option_rows] ELSE []::VARCHAR[] END,
                CASE WHEN rows_parsed = 0 AND stype NOT IN ({notice})
                     THEN ['bulk_no_infotable_rows: holdings report with no INFOTABLE rows '
                           'in this dataset']
                     ELSE []::VARCHAR[] END
            ])
        FROM j
        """
    )
    return _scalar(
        con,
        f"SELECT count(*) FROM staging.filing_check WHERE accession IN "
        f"(SELECT accession FROM {_ACC_TABLE})",
    )


# ---------------------------------------------------------------------------
# Convenience
# ---------------------------------------------------------------------------


def backfill(
    con: duckdb.DuckDBPyConnection,
    client: SecClient,
    slugs: Sequence[str],
    *,
    dest_dir: Path | None = None,
    only_missing: bool = False,
) -> list[BulkIngestResult]:
    """Download and ingest several datasets in order. Returns one result each."""
    results: list[BulkIngestResult] = []
    for slug in slugs:
        extracted = download_dataset(client, slug, dest_dir=dest_dir)
        results.append(ingest_dataset(con, extracted, only_missing=only_missing))
    return results
