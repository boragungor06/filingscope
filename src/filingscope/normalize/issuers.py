"""§8.7 — issuer identity. Group by CUSIP, never by `nameOfIssuer`.

`nameOfIssuer` is free text and filers are wildly inconsistent: `ALPHABET INC`,
`Alphabet, Inc.`, and `ALPHABET INC CL C` all occur. Grouping on it is wrong in
both directions, and Berkshire's own Q2 2026 filing demonstrates both:

    ALPHABET INC              -> 02079K107  (CAP STK CL C)
    ALPHABET INC              -> 02079K305  (CAP STK CL A)

One spelling, two securities. Group by name and you merge two distinct positions
into one; a manager who holds only Class C appears to hold "Alphabet" in a way
that cannot be traded.

The CUSIP is structured, which gives the correct grouping for free:

    0 2 0 7 9 K   1 0   7
    └─ issuer ─┘  └id┘  └ check digit
       (6 chars)  (2)

Two share classes of one company share the first six characters. So there are
two legitimate groupings, and the right one depends on the question:

    full 9-char CUSIP  -> "how much Alphabet Class C?"   (a tradeable line)
    6-char issuer      -> "how much Alphabet exposure?"  (economic exposure)

The ninth character is a modulus-10 check digit, so a transcription error in a
filer's CUSIP can be detected without any reference data at all.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache

# The pure string helpers below are memoised. A quarter holds ~294,000 positions
# across only ~14,500 distinct securities, so every CUSIP and every issuer
# spelling recurs once per holder — roughly 20x reuse. These are pure functions
# of their argument, so caching cannot change a result.

# CUSIP character values: digits are themselves, letters are ordinal+9
# (A=10 ... Z=35), and three symbols are permitted in the extended alphabet.
_SYMBOL_VALUES = {"*": 36, "@": 37, "#": 38}


@lru_cache(maxsize=100_000)
def cusip6(cusip: str | None) -> str | None:
    """The six-character issuer identifier shared by every class of one company."""
    if not cusip or len(cusip) < 6:
        return None
    return cusip[:6].upper()


@lru_cache(maxsize=100_000)
def issue_code(cusip: str | None) -> str | None:
    """Characters 7-8 — which security of that issuer this is."""
    if not cusip or len(cusip) < 8:
        return None
    return cusip[6:8].upper()


def _char_value(ch: str) -> int | None:
    if ch.isdigit():
        return int(ch)
    if ch.isalpha():
        return ord(ch.upper()) - ord("A") + 10
    return _SYMBOL_VALUES.get(ch)


@lru_cache(maxsize=100_000)
def cusip_check_digit(cusip: str | None) -> int | None:
    """Compute the modulus-10 double-add-double check digit from the first eight
    characters. Returns None if any character is outside the CUSIP alphabet."""
    if not cusip or len(cusip) < 8:
        return None
    total = 0
    for position, ch in enumerate(cusip[:8].upper()):
        value = _char_value(ch)
        if value is None:
            return None
        if position % 2 == 1:  # every second character is doubled
            value *= 2
        total += value // 10 + value % 10
    return (10 - (total % 10)) % 10


@lru_cache(maxsize=100_000)
def has_valid_check_digit(cusip: str | None) -> bool | None:
    """True/False when checkable, None when the CUSIP is too malformed to judge.

    A False here is strong evidence of a transcription error in the filing, and
    it costs nothing to detect — no reference data required.
    """
    if not cusip or len(cusip) != 9:
        return None
    expected = cusip_check_digit(cusip)
    if expected is None:
        return None
    last = cusip[8]
    if not last.isdigit():
        return False
    return int(last) == expected


# ---------------------------------------------------------------------------
# Names — for display and search only. Never for grouping.
# ---------------------------------------------------------------------------

# Trailing tokens filers append to the issuer name that describe the *security*
# rather than the company. Stripped only to derive a company-level label.
_CLASS_SUFFIX = re.compile(
    r"""
    \s+(
        (CAP\s+STK\s+)?(CL|CLASS|SER|SERIES)\s+[A-Z0-9]+
      | COM(MON)?(\s+(STK|SHS?))?
      | ORD(\s+SHS?)?
      | SHS?
      | (SPON(SORED)?\s+)?ADR
      | ADS
      | NEW
      | UNIT(S)?
      | WT(S)?
      | RT(S)?
      | PFD
      | REIT
    )\s*$
    """,
    re.VERBOSE | re.IGNORECASE,
)

_PUNCT = re.compile(r"[.,]")
_LEGAL_SUFFIX = re.compile(
    r"\b(INCORPORATED|INC|CORPORATION|CORP|COMPANY|CO|LIMITED|LTD|LLC|LP|PLC|NV|SA|AG|"
    r"HOLDINGS?|GROUP|TRUST|FUND|THE)\b",
    re.IGNORECASE,
)


@lru_cache(maxsize=100_000)
def normalize_issuer_name(name: str | None) -> str | None:
    """A comparison key for search and fuzzy matching — NOT a grouping key.

    Drops punctuation, case, and legal-form suffixes so `Alphabet, Inc.` and
    `ALPHABET INC` collide. Two different companies can still normalise to the
    same string, which is exactly why this must never decide identity.
    """
    if not name:
        return None
    cleaned = _PUNCT.sub(" ", name.upper())
    cleaned = _LEGAL_SUFFIX.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned or None


@lru_cache(maxsize=100_000)
def strip_class_suffix(name: str | None) -> str | None:
    """`ALPHABET INC CL C` -> `ALPHABET INC`. Company label, not security label."""
    if not name:
        return None
    previous = None
    current = " ".join(name.split())
    # Repeat: filers stack suffixes, e.g. `LIBERTY LIVE HOLDINGS INC COM SHS SER C`.
    while current != previous:
        previous = current
        current = _CLASS_SUFFIX.sub("", current).strip()
    return current or name.strip()


def choose_display_name(names: Iterable[str | None]) -> str | None:
    """Pick a display name from the spellings filers used for one CUSIP.

    The most common spelling wins, because across thousands of filers the modal
    spelling is a good proxy for the real name. Ties break toward the longer
    string, which is usually the more specific one (`ALPHABET INC CL C` over
    `ALPHABET INC`).
    """
    counts = Counter(n.strip() for n in names if n and n.strip())
    if not counts:
        return None
    top = max(counts.values())
    return max((n for n, c in counts.items() if c == top), key=len)


# ---------------------------------------------------------------------------
# Security and issuer records
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SecurityIdentity:
    """One tradeable line — a specific class of a specific issuer."""

    cusip: str
    issuer_cusip6: str | None
    issue_code: str | None
    display_name: str | None
    issuer_name: str | None
    title_of_class: str | None
    name_variants: tuple[str, ...]
    check_digit_valid: bool | None
    flags: tuple[str, ...] = ()


def identify_security(
    cusip: str,
    names: Sequence[str | None] = (),
    titles: Sequence[str | None] = (),
) -> SecurityIdentity:
    display = choose_display_name(names)
    variants = tuple(sorted({n.strip() for n in names if n and n.strip()}))
    valid = has_valid_check_digit(cusip)

    flags: list[str] = []
    if valid is False:
        flags.append(
            f"cusip_check_digit_failed: {cusip} — likely a transcription error in the filing"
        )
    elif valid is None:
        flags.append(f"cusip_malformed: {cusip!r} is not nine characters of the CUSIP alphabet")
    if len(variants) > 1:
        flags.append(f"issuer_name_variants: {len(variants)} spellings reported for {cusip}")

    return SecurityIdentity(
        cusip=cusip,
        issuer_cusip6=cusip6(cusip),
        issue_code=issue_code(cusip),
        display_name=display,
        issuer_name=strip_class_suffix(display),
        title_of_class=choose_display_name(titles),
        name_variants=variants,
        check_digit_valid=valid,
        flags=tuple(flags),
    )


def group_by_security(
    rows: Iterable[tuple[str | None, str | None, str | None]],
) -> dict[str, SecurityIdentity]:
    """Build one identity per full CUSIP from (cusip, name, title) tuples.

    This is the correct grouping for a holdings table: one row per tradeable line.
    """
    by_cusip: dict[str, tuple[list[str | None], list[str | None]]] = {}
    for cusip, name, title in rows:
        if not cusip:
            continue
        names, titles = by_cusip.setdefault(cusip, ([], []))
        names.append(name)
        titles.append(title)
    return {
        cusip: identify_security(cusip, names, titles)
        for cusip, (names, titles) in by_cusip.items()
    }


def group_by_issuer(
    securities: Iterable[SecurityIdentity],
) -> dict[str, tuple[SecurityIdentity, ...]]:
    """Collapse share classes into one entry per issuer, keyed on the CUSIP-6.

    Use this for economic exposure ("how much Alphabet does this manager own?"),
    not for the holdings table, where the classes are separate instruments.
    """
    out: dict[str, list[SecurityIdentity]] = {}
    for security in securities:
        key = security.issuer_cusip6
        if key is None:
            continue
        out.setdefault(key, []).append(security)
    return {key: tuple(sorted(values, key=lambda s: s.cusip)) for key, values in out.items()}
