"""Parse the 13F information table — one record per position.

Thirteen columns is the complete universe of what a 13F discloses. Everything
else the product shows is derived or joined from elsewhere.

The document is *not* reliably named `infotable.xml`; filing agents name it
whatever they like (Berkshire's Q2 2026 table is `56757.xml`). Callers identify
it structurally with `looks_like_infotable`.
"""

from __future__ import annotations

from lxml import etree

from filingscope.parse.coerce import to_cusip, to_int, to_str, to_upper
from filingscope.parse.models import Holding
from filingscope.parse.xmlutil import child, find_all, localname, parse_xml, text


def parse_infotable(data: bytes) -> tuple[Holding, ...]:
    root = parse_xml(data)
    return tuple(
        _holding(elem, row_num) for row_num, elem in enumerate(find_all(root, "infoTable"), start=1)
    )


def _holding(elem: etree._Element, row_num: int) -> Holding:
    shares = child(elem, "shrsOrPrnAmt")
    voting = child(elem, "votingAuthority")

    return Holding(
        row_num=row_num,
        name_of_issuer=to_str(text(elem, "nameOfIssuer")),
        title_of_class=to_str(text(elem, "titleOfClass")),
        cusip=to_cusip(text(elem, "cusip")),
        figi=to_upper(text(elem, "figi")),
        value_raw=to_int(text(elem, "value")),
        ssh_prnamt=to_int(text(shares, "sshPrnamt")),
        ssh_prnamt_type=to_upper(text(shares, "sshPrnamtType")),
        put_call=_put_call(text(elem, "putCall")),
        investment_discretion=to_upper(text(elem, "investmentDiscretion")),
        other_manager=to_str(text(elem, "otherManager")),
        # The three voting-authority elements are capitalised in the schema
        # (`Sole`/`Shared`/`None`) but some agents emit them lowercase.
        voting_sole=_voting(voting, "Sole"),
        voting_shared=_voting(voting, "Shared"),
        voting_none=_voting(voting, "None"),
    )


def _voting(voting: etree._Element | None, name: str) -> int | None:
    if voting is None:
        return None
    wanted = name.casefold()
    for candidate in voting.iterchildren():
        if localname(candidate.tag).casefold() == wanted:
            return to_int(candidate.text)
    return None


def _put_call(raw: str | None) -> str | None:
    """Normalise to exactly `Put` / `Call`, or None.

    Filers submit `PUT`, `put`, `P`, `Call `, and occasionally the empty string.
    A populated putCall is both an options flag (§8.4) and a Tier A signal that
    the manager takes risk (§13.2), so it must not be lost to casing.
    """
    value = to_upper(raw)
    if not value:
        return None
    if value.startswith("P"):
        return "Put"
    if value.startswith("C"):
        return "Call"
    return None


def looks_like_infotable(data: bytes) -> bool:
    """Identify the information table inside a filing folder by structure, not name."""
    try:
        root = parse_xml(data)
    except (ValueError, etree.XMLSyntaxError):
        return False
    if localname(root.tag) == "informationTable":
        return True
    return next(find_all(root, "infoTable"), None) is not None
