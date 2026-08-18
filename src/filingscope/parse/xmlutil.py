"""Namespace-insensitive XML navigation.

13F documents carry at least three namespaces and filing agents vary in which
prefixes they use — Berkshire's cover page puts the address block in
`http://www.sec.gov/edgar/common` while everything around it is in
`http://www.sec.gov/edgar/thirteenffiler`. Matching on local names sidesteps the
whole problem and survives the schema-version churn between filers.
"""

from __future__ import annotations

from collections.abc import Iterator

from lxml import etree


def localname(tag: object) -> str:
    """`{urn:x}foo` -> `foo`. Comments and PIs have non-string tags; they yield ''."""
    if not isinstance(tag, str):
        return ""
    return tag.rpartition("}")[2]


def children(elem: etree._Element | None, name: str) -> Iterator[etree._Element]:
    if elem is None:
        return
    for child in elem.iterchildren():
        if localname(child.tag) == name:
            yield child


def child(elem: etree._Element | None, name: str) -> etree._Element | None:
    return next(children(elem, name), None)


def descend(elem: etree._Element | None, *names: str) -> etree._Element | None:
    """Walk a chain of child local-names, returning None the moment one is absent."""
    cur = elem
    for name in names:
        cur = child(cur, name)
        if cur is None:
            return None
    return cur


def text(elem: etree._Element | None, *names: str) -> str | None:
    """Text of the element at the end of `names`, stripped. None if absent or blank."""
    target = descend(elem, *names) if names else elem
    if target is None or target.text is None:
        return None
    value = target.text.strip()
    return value or None


def find_all(root: etree._Element, name: str) -> Iterator[etree._Element]:
    """Every descendant with this local name, at any depth."""
    for elem in root.iter():
        if localname(elem.tag) == name:
            yield elem


def parse_xml(data: bytes) -> etree._Element:
    """Parse filer-produced XML.

    `recover=True` is deliberate: EDGAR accepts filings with undeclared entities
    and stray control characters, and a hard parse failure would drop a real
    filing on the floor. We would rather parse what is there and let the
    checksum validation catch anything we lost.
    """
    parser = etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False)
    root = etree.fromstring(data, parser=parser)
    if root is None:
        raise ValueError("document contained no parseable root element")
    return root
