"""Parser tests against a real filing plus synthetic edge cases.

The Berkshire Q2 2026 filing is a good baseline case: it is publicly
cross-checked, it declares both checksums, it has 14 affiliated managers, and it
reports the same CUSIP on several rows.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from filingscope.parse.infotable import looks_like_infotable, parse_infotable
from filingscope.parse.models import Filing, Holding
from filingscope.parse.primary_doc import parse_primary_doc

FIXTURES = Path(__file__).parent / "fixtures"
ACC = "0001193125-26-352200"


@pytest.fixture(scope="module")
def berkshire_filing() -> Filing:
    data = (FIXTURES / "berkshire_2026q2_primary_doc.xml").read_bytes()
    return parse_primary_doc(data, accession=ACC)


@pytest.fixture(scope="module")
def berkshire_holdings() -> tuple[Holding, ...]:
    return parse_infotable((FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes())


# --- cover page -----------------------------------------------------------


def test_cover_page_fields(berkshire_filing: Filing) -> None:
    f = berkshire_filing
    assert f.accession == ACC
    assert f.cik == "0001067983"
    assert f.filing_manager_name == "Berkshire Hathaway Inc"
    assert f.submission_type == "13F-HR"
    assert f.report_type == "13F HOLDINGS REPORT"
    assert f.period_of_report == date(2026, 6, 30)
    assert f.form_13f_file_number == "028-04545"
    assert f.has_holdings is True
    assert f.is_notice is False


def test_address_parsed_across_namespaces(berkshire_filing: Filing) -> None:
    """The address block sits in a different namespace to its parent."""
    assert berkshire_filing.street1 == "3555 Farnam Street"
    assert berkshire_filing.city == "Omaha"
    assert berkshire_filing.state_or_country == "NE"
    assert berkshire_filing.zip_code == "68131"


def test_signature_block(berkshire_filing: Filing) -> None:
    f = berkshire_filing
    assert f.signature_name == "Marc D. Hamburg"
    assert f.signature_title == "Senior Vice President"
    assert f.signature_date == date(2026, 8, 14)


def test_summary_page_checksums(berkshire_filing: Filing) -> None:
    assert berkshire_filing.table_entry_total == 89
    assert berkshire_filing.table_value_total == 299_253_556_246
    assert berkshire_filing.is_confidential_omitted is False
    assert berkshire_filing.other_included_managers_count == 14


def test_other_managers_match_declared_count(berkshire_filing: Filing) -> None:
    managers = berkshire_filing.other_managers
    assert len(managers) == berkshire_filing.other_included_managers_count
    assert all(m.origin == "summary" for m in managers)
    assert managers[0].sequence_number == 1
    assert managers[0].name == "Berkshire Hathaway Homestate Insurance Co."
    assert managers[0].form_13f_file_number == "28-2226"
    # Sequence numbers must be dense and ordered: infotable rows reference them.
    assert [m.sequence_number for m in managers] == list(range(1, 15))


def test_ampersand_entity_decoded(berkshire_filing: Filing) -> None:
    names = [m.name for m in berkshire_filing.other_managers]
    assert "National Fire & Marine Insurance Co" in names


# --- information table ----------------------------------------------------


def test_row_count_matches_declared_total(
    berkshire_filing: Filing, berkshire_holdings: tuple[Holding, ...]
) -> None:
    assert len(berkshire_holdings) == berkshire_filing.table_entry_total


def test_value_sum_matches_declared_total(
    berkshire_filing: Filing, berkshire_holdings: tuple[Holding, ...]
) -> None:
    total = sum(h.value_raw or 0 for h in berkshire_holdings)
    assert total == berkshire_filing.table_value_total


def test_holding_fields(berkshire_holdings: tuple[Holding, ...]) -> None:
    first = berkshire_holdings[0]
    assert first.row_num == 1
    assert first.name_of_issuer == "ALLY FINL INC"
    assert first.title_of_class == "COM"
    assert first.cusip == "02005N100"
    assert first.ssh_prnamt_type == "SH"
    assert first.investment_discretion == "DFND"
    assert first.voting_sole == 12_561_737


def test_same_cusip_appears_on_multiple_rows(berkshire_holdings: tuple[Holding, ...]) -> None:
    """(accession, cusip) is not a key — sub-advisers each get their own row."""
    ally = [h for h in berkshire_holdings if h.cusip == "02005N100"]
    assert len(ally) > 1
    assert len({h.row_num for h in ally}) == len(ally)
    assert len({h.cusip for h in berkshire_holdings}) < len(berkshire_holdings)


def test_other_manager_sequences_parsed(berkshire_holdings: tuple[Holding, ...]) -> None:
    row = next(h for h in berkshire_holdings if h.other_manager == "2,4,11")
    assert row.other_manager_sequences == (2, 4, 11)


def test_no_option_rows_in_this_filing(berkshire_holdings: tuple[Holding, ...]) -> None:
    assert not any(h.is_option for h in berkshire_holdings)


def test_structural_identification(berkshire_holdings: tuple[Holding, ...]) -> None:
    """The info table is found by shape, because its filename is not dependable."""
    info = (FIXTURES / "berkshire_2026q2_infotable.xml").read_bytes()
    primary = (FIXTURES / "berkshire_2026q2_primary_doc.xml").read_bytes()
    assert looks_like_infotable(info) is True
    assert looks_like_infotable(primary) is False
    assert looks_like_infotable(b"not xml at all") is False


# --- synthetic edge cases -------------------------------------------------


def _infotable(*rows: str) -> bytes:
    body = "".join(rows)
    return (
        '<?xml version="1.0"?>'
        '<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/'
        f'informationtable">{body}</informationTable>'
    ).encode()


ROW = """
<infoTable>
  <nameOfIssuer>{issuer}</nameOfIssuer>
  <titleOfClass>COM</titleOfClass>
  <cusip>{cusip}</cusip>
  <value>{value}</value>
  <shrsOrPrnAmt><sshPrnamt>{shares}</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
  {put_call}
  <investmentDiscretion>SOLE</investmentDiscretion>
  <votingAuthority><Sole>{shares}</Sole><Shared>0</Shared><None>0</None></votingAuthority>
</infoTable>
"""


def _row(issuer="ACME CORP", cusip="037833100", value=1000, shares=100, put_call="") -> str:
    tag = f"<putCall>{put_call}</putCall>" if put_call else ""
    return ROW.format(issuer=issuer, cusip=cusip, value=value, shares=shares, put_call=tag)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("Put", "Put"), ("PUT", "Put"), ("put", "Put"), ("P", "Put"), ("Call", "Call"), ("C", "Call")],
)
def test_put_call_normalised(raw: str, expected: str) -> None:
    """Casing variants must not lose the flag: it drives option segregation (§8.4)
    and is a Tier A risk-taker signal (§13.2)."""
    holdings = parse_infotable(_infotable(_row(put_call=raw)))
    assert holdings[0].put_call == expected
    assert holdings[0].is_option is True


def test_absent_put_call_is_not_an_option() -> None:
    holdings = parse_infotable(_infotable(_row()))
    assert holdings[0].put_call is None
    assert holdings[0].is_option is False


def test_lowercase_voting_authority_elements() -> None:
    """Some filing agents emit <sole> rather than the schema's <Sole>."""
    xml = _infotable(
        """
        <infoTable>
          <nameOfIssuer>ACME</nameOfIssuer><cusip>037833100</cusip><value>10</value>
          <shrsOrPrnAmt><sshPrnamt>5</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
          <votingAuthority><sole>5</sole><shared>0</shared><none>0</none></votingAuthority>
        </infoTable>
        """
    )
    assert parse_infotable(xml)[0].voting_sole == 5


def test_row_numbers_are_sequential() -> None:
    holdings = parse_infotable(_infotable(_row(), _row(), _row()))
    assert [h.row_num for h in holdings] == [1, 2, 3]


def test_empty_information_table() -> None:
    assert parse_infotable(_infotable()) == ()


def test_malformed_xml_recovers_what_it_can() -> None:
    """EDGAR accepts filings with stray markup; dropping the whole filing is worse
    than parsing the rows that survive."""
    broken = _infotable(_row(), _row()).replace(b"</informationTable>", b"")
    assert len(parse_infotable(broken)) == 2


# --- 13F-NT and amendments ------------------------------------------------


def _primary(submission_type: str, extra_cover: str = "", summary: str = "") -> bytes:
    return f"""<?xml version="1.0"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/thirteenffiler">
  <headerData>
    <submissionType>{submission_type}</submissionType>
    <filerInfo>
      <filer><credentials><cik>0000012345</cik></credentials></filer>
      <periodOfReport>03-31-2026</periodOfReport>
    </filerInfo>
  </headerData>
  <formData>
    <coverPage>
      <reportCalendarOrQuarter>03-31-2026</reportCalendarOrQuarter>
      <filingManager><name>Test Manager LP</name></filingManager>
      {extra_cover}
    </coverPage>
    <summaryPage>{summary}</summaryPage>
  </formData>
</edgarSubmission>""".encode()


def test_notice_filing_flagged() -> None:
    f = parse_primary_doc(_primary("13F-NT"), accession="X")
    assert f.is_notice is True
    assert f.has_holdings is False


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("RESTATEMENT", "RESTATEMENT"),
        ("restatement", "RESTATEMENT"),
        ("NEW HOLDINGS", "NEW HOLDINGS"),
        ("NEW  HOLDINGS", "NEW HOLDINGS"),
        ("NEWHOLDINGS", "NEW HOLDINGS"),
        ("NEW_HOLDINGS", "NEW HOLDINGS"),
    ],
)
def test_amendment_type_normalised(declared: str, expected: str) -> None:
    """RESTATEMENT replaces the original; NEW HOLDINGS appends to it. Conflating
    them either drops positions or double-counts them (§8.2)."""
    cover = (
        "<isAmendment>true</isAmendment><amendmentNo>1</amendmentNo>"
        f"<amendmentInfo><amendmentType>{declared}</amendmentType></amendmentInfo>"
    )
    f = parse_primary_doc(_primary("13F-HR/A", cover), accession="X")
    assert f.is_amendment is True
    assert f.amendment_no == 1
    assert f.amendment_type == expected


def test_amendment_type_read_from_cover_page_variant() -> None:
    """Older schema versions put amendmentType directly on the cover page."""
    cover = "<isAmendment>true</isAmendment><amendmentType>RESTATEMENT</amendmentType>"
    f = parse_primary_doc(_primary("13F-HR/A", cover), accession="X")
    assert f.amendment_type == "RESTATEMENT"


def test_confidential_treatment_flag() -> None:
    f = parse_primary_doc(
        _primary("13F-HR", summary="<isConfidentialOmitted>true</isConfidentialOmitted>"),
        accession="X",
    )
    assert f.is_confidential_omitted is True


def test_cik_zero_padded_from_any_form() -> None:
    f = parse_primary_doc(_primary("13F-HR"), accession="X")
    assert f.cik == "0000012345"
    assert parse_primary_doc(_primary("13F-HR"), accession="X", cik="1067983").cik == "0001067983"


def test_period_falls_back_to_header_when_cover_page_lacks_it() -> None:
    xml = _primary("13F-HR").replace(
        b"<reportCalendarOrQuarter>03-31-2026</reportCalendarOrQuarter>", b""
    )
    assert parse_primary_doc(xml, accession="X").period_of_report == date(2026, 3, 31)


def test_empty_element_does_not_shadow_nested_manager() -> None:
    """lxml elements with no children are falsy; `child(...) or wrapper` would
    silently select the wrapper and misattribute the manager."""
    summary = """
      <otherManagers2Info>
        <otherManager2>
          <sequenceNumber>1</sequenceNumber>
          <otherManager><name>Sub Adviser LLC</name></otherManager>
        </otherManager2>
      </otherManagers2Info>
    """
    f = parse_primary_doc(_primary("13F-HR", summary=summary), accession="X")
    assert len(f.other_managers) == 1
    assert f.other_managers[0].name == "Sub Adviser LLC"
    assert f.other_managers[0].sequence_number == 1
