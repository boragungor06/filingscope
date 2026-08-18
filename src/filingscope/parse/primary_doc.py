"""Parse `primary_doc.xml` — the 13F cover page and summary page."""

from __future__ import annotations

from lxml import etree

from filingscope.parse.coerce import to_bool, to_date, to_int, to_str, to_upper
from filingscope.parse.models import Filing, OtherManager
from filingscope.parse.xmlutil import child, children, descend, find_all, parse_xml, text


def parse_primary_doc(data: bytes, *, accession: str, cik: str | None = None) -> Filing:
    root = parse_xml(data)

    header = child(root, "headerData")
    form_data = child(root, "formData")
    cover = child(form_data, "coverPage")
    summary = child(form_data, "summaryPage")
    signature = child(form_data, "signatureBlock")
    filer_info = descend(header, "filerInfo")

    resolved_cik = cik or text(descend(filer_info, "filer", "credentials"), "cik")

    address = descend(cover, "filingManager", "address")

    # The cover page carries reportCalendarOrQuarter; the header carries
    # periodOfReport. They agree in well-formed filings, but only one is present
    # in some older ones, so accept either.
    period = to_date(text(cover, "reportCalendarOrQuarter")) or to_date(
        text(filer_info, "periodOfReport")
    )

    amendment_info = child(cover, "amendmentInfo")

    return Filing(
        accession=accession,
        cik=_pad_cik(resolved_cik),
        submission_type=to_upper(text(header, "submissionType")),
        report_type=to_upper(text(cover, "reportType")),
        period_of_report=period,
        filing_manager_name=to_str(text(cover, "filingManager", "name")),
        is_amendment=to_bool(text(cover, "isAmendment")),
        amendment_no=to_int(text(cover, "amendmentNo")),
        amendment_type=_amendment_type(cover, amendment_info),
        form_13f_file_number=to_str(text(cover, "form13FFileNumber")),
        crd_number=to_str(text(cover, "crdNumber")),
        sec_file_number=to_str(text(cover, "secFileNumber")),
        provide_info_for_instruction5=to_bool(text(cover, "provideInfoForInstruction5")),
        street1=to_str(text(address, "street1")),
        street2=to_str(text(address, "street2")),
        city=to_str(text(address, "city")),
        state_or_country=to_upper(text(address, "stateOrCountry")),
        zip_code=to_str(text(address, "zipCode")),
        signature_name=to_str(text(signature, "name")),
        signature_title=to_str(text(signature, "title")),
        signature_phone=to_str(text(signature, "phone")),
        signature_city=to_str(text(signature, "city")),
        signature_state=to_upper(text(signature, "stateOrCountry")),
        signature_date=to_date(text(signature, "signatureDate")),
        other_included_managers_count=to_int(text(summary, "otherIncludedManagersCount")),
        table_entry_total=to_int(text(summary, "tableEntryTotal")),
        table_value_total=to_int(text(summary, "tableValueTotal")),
        is_confidential_omitted=to_bool(text(summary, "isConfidentialOmitted")),
        other_managers=_other_managers(cover, summary),
    )


def _amendment_type(
    cover: etree._Element | None, amendment_info: etree._Element | None
) -> str | None:
    """RESTATEMENT replaces the original filing; NEW HOLDINGS appends to it.

    Filers put this in `amendmentInfo/amendmentType` or directly on the cover
    page depending on schema version, so check both. Getting this wrong either
    drops positions or double-counts them (§8.2).
    """
    raw = to_upper(text(amendment_info, "amendmentType")) or to_upper(text(cover, "amendmentType"))
    if raw is None:
        return None
    # Normalise spacing variants: "NEW  HOLDINGS", "NEWHOLDINGS".
    squashed = raw.replace("_", " ").replace("-", " ")
    squashed = " ".join(squashed.split())
    if squashed.replace(" ", "") == "NEWHOLDINGS":
        return "NEW HOLDINGS"
    return squashed


def _other_managers(
    cover: etree._Element | None, summary: etree._Element | None
) -> tuple[OtherManager, ...]:
    """Collect both other-manager lists.

    The summary page's `otherManagers2Info` is the one infotable rows reference
    by sequence number. The cover page's `otherManagersInfo` appears when
    provideInfoForInstruction5 is Y and is a separate list with its own
    numbering — conflating them would misattribute holdings.
    """
    out: list[OtherManager] = []

    summary_info = child(summary, "otherManagers2Info")
    for wrapper in children(summary_info, "otherManager2"):
        seq = to_int(text(wrapper, "sequenceNumber"))
        inner = _unwrap(wrapper, "otherManager")
        out.append(
            OtherManager(
                sequence_number=seq,
                name=to_str(text(inner, "name")),
                form_13f_file_number=to_str(text(inner, "form13FFileNumber")),
                cik=_pad_cik(text(inner, "cik")),
                origin="summary",
            )
        )

    cover_info = child(cover, "otherManagersInfo")
    for wrapper in children(cover_info, "otherManager"):
        inner = _unwrap(wrapper, "otherManager")
        out.append(
            OtherManager(
                sequence_number=to_int(text(wrapper, "sequenceNumber")),
                name=to_str(text(inner, "name")),
                form_13f_file_number=to_str(text(inner, "form13FFileNumber")),
                cik=_pad_cik(text(inner, "cik")),
                origin="cover",
            )
        )

    return tuple(out)


def _unwrap(wrapper: etree._Element, name: str) -> etree._Element:
    """Return the nested `<name>` element, or the wrapper when fields are inline.

    Filing agents disagree about whether the manager's fields sit inside a
    nested element or directly on the wrapper. Note the explicit `is not None`:
    an lxml element with no children is *falsy*, so `child(...) or wrapper`
    silently selects the wrapper whenever the nested element happens to be
    empty — a real misattribution, not just a deprecation warning.
    """
    inner = child(wrapper, name)
    return wrapper if inner is None else inner


def _pad_cik(value: str | None) -> str:
    """CIKs appear zero-padded to 10 in some places and bare in others."""
    cleaned = to_str(value)
    if not cleaned:
        return ""
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    return digits.zfill(10) if digits else ""


def looks_like_primary_doc(data: bytes) -> bool:
    """Cheap structural test used to identify documents inside a filing folder."""
    try:
        root = parse_xml(data)
    except (ValueError, etree.XMLSyntaxError):
        return False
    from filingscope.parse.xmlutil import localname

    return localname(root.tag) == "edgarSubmission" or any(
        True for _ in find_all(root, "coverPage")
    )
