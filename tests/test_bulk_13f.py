"""Bulk Form 13F dataset ingest.

No network. Every test but the one marked `network` builds synthetic TSVs in
tmp_path using the column headers actually published by the SEC (verified
against 2023q1, 01jun2024-31aug2024 and 01mar2026-31may2026 — all three carry an
identical header set, FIGI included).

The load-bearing test here is `test_bulk_and_live_paths_stage_identical_rows`:
the whole point of this module is that a filing staged from a bulk TSV and the
same filing staged from EDGAR XML are indistinguishable in Layer 1, so Layer 2
never has to ask which ingest path ran.
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import duckdb
import pytest

from filingscope.parse.infotable import parse_infotable
from filingscope.parse.models import ParsedFiling
from filingscope.parse.primary_doc import parse_primary_doc
from filingscope.sources.bulk_13f import (
    BulkFormatChanged,
    DatasetNotFound,
    dataset_url,
    datasets_for_period,
    ingest_dataset,
    make_dataset,
    open_extracted,
    parse_landing_page,
    parse_slug,
)
from filingscope.store.db import connect_memory
from filingscope.store.staging import stage_filing

FIXTURES = Path(__file__).parent / "fixtures"

# --- the real headers, copied verbatim from the published ZIPs ---------------

HEADERS: dict[str, tuple[str, ...]] = {
    "SUBMISSION": (
        "ACCESSION_NUMBER",
        "FILING_DATE",
        "SUBMISSIONTYPE",
        "CIK",
        "PERIODOFREPORT",
    ),
    "COVERPAGE": (
        "ACCESSION_NUMBER",
        "REPORTCALENDARORQUARTER",
        "ISAMENDMENT",
        "AMENDMENTNO",
        "AMENDMENTTYPE",
        "CONFDENIEDEXPIRED",
        "DATEDENIEDEXPIRED",
        "DATEREPORTED",
        "REASONFORNONCONFIDENTIALITY",
        "FILINGMANAGER_NAME",
        "FILINGMANAGER_STREET1",
        "FILINGMANAGER_STREET2",
        "FILINGMANAGER_CITY",
        "FILINGMANAGER_STATEORCOUNTRY",
        "FILINGMANAGER_ZIPCODE",
        "REPORTTYPE",
        "FORM13FFILENUMBER",
        "CRDNUMBER",
        "SECFILENUMBER",
        "PROVIDEINFOFORINSTRUCTION5",
        "ADDITIONALINFORMATION",
    ),
    "SUMMARYPAGE": (
        "ACCESSION_NUMBER",
        "OTHERINCLUDEDMANAGERSCOUNT",
        "TABLEENTRYTOTAL",
        "TABLEVALUETOTAL",
        "ISCONFIDENTIALOMITTED",
    ),
    "SIGNATURE": (
        "ACCESSION_NUMBER",
        "NAME",
        "TITLE",
        "PHONE",
        "SIGNATURE",
        "CITY",
        "STATEORCOUNTRY",
        "SIGNATUREDATE",
    ),
    "OTHERMANAGER": (
        "ACCESSION_NUMBER",
        "OTHERMANAGER_SK",
        "CIK",
        "FORM13FFILENUMBER",
        "CRDNUMBER",
        "SECFILENUMBER",
        "NAME",
    ),
    "OTHERMANAGER2": (
        "ACCESSION_NUMBER",
        "SEQUENCENUMBER",
        "CIK",
        "FORM13FFILENUMBER",
        "CRDNUMBER",
        "SECFILENUMBER",
        "NAME",
    ),
    "INFOTABLE": (
        "ACCESSION_NUMBER",
        "INFOTABLE_SK",
        "NAMEOFISSUER",
        "TITLEOFCLASS",
        "CUSIP",
        "FIGI",
        "VALUE",
        "SSHPRNAMT",
        "SSHPRNAMTTYPE",
        "PUTCALL",
        "INVESTMENTDISCRETION",
        "OTHERMANAGER",
        "VOTING_AUTH_SOLE",
        "VOTING_AUTH_SHARED",
        "VOTING_AUTH_NONE",
    ),
}

ACC = "0001234567-26-000001"


def sec_date(d: date | None) -> str:
    """The DD-MON-YYYY shape the bulk TSVs use, e.g. `31-MAR-2026`."""
    return "" if d is None else d.strftime("%d-%b-%Y").upper()


def write_tsv(path: Path, member: str, rows: list[dict], *, drop: tuple[str, ...] = ()) -> None:
    header = tuple(c for c in HEADERS[member] if c not in drop)
    lines = ["\t".join(header)]
    for row in rows:
        lines.append("\t".join("" if row.get(c) is None else str(row.get(c, "")) for c in header))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def make_dataset_dir(
    tmp_path: Path,
    *,
    slug: str = "2099q1",
    submission: list[dict] | None = None,
    coverpage: list[dict] | None = None,
    summarypage: list[dict] | None = None,
    signature: list[dict] | None = None,
    othermanager: list[dict] | None = None,
    othermanager2: list[dict] | None = None,
    infotable: list[dict] | None = None,
    omit: tuple[str, ...] = (),
    drop_columns: dict[str, tuple[str, ...]] | None = None,
) -> Path:
    """Write a miniature but structurally faithful dataset directory."""
    directory = tmp_path / slug
    directory.mkdir(parents=True, exist_ok=True)
    drop_columns = drop_columns or {}
    content = {
        "SUBMISSION": submission if submission is not None else [_submission()],
        "COVERPAGE": coverpage if coverpage is not None else [_coverpage()],
        "SUMMARYPAGE": summarypage if summarypage is not None else [_summarypage()],
        "SIGNATURE": signature if signature is not None else [_signature()],
        "OTHERMANAGER": othermanager or [],
        "OTHERMANAGER2": othermanager2 or [],
        "INFOTABLE": infotable if infotable is not None else [_infotable(1)],
    }
    for member, rows in content.items():
        if member in omit:
            continue
        write_tsv(directory / f"{member}.tsv", member, rows, drop=drop_columns.get(member, ()))
    return directory


def _submission(**kw) -> dict:
    return {
        "ACCESSION_NUMBER": ACC,
        "FILING_DATE": sec_date(date(2026, 5, 15)),
        "SUBMISSIONTYPE": "13F-HR",
        "CIK": "0001234567",
        "PERIODOFREPORT": sec_date(date(2026, 3, 31)),
        **kw,
    }


def _coverpage(**kw) -> dict:
    return {
        "ACCESSION_NUMBER": ACC,
        "REPORTCALENDARORQUARTER": sec_date(date(2026, 3, 31)),
        "ISAMENDMENT": "N",
        "FILINGMANAGER_NAME": "Test Capital  Management LLC",
        "FILINGMANAGER_STREET1": "1 Test Plaza",
        "FILINGMANAGER_CITY": "Omaha",
        "FILINGMANAGER_STATEORCOUNTRY": "ne",
        "FILINGMANAGER_ZIPCODE": "68131",
        "REPORTTYPE": "13F HOLDINGS REPORT",
        "FORM13FFILENUMBER": "028-04545",
        "PROVIDEINFOFORINSTRUCTION5": "N",
        **kw,
    }


def _summarypage(**kw) -> dict:
    return {
        "ACCESSION_NUMBER": ACC,
        "OTHERINCLUDEDMANAGERSCOUNT": "2",
        "TABLEENTRYTOTAL": "1",
        "TABLEVALUETOTAL": "1000",
        "ISCONFIDENTIALOMITTED": "N",
        **kw,
    }


def _signature(**kw) -> dict:
    return {
        "ACCESSION_NUMBER": ACC,
        "NAME": "Jane Filer",
        "TITLE": "Chief Compliance Officer",
        "PHONE": "402-346-1400",
        "SIGNATURE": "Jane Filer",
        "CITY": "Omaha",
        "STATEORCOUNTRY": "ne",
        "SIGNATUREDATE": sec_date(date(2026, 5, 15)),
        **kw,
    }


def _infotable(sk: int, **kw) -> dict:
    return {
        "ACCESSION_NUMBER": ACC,
        "INFOTABLE_SK": str(sk),
        "NAMEOFISSUER": "ACME CORP",
        "TITLEOFCLASS": "COM",
        "CUSIP": "037833100",
        "VALUE": "1000",
        "SSHPRNAMT": "100",
        "SSHPRNAMTTYPE": "SH",
        "INVESTMENTDISCRETION": "SOLE",
        "VOTING_AUTH_SOLE": "100",
        "VOTING_AUTH_SHARED": "0",
        "VOTING_AUTH_NONE": "0",
        **kw,
    }


@pytest.fixture
def con() -> duckdb.DuckDBPyConnection:
    c = connect_memory()
    yield c
    c.close()


def ingest(con: duckdb.DuckDBPyConnection, directory: Path, **kw):
    return ingest_dataset(con, open_extracted(directory), **kw)


# ---------------------------------------------------------------------------
# Slugs and URLs
# ---------------------------------------------------------------------------


def test_quarter_slug_decodes_to_a_calendar_quarter_of_filing_dates() -> None:
    assert parse_slug("2023q1") == (date(2023, 1, 1), date(2023, 3, 31))
    assert parse_slug("2023q4") == (date(2023, 10, 1), date(2023, 12, 31))
    assert parse_slug("2024q2") == (date(2024, 4, 1), date(2024, 6, 30))


def test_rolling_window_slug_decodes_to_its_explicit_range() -> None:
    assert parse_slug("01jun2024-31aug2024") == (date(2024, 6, 1), date(2024, 8, 31))
    # The two-month stub the SEC left when it changed naming schemes.
    assert parse_slug("01jan2024-29feb2024") == (date(2024, 1, 1), date(2024, 2, 29))
    assert parse_slug("01dec2025-28feb2026") == (date(2025, 12, 1), date(2026, 2, 28))


def test_unrecognised_slug_yields_no_window_rather_than_a_guess() -> None:
    assert parse_slug("2024h1") == (None, None)
    assert parse_slug("01xxx2024-31yyy2024") == (None, None)
    assert make_dataset("2024h1").window is None


def test_dataset_url_uses_the_structureddata_path() -> None:
    assert dataset_url("2023q1") == (
        "https://www.sec.gov/files/structureddata/data/form-13f-data-sets/2023q1_form13f.zip"
    )


# ---------------------------------------------------------------------------
# Landing-page discovery
# ---------------------------------------------------------------------------

LANDING_HTML = """
<table>
  <tr><td><a href="/files/structureddata/data/form-13f-data-sets/01mar2026-31may2026_form13f.zip">
      2026 March April May 13F</a></td><td>ZIP</td><td>94.81 MB</td></tr>
  <tr><td><a href="/files/structureddata/data/form-13f-data-sets/01jun2024-31aug2024_form13f.zip">
      2024 June July August 13F</a></td><td>ZIP</td><td>90 MB</td></tr>
  <tr><td><a href="https://www.sec.gov/files/structureddata/data/form-13f-data-sets/2023q1_form13f.zip">
      2023 Q1 13F</a></td><td>ZIP</td><td>70 MB</td></tr>
  <tr><td><a href="/files/form_13f_readme.pdf">readme</a></td></tr>
</table>
"""


def test_landing_page_yields_both_naming_schemes_newest_first() -> None:
    found = parse_landing_page(LANDING_HTML)
    assert [d.slug for d in found] == ["01mar2026-31may2026", "01jun2024-31aug2024", "2023q1"]
    assert found[0].window == (date(2026, 3, 1), date(2026, 5, 31))
    assert found[-1].window == (date(2023, 1, 1), date(2023, 3, 31))


def test_landing_page_absolutises_relative_hrefs() -> None:
    found = parse_landing_page(LANDING_HTML)
    assert all(d.url.startswith("https://www.sec.gov/") for d in found)


def test_landing_page_ignores_non_dataset_links() -> None:
    assert all("readme" not in d.slug for d in parse_landing_page(LANDING_HTML))


# ---------------------------------------------------------------------------
# Period -> dataset mapping
#
# This is the part the §10 URL pattern gets wrong. `2024q2_form13f.zip` does not
# exist; the filings for period 2024-06-30 live in a filing-date window.
# ---------------------------------------------------------------------------


def test_period_2024q2_maps_onto_the_rolling_window_that_contains_its_due_date() -> None:
    published = parse_landing_page(LANDING_HTML)
    hits = datasets_for_period(published, date(2024, 6, 30), lag_days=60)
    assert [d.slug for d in hits] == ["01jun2024-31aug2024"]


def test_period_lookup_returns_later_windows_too_because_amendments_trickle_in() -> None:
    published = parse_landing_page(LANDING_HTML)
    # A period whose original filings and later amendments straddle two windows.
    hits = datasets_for_period(published, date(2024, 6, 30), lag_days=800)
    assert [d.slug for d in hits] == ["01jun2024-31aug2024", "01mar2026-31may2026"]


def test_quarterly_files_are_filing_windows_not_reporting_periods() -> None:
    """2023q1 holds the filings *received* in Q1 2023 — overwhelmingly the
    quarter that came due inside it, period 2022-12-31.

    Verified against the real file: its 9,201 filings carry no period later than
    2022-12-31 at all. Reading the slug as a reporting period would attribute
    them to the wrong quarter.
    """
    published = parse_landing_page(LANDING_HTML)
    assert [d.slug for d in datasets_for_period(published, date(2022, 12, 31), lag_days=60)] == [
        "2023q1"
    ]
    # Filings for period 2023-03-31 arrive in April/May and land in 2023q2,
    # which this listing does not publish. 2023q1 only brushes the search window
    # on its final day — the one day a manager could file for a quarter that
    # ended that same morning.
    hits = datasets_for_period(published, date(2023, 3, 31), lag_days=60)
    assert [d.slug for d in hits] == ["2023q1"]
    assert hits[0].window_end == date(2023, 3, 31)
    assert not hits[0].covers_filing_date(date(2023, 4, 1))


# ---------------------------------------------------------------------------
# Format validation
# ---------------------------------------------------------------------------


def test_open_extracted_records_every_member_header(tmp_path: Path) -> None:
    ex = open_extracted(make_dataset_dir(tmp_path))
    assert set(ex.members) == set(HEADERS)
    assert ex.headers["INFOTABLE"] == HEADERS["INFOTABLE"]
    assert ex.notes == ()


def test_missing_directory_raises(tmp_path: Path) -> None:
    with pytest.raises(DatasetNotFound):
        open_extracted(tmp_path / "nope")


def test_missing_required_member_raises_rather_than_ingesting_a_partial_quarter(
    tmp_path: Path,
) -> None:
    directory = make_dataset_dir(tmp_path, omit=("INFOTABLE",))
    with pytest.raises(BulkFormatChanged, match="INFOTABLE"):
        open_extracted(directory)


def test_missing_required_column_raises(tmp_path: Path) -> None:
    directory = make_dataset_dir(tmp_path, drop_columns={"INFOTABLE": ("CUSIP",)})
    with pytest.raises(BulkFormatChanged, match="CUSIP"):
        open_extracted(directory)


def test_absent_optional_column_degrades_to_null_and_is_reported(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """FIGI is the column most likely to vanish on an older dataset vintage."""
    directory = make_dataset_dir(tmp_path, drop_columns={"INFOTABLE": ("FIGI",)})
    ex = open_extracted(directory)
    assert "absent_column: INFOTABLE.FIGI -> NULL" in ex.notes
    result = ingest_dataset(con, ex)
    assert result.holdings == 1
    assert con.execute("SELECT figi FROM staging.holding").fetchone() == (None,)


def test_absent_optional_member_is_a_note_not_a_failure(tmp_path: Path) -> None:
    ex = open_extracted(make_dataset_dir(tmp_path, omit=("OTHERMANAGER",)))
    assert "missing_member: OTHERMANAGER.tsv" in ex.notes


# ---------------------------------------------------------------------------
# Filing mapping
# ---------------------------------------------------------------------------


def test_filing_columns_map_from_submission_coverpage_summary_and_signature(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    ingest(con, make_dataset_dir(tmp_path))
    row = con.execute(
        """
        SELECT accession, cik, submission_type, report_type, period_of_report, filed_at,
               filing_manager_name, is_amendment, provide_info_for_instruction5,
               street1, city, state_or_country, zip_code, form_13f_file_number,
               signature_name, signature_title, signature_phone, signature_city,
               signature_state, signature_date,
               other_included_managers_count, table_entry_total, table_value_total,
               is_confidential_omitted, parse_version
        FROM staging.filing
        """
    ).fetchone()
    assert row == (
        ACC,
        "0001234567",
        "13F-HR",
        "13F HOLDINGS REPORT",
        date(2026, 3, 31),
        date(2026, 5, 15),
        # to_str collapses the double space, exactly as the XML path does.
        "Test Capital Management LLC",
        False,
        False,
        "1 Test Plaza",
        "Omaha",
        "NE",
        "68131",
        "028-04545",
        "Jane Filer",
        "Chief Compliance Officer",
        "402-346-1400",
        "Omaha",
        "NE",
        date(2026, 5, 15),
        2,
        1,
        1000,
        False,
        1,
    )


def test_dd_mon_yyyy_dates_are_parsed(tmp_path: Path, con: duckdb.DuckDBPyConnection) -> None:
    """`31-MAR-2026` is the only date shape these files use and coerce.to_date
    does not accept it — the SQL path must."""
    ingest(con, make_dataset_dir(tmp_path))
    assert con.execute("SELECT period_of_report, filed_at FROM staging.filing").fetchone() == (
        date(2026, 3, 31),
        date(2026, 5, 15),
    )


def test_period_falls_back_to_the_cover_page_when_submission_is_blank(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    directory = make_dataset_dir(tmp_path, submission=[_submission(PERIODOFREPORT="")])
    ingest(con, directory)
    assert con.execute("SELECT period_of_report FROM staging.filing").fetchone()[0] == date(
        2026, 3, 31
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("Y", True), ("N", False), ("y", True), ("", None), ("maybe", None)],
)
def test_isamendment_uses_the_same_boolean_vocabulary_as_the_xml_path(
    tmp_path: Path, con: duckdb.DuckDBPyConnection, raw: str, expected: bool | None
) -> None:
    directory = make_dataset_dir(
        tmp_path, slug=f"b{raw or 'blank'}", coverpage=[_coverpage(ISAMENDMENT=raw)]
    )
    ingest(con, directory)
    assert con.execute("SELECT is_amendment FROM staging.filing").fetchone()[0] is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("RESTATEMENT", "RESTATEMENT"),
        ("NEW HOLDINGS", "NEW HOLDINGS"),
        ("new  holdings", "NEW HOLDINGS"),
        ("NEW-HOLDINGS", "NEW HOLDINGS"),
        ("", None),
    ],
)
def test_amendment_type_is_normalised_like_the_xml_path(
    tmp_path: Path, con: duckdb.DuckDBPyConnection, raw: str, expected: str | None
) -> None:
    """§8.2 — RESTATEMENT replaces, NEW HOLDINGS appends. Spelling must not
    decide which."""
    directory = make_dataset_dir(
        tmp_path, slug=f"a{abs(hash(raw))}", coverpage=[_coverpage(AMENDMENTTYPE=raw)]
    )
    ingest(con, directory)
    assert con.execute("SELECT amendment_type FROM staging.filing").fetchone()[0] == expected


def test_short_cik_is_zero_padded_to_ten(tmp_path: Path, con: duckdb.DuckDBPyConnection) -> None:
    ingest(con, make_dataset_dir(tmp_path, submission=[_submission(CIK="1067983")]))
    assert con.execute("SELECT cik FROM staging.filing").fetchone()[0] == "0001067983"


def test_source_url_points_back_at_the_zip(tmp_path: Path, con: duckdb.DuckDBPyConnection) -> None:
    ingest(con, make_dataset_dir(tmp_path, slug="2099q1"))
    src, info = con.execute("SELECT source_url, infotable_url FROM staging.filing").fetchone()
    assert src.endswith("2099q1_form13f.zip")
    assert info.endswith("2099q1_form13f.zip#INFOTABLE.tsv")


# ---------------------------------------------------------------------------
# Holdings — Layer 1 is verbatim
# ---------------------------------------------------------------------------


def test_row_num_is_generated_from_infotable_sk_order(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """INFOTABLE_SK is a global surrogate key, not a line number, and the rows
    are not necessarily in order in the file."""
    directory = make_dataset_dir(
        tmp_path,
        summarypage=[_summarypage(TABLEENTRYTOTAL="3", TABLEVALUETOTAL="6")],
        infotable=[
            _infotable(900300, NAMEOFISSUER="THIRD", VALUE="3", SSHPRNAMT="3"),
            _infotable(900100, NAMEOFISSUER="FIRST", VALUE="1", SSHPRNAMT="1"),
            _infotable(900200, NAMEOFISSUER="SECOND", VALUE="2", SSHPRNAMT="2"),
        ],
    )
    ingest(con, directory)
    assert con.execute(
        "SELECT row_num, name_of_issuer FROM staging.holding ORDER BY row_num"
    ).fetchall() == [(1, "FIRST"), (2, "SECOND"), (3, "THIRD")]


def test_values_are_staged_verbatim_with_no_unit_correction(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """§8.1 — a filing that still reports thousands must reach Layer 2 as filed.
    Correcting it here would destroy the evidence Layer 2 needs to detect it."""
    directory = make_dataset_dir(
        tmp_path,
        summarypage=[_summarypage(TABLEENTRYTOTAL="1", TABLEVALUETOTAL="4321")],
        infotable=[_infotable(1, VALUE="4321", SSHPRNAMT="1000000")],
    )
    ingest(con, directory)
    # Implied price of $0.0043/share: obviously thousands. Still stored as filed.
    assert con.execute("SELECT value_raw, ssh_prnamt FROM staging.holding").fetchone() == (
        4321,
        1000000,
    )


def test_option_rows_are_kept(tmp_path: Path, con: duckdb.DuckDBPyConnection) -> None:
    """§8.4 — options are segregated in Layer 2, never dropped in Layer 1."""
    directory = make_dataset_dir(
        tmp_path,
        summarypage=[_summarypage(TABLEENTRYTOTAL="2", TABLEVALUETOTAL="2000")],
        infotable=[
            _infotable(1),
            _infotable(2, PUTCALL="Put", VALUE="1000"),
        ],
    )
    ingest(con, directory)
    assert con.execute(
        "SELECT count(*) FROM staging.holding WHERE put_call IS NOT NULL"
    ).fetchone() == (1,)


def test_duplicate_cusips_across_sub_advisers_stay_separate_rows(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """(accession, cusip) is deliberately not unique — Berkshire files the same
    security once per discretion/other-manager combination."""
    directory = make_dataset_dir(
        tmp_path,
        summarypage=[_summarypage(TABLEENTRYTOTAL="3", TABLEVALUETOTAL="3000")],
        infotable=[
            _infotable(1, OTHERMANAGER="4"),
            _infotable(2, OTHERMANAGER="2,4,11"),
            _infotable(3, OTHERMANAGER="4,5"),
        ],
    )
    ingest(con, directory)
    rows = con.execute(
        "SELECT row_num, cusip, other_manager FROM staging.holding ORDER BY row_num"
    ).fetchall()
    assert rows == [(1, "037833100", "4"), (2, "037833100", "2,4,11"), (3, "037833100", "4,5")]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("037833100", "037833100"),
        ("37833100", "037833100"),  # a lost leading zero, left-padded
        ("037833-100", "037833100"),
        ("h1467j104", "H1467J104"),
        ("", None),
    ],
)
def test_cusip_normalisation_matches_coerce_to_cusip(
    tmp_path: Path, con: duckdb.DuckDBPyConnection, raw: str, expected: str | None
) -> None:
    directory = make_dataset_dir(
        tmp_path, slug=f"c{abs(hash(raw))}", infotable=[_infotable(1, CUSIP=raw)]
    )
    ingest(con, directory)
    assert con.execute("SELECT cusip FROM staging.holding").fetchone()[0] == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("Put", "Put"), ("PUT", "Put"), ("call", "Call"), ("C", "Call"), ("", None), ("x", None)],
)
def test_put_call_normalisation_matches_the_xml_path(
    tmp_path: Path, con: duckdb.DuckDBPyConnection, raw: str, expected: str | None
) -> None:
    directory = make_dataset_dir(
        tmp_path, slug=f"p{abs(hash(raw))}", infotable=[_infotable(1, PUTCALL=raw)]
    )
    ingest(con, directory)
    assert con.execute("SELECT put_call FROM staging.holding").fetchone()[0] == expected


def test_numeric_noise_is_tolerated_like_coerce_to_int(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    directory = make_dataset_dir(
        tmp_path, infotable=[_infotable(1, VALUE="1,234", SSHPRNAMT="100.00")]
    )
    ingest(con, directory)
    assert con.execute("SELECT value_raw, ssh_prnamt FROM staging.holding").fetchone() == (
        1234,
        100,
    )


def test_notice_filings_stage_with_no_holdings(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """§8.8 — a 13F-NT has no positions at all. It still gets a filing row so
    coverage statistics can tell "filed a notice" from "did not file"."""
    directory = make_dataset_dir(
        tmp_path,
        submission=[_submission(SUBMISSIONTYPE="13F-NT")],
        coverpage=[_coverpage(REPORTTYPE="13F NOTICE")],
        summarypage=[],
        infotable=[],
    )
    ingest(con, directory)
    assert con.execute("SELECT submission_type FROM staging.filing").fetchone() == ("13F-NT",)
    assert con.execute("SELECT count(*) FROM staging.holding").fetchone() == (0,)
    warnings = con.execute("SELECT warnings FROM staging.filing_check").fetchone()[0]
    assert "notice_filing: 13F-NT carries no holdings" in warnings


# ---------------------------------------------------------------------------
# Other managers
# ---------------------------------------------------------------------------


def test_othermanager2_is_the_summary_list_that_infotable_references(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    directory = make_dataset_dir(
        tmp_path,
        othermanager2=[
            {
                "ACCESSION_NUMBER": ACC,
                "SEQUENCENUMBER": "2",
                "CIK": "1067983",
                "FORM13FFILENUMBER": "28-5678",
                "NAME": "Sub Adviser Two",
            },
            {
                "ACCESSION_NUMBER": ACC,
                "SEQUENCENUMBER": "1",
                "FORM13FFILENUMBER": "28-2226",
                "NAME": "Sub Adviser One",
            },
        ],
    )
    ingest(con, directory)
    assert con.execute(
        "SELECT origin, sequence_number, name, form_13f_file_number, cik "
        "FROM staging.other_manager ORDER BY sequence_number"
    ).fetchall() == [
        ("summary", 1, "Sub Adviser One", "28-2226", ""),
        ("summary", 2, "Sub Adviser Two", "28-5678", "0001067983"),
    ]


def test_othermanager_is_the_separate_cover_page_list(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """The cover-page list filed under Instruction 5 is numbered independently of
    the summary-page list; conflating them would misattribute holdings."""
    directory = make_dataset_dir(
        tmp_path,
        coverpage=[_coverpage(PROVIDEINFOFORINSTRUCTION5="Y")],
        othermanager=[
            {"ACCESSION_NUMBER": ACC, "OTHERMANAGER_SK": "77", "NAME": "Affiliate B"},
            {"ACCESSION_NUMBER": ACC, "OTHERMANAGER_SK": "12", "NAME": "Affiliate A"},
        ],
        othermanager2=[{"ACCESSION_NUMBER": ACC, "SEQUENCENUMBER": "1", "NAME": "Sub Adviser One"}],
    )
    ingest(con, directory)
    assert con.execute(
        "SELECT origin, sequence_number, name FROM staging.other_manager "
        "ORDER BY origin, sequence_number"
    ).fetchall() == [
        # Ordinal, not filer-supplied: the cover-page list carries no sequence
        # number and staging.other_manager makes the column NOT NULL.
        ("cover", 1, "Affiliate A"),
        ("cover", 2, "Affiliate B"),
        ("summary", 1, "Sub Adviser One"),
    ]


def test_repeated_sequence_numbers_with_distinct_names_are_all_kept(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """Observed in 01mar2026-31may2026: one filer reuses a sequence number across
    differently-named managers. Dropping either would lose an affiliate."""
    directory = make_dataset_dir(
        tmp_path,
        othermanager2=[
            {"ACCESSION_NUMBER": ACC, "SEQUENCENUMBER": "1", "NAME": "Allspring Funds Mgmt"},
            {"ACCESSION_NUMBER": ACC, "SEQUENCENUMBER": "1", "NAME": "Allspring for MSSB"},
        ],
    )
    ingest(con, directory)
    assert con.execute("SELECT count(*) FROM staging.other_manager").fetchone() == (2,)


# ---------------------------------------------------------------------------
# Checksums
# ---------------------------------------------------------------------------


def test_filing_check_agrees_with_a_clean_filing(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    directory = make_dataset_dir(
        tmp_path,
        summarypage=[_summarypage(TABLEENTRYTOTAL="2", TABLEVALUETOTAL="3000")],
        infotable=[_infotable(1, VALUE="1000"), _infotable(2, VALUE="2000")],
    )
    ingest(con, directory)
    assert con.execute(
        "SELECT rows_parsed, entry_total_declared, entry_total_matches, "
        "value_sum_parsed, value_total_declared, value_total_matches, warnings "
        "FROM staging.filing_check"
    ).fetchone() == (2, 2, True, 3000, 3000, True, [])


def test_filing_check_flags_a_row_count_disagreement(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    directory = make_dataset_dir(tmp_path, summarypage=[_summarypage(TABLEENTRYTOTAL="7")])
    ingest(con, directory)
    assert con.execute(
        "SELECT rows_parsed, entry_total_declared, entry_total_matches FROM staging.filing_check"
    ).fetchone() == (1, 7, False)


def test_value_total_tolerates_rounding_but_not_a_unit_error(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """The same 0.1% band FilingCheck applies: filers round the declared total,
    and a flag that fires on clean filings gets ignored."""
    rounded = make_dataset_dir(
        tmp_path,
        slug="rounded",
        summarypage=[_summarypage(TABLEVALUETOTAL="1000500")],
        infotable=[_infotable(1, VALUE="1000000")],
    )
    verdict = "SELECT value_total_matches FROM staging.filing_check"
    ingest(con, rounded)
    assert con.execute(verdict).fetchone()[0] is True

    con.execute("DELETE FROM staging.filing_check")
    con.execute("DELETE FROM staging.holding")
    con.execute("DELETE FROM staging.filing")
    thousands = make_dataset_dir(
        tmp_path,
        slug="thousands",
        summarypage=[_summarypage(TABLEVALUETOTAL="1000")],
        infotable=[_infotable(1, VALUE="1000000")],
    )
    ingest(con, thousands)
    assert con.execute(verdict).fetchone()[0] is False


def test_missing_declared_totals_produce_null_not_false(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    directory = make_dataset_dir(tmp_path, summarypage=[])
    ingest(con, directory)
    assert con.execute(
        "SELECT entry_total_matches, value_total_matches FROM staging.filing_check"
    ).fetchone() == (None, None)


def test_check_warnings_appear_in_the_same_order_as_check_filing(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    directory = make_dataset_dir(
        tmp_path,
        submission=[_submission(PERIODOFREPORT="")],
        coverpage=[_coverpage(REPORTCALENDARORQUARTER="")],
        summarypage=[_summarypage(ISCONFIDENTIALOMITTED="Y", TABLEENTRYTOTAL="2")],
        infotable=[
            _infotable(1, CUSIP="NOTACUSIP1234", SSHPRNAMT=""),
            _infotable(2, PUTCALL="Put"),
        ],
    )
    ingest(con, directory)
    assert con.execute("SELECT warnings FROM staging.filing_check").fetchone()[0] == [
        "confidential_treatment: positions withheld from this filing",
        "missing_period_of_report",
        "malformed_cusip: 1 row(s)",
        "missing_quantity: 1 row(s)",
        "option_rows: 1",
    ]


def test_holdings_report_with_no_infotable_rows_is_flagged(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """A 13F-HR whose positions are absent from the dataset is a coverage hole,
    not an empty portfolio."""
    directory = make_dataset_dir(tmp_path, infotable=[])
    ingest(con, directory)
    warnings = con.execute("SELECT warnings FROM staging.filing_check").fetchone()[0]
    assert any(w.startswith("bulk_no_infotable_rows") for w in warnings)


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_reingesting_a_quarter_replaces_rather_than_duplicates(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    directory = make_dataset_dir(
        tmp_path,
        summarypage=[_summarypage(TABLEENTRYTOTAL="2", TABLEVALUETOTAL="3000")],
        infotable=[_infotable(1, VALUE="1000"), _infotable(2, VALUE="2000")],
        othermanager2=[{"ACCESSION_NUMBER": ACC, "SEQUENCENUMBER": "1", "NAME": "Sub One"}],
    )
    first = ingest(con, directory)
    second = ingest(con, directory)

    assert (first.filings, first.holdings, first.other_managers) == (1, 2, 1)
    assert (second.filings, second.holdings, second.other_managers) == (1, 2, 1)
    assert con.execute(
        "SELECT (SELECT count(*) FROM staging.filing), (SELECT count(*) FROM staging.holding), "
        "(SELECT count(*) FROM staging.other_manager), "
        "(SELECT count(*) FROM staging.filing_check)"
    ).fetchone() == (1, 2, 1, 1)


def test_reingest_drops_rows_the_sec_removed_upstream(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """A restated filing loses positions. Replace-by-accession must not leave the
    old ones behind, or the portfolio silently gains holdings."""
    directory = make_dataset_dir(
        tmp_path,
        summarypage=[_summarypage(TABLEENTRYTOTAL="3", TABLEVALUETOTAL="6000")],
        infotable=[_infotable(i, VALUE=str(1000 * i)) for i in (1, 2, 3)],
    )
    ingest(con, directory)
    assert con.execute("SELECT count(*) FROM staging.holding").fetchone() == (3,)

    write_tsv(directory / "INFOTABLE.tsv", "INFOTABLE", [_infotable(1, VALUE="1000")])
    ingest(con, directory)
    assert con.execute(
        "SELECT row_num, value_raw FROM staging.holding ORDER BY row_num"
    ).fetchall() == [(1, 1000)]


def test_only_missing_leaves_already_staged_accessions_alone(
    tmp_path: Path, con: duckdb.DuckDBPyConnection
) -> None:
    """The live path owns the current quarter; a backfill should fill gaps, not
    overwrite fresher rows."""
    other = "0009999999-26-000002"
    directory = make_dataset_dir(
        tmp_path,
        submission=[_submission(), _submission(ACCESSION_NUMBER=other)],
        coverpage=[_coverpage(), _coverpage(ACCESSION_NUMBER=other)],
        summarypage=[_summarypage(), _summarypage(ACCESSION_NUMBER=other)],
        signature=[_signature(), _signature(ACCESSION_NUMBER=other)],
        infotable=[_infotable(1), _infotable(2, ACCESSION_NUMBER=other)],
    )
    ingest(con, directory)
    con.execute("UPDATE staging.filing SET source_url = 'live' WHERE accession = ?", [ACC])
    con.execute("DELETE FROM staging.filing WHERE accession = ?", [other])

    result = ingest(con, directory, only_missing=True)
    assert result.skipped_existing == 1
    assert result.accessions == 2
    assert con.execute(
        "SELECT source_url FROM staging.filing WHERE accession = ?", [ACC]
    ).fetchone() == ("live",)
    assert con.execute(
        "SELECT count(*) FROM staging.filing WHERE accession = ?", [other]
    ).fetchone() == (1,)


def test_ingest_is_logged(tmp_path: Path, con: duckdb.DuckDBPyConnection) -> None:
    ingest(con, make_dataset_dir(tmp_path, slug="2099q1"))
    row = con.execute("SELECT accession, stage, status, source_url FROM meta.ingest_log").fetchone()
    assert row[0] == "2099q1"
    assert row[1:3] == ("bulk_stage", "ok")
    assert row[3].endswith("2099q1_form13f.zip")


# ---------------------------------------------------------------------------
# Interchangeability with the live path
# ---------------------------------------------------------------------------

BRK_ACC = "0001193125-26-352200"
BRK_FILED = date(2026, 8, 14)


@pytest.fixture(scope="module")
def berkshire() -> ParsedFiling:
    filing = parse_primary_doc(
        (FIXTURES / "berkshire_2026q2_primary_doc.xml").read_bytes(), accession=BRK_ACC
    )
    holdings = parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())
    return ParsedFiling(filing=filing, holdings=holdings)


def _dataset_from_parsed(tmp_path: Path, parsed: ParsedFiling) -> Path:
    """Re-encode a parsed filing as the bulk dataset would publish it."""
    f = parsed.filing
    yn = {True: "Y", False: "N", None: ""}
    return make_dataset_dir(
        tmp_path,
        slug="brk",
        submission=[
            {
                "ACCESSION_NUMBER": f.accession,
                "FILING_DATE": sec_date(BRK_FILED),
                "SUBMISSIONTYPE": f.submission_type,
                "CIK": f.cik,
                "PERIODOFREPORT": sec_date(f.period_of_report),
            }
        ],
        coverpage=[
            {
                "ACCESSION_NUMBER": f.accession,
                "REPORTCALENDARORQUARTER": sec_date(f.period_of_report),
                "ISAMENDMENT": yn[f.is_amendment],
                "AMENDMENTNO": f.amendment_no,
                "AMENDMENTTYPE": f.amendment_type,
                "FILINGMANAGER_NAME": f.filing_manager_name,
                "FILINGMANAGER_STREET1": f.street1,
                "FILINGMANAGER_STREET2": f.street2,
                "FILINGMANAGER_CITY": f.city,
                "FILINGMANAGER_STATEORCOUNTRY": f.state_or_country,
                "FILINGMANAGER_ZIPCODE": f.zip_code,
                "REPORTTYPE": f.report_type,
                "FORM13FFILENUMBER": f.form_13f_file_number,
                "CRDNUMBER": f.crd_number,
                "SECFILENUMBER": f.sec_file_number,
                "PROVIDEINFOFORINSTRUCTION5": yn[f.provide_info_for_instruction5],
            }
        ],
        summarypage=[
            {
                "ACCESSION_NUMBER": f.accession,
                "OTHERINCLUDEDMANAGERSCOUNT": f.other_included_managers_count,
                "TABLEENTRYTOTAL": f.table_entry_total,
                "TABLEVALUETOTAL": f.table_value_total,
                "ISCONFIDENTIALOMITTED": yn[f.is_confidential_omitted],
            }
        ],
        signature=[
            {
                "ACCESSION_NUMBER": f.accession,
                "NAME": f.signature_name,
                "TITLE": f.signature_title,
                "PHONE": f.signature_phone,
                "SIGNATURE": f.signature_name,
                "CITY": f.signature_city,
                "STATEORCOUNTRY": f.signature_state,
                "SIGNATUREDATE": sec_date(f.signature_date),
            }
        ],
        othermanager2=[
            {
                "ACCESSION_NUMBER": f.accession,
                "SEQUENCENUMBER": om.sequence_number,
                "CIK": om.cik,
                "FORM13FFILENUMBER": om.form_13f_file_number,
                "NAME": om.name,
            }
            for om in f.other_managers
            if om.origin == "summary"
        ],
        infotable=[
            {
                "ACCESSION_NUMBER": f.accession,
                "INFOTABLE_SK": str(500_000 + h.row_num),
                "NAMEOFISSUER": h.name_of_issuer,
                "TITLEOFCLASS": h.title_of_class,
                "CUSIP": h.cusip,
                "FIGI": h.figi,
                "VALUE": h.value_raw,
                "SSHPRNAMT": h.ssh_prnamt,
                "SSHPRNAMTTYPE": h.ssh_prnamt_type,
                "PUTCALL": h.put_call,
                "INVESTMENTDISCRETION": h.investment_discretion,
                "OTHERMANAGER": h.other_manager,
                "VOTING_AUTH_SOLE": h.voting_sole,
                "VOTING_AUTH_SHARED": h.voting_shared,
                "VOTING_AUTH_NONE": h.voting_none,
            }
            for h in parsed.holdings
        ],
    )


def test_bulk_and_live_paths_stage_identical_rows(tmp_path: Path, berkshire: ParsedFiling) -> None:
    """The interchangeability guarantee, on a real 13F.

    Same filing, two ingest paths, one Layer 1 shape. Everything except the
    provenance columns must match exactly — including the generated `row_num`,
    the empty-string CIK the XML path writes for an other-manager with none, and
    the checksum verdict.
    """
    bulk_con = connect_memory()
    live_con = connect_memory()
    try:
        ingest_dataset(bulk_con, open_extracted(_dataset_from_parsed(tmp_path, berkshire)))
        stage_filing(live_con, berkshire, source_url="live", filed_at=BRK_FILED)

        filing_cols = [
            r[0]
            for r in bulk_con.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'staging' AND table_name = 'filing' "
                "ORDER BY ordinal_position"
            ).fetchall()
            if r[0] not in {"source_url", "infotable_url", "ingested_at"}
        ]
        select = ", ".join(filing_cols)
        assert bulk_con.execute(f"SELECT {select} FROM staging.filing").fetchone() == (
            live_con.execute(f"SELECT {select} FROM staging.filing").fetchone()
        )

        holding_cols = (
            "row_num, name_of_issuer, title_of_class, cusip, figi, value_raw, ssh_prnamt, "
            "ssh_prnamt_type, put_call, investment_discretion, other_manager, "
            "voting_sole, voting_shared, voting_none"
        )
        bulk_rows = bulk_con.execute(
            f"SELECT {holding_cols} FROM staging.holding ORDER BY row_num"
        ).fetchall()
        live_rows = live_con.execute(
            f"SELECT {holding_cols} FROM staging.holding ORDER BY row_num"
        ).fetchall()
        assert len(bulk_rows) == 89
        assert bulk_rows == live_rows

        om = "origin, sequence_number, name, form_13f_file_number, cik"
        assert (
            bulk_con.execute(
                f"SELECT {om} FROM staging.other_manager ORDER BY origin, sequence_number"
            ).fetchall()
            == live_con.execute(
                f"SELECT {om} FROM staging.other_manager ORDER BY origin, sequence_number"
            ).fetchall()
        )

        check = (
            "rows_parsed, entry_total_declared, entry_total_matches, value_sum_parsed, "
            "value_total_declared, value_total_matches, warnings"
        )
        assert bulk_con.execute(f"SELECT {check} FROM staging.filing_check").fetchone() == (
            live_con.execute(f"SELECT {check} FROM staging.filing_check").fetchone()
        )
    finally:
        bulk_con.close()
        live_con.close()


# ---------------------------------------------------------------------------
# Network — opt in with FILINGSCOPE_RUN_NETWORK_TESTS=1
# ---------------------------------------------------------------------------


@pytest.mark.network
@pytest.mark.skipif(
    os.environ.get("FILINGSCOPE_RUN_NETWORK_TESTS") != "1",
    reason="hits sec.gov; set FILINGSCOPE_RUN_NETWORK_TESTS=1 (or run -m network) to enable",
)
def test_network_real_dataset_matches_the_known_good_berkshire_filing() -> None:
    """End to end against the published ZIP.

    Berkshire's 2026Q1 filing (0001193125-26-226661) is independently known-good
    from the live XML parser: 90 rows summing to exactly the $263,095,703,570 it
    declares. If the bulk path disagrees, one of the two is wrong.

    Cheap on a warm machine — the ZIP is served from the Layer 0 archive.
    """
    from filingscope.sources.bulk_13f import discover_datasets, download_dataset
    from filingscope.sources.sec_client import SecClient

    acc = "0001193125-26-226661"
    with SecClient() as client:
        published = discover_datasets(client)
        assert published, "landing page yielded no datasets"
        # The documented {YYYY}q{N} pattern no longer covers recent quarters.
        assert "2026q1" not in {d.slug for d in published}

        hits = datasets_for_period(published, date(2026, 3, 31), lag_days=60)
        assert [d.slug for d in hits] == ["01mar2026-31may2026"]

        extracted = download_dataset(client, hits[0])

    con = connect_memory()
    try:
        result = ingest_dataset(con, extracted)
        assert result.filings > 10_000
        assert result.holdings > 3_000_000

        assert con.execute(
            "SELECT cik, period_of_report, table_entry_total, table_value_total "
            "FROM staging.filing WHERE accession = ?",
            [acc],
        ).fetchone() == ("0001067983", date(2026, 3, 31), 90, 263_095_703_570)

        assert con.execute(
            "SELECT count(*), sum(value_raw) FROM staging.holding WHERE accession = ?", [acc]
        ).fetchone() == (90, 263_095_703_570)

        assert con.execute(
            "SELECT entry_total_matches, value_total_matches, warnings "
            "FROM staging.filing_check WHERE accession = ?",
            [acc],
        ).fetchone() == (True, True, [])
    finally:
        con.close()
