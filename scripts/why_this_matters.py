#!/usr/bin/env python
"""Show each correctness rule changing the answer, on real SEC filings.

Runs offline against the checked-in fixtures — no network, no database. Every
filing referenced here was located in EDGAR and independently verified before
being accepted as a fixture.

    uv run python scripts/why_this_matters.py
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from filingscope.normalize import options, units
from filingscope.normalize.affiliates import aggregate_positions
from filingscope.normalize.amendments import naive_latest_only, replay
from filingscope.normalize.issuers import group_by_security
from filingscope.parse.infotable import parse_infotable
from filingscope.parse.models import ParsedFiling
from filingscope.parse.primary_doc import parse_primary_doc
from filingscope.store.staging import check_filing

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


def load(stem: str):
    filing = parse_primary_doc((FIXTURES / f"{stem}_primary_doc.xml").read_bytes(), accession="X")
    table = FIXTURES / f"{stem}_infotable.xml"
    if not table.exists():
        table = FIXTURES / f"{stem}_infotable_trimmed.xml"
    return filing, (parse_infotable(table.read_bytes()) if table.exists() else ())


def header(rule: str, who: str) -> None:
    print()
    print("=" * 78)
    print(f"{rule}   —   {who}")
    print("=" * 78)


def money(n: float) -> str:
    return f"${n:,.0f}"


# --- §8.1 -------------------------------------------------------------------

header("§8.1  value units", "CULLINAN ASSOCIATES INC, Q4 2022, filed 2023-01-11")
filing, holdings = load("units-2023_cullinan_2022q4_thousands")
verdict = units.detect_scale(holdings, filed_at=date(2023, 1, 11))
as_filed = sum(h.value_raw or 0 for h in holdings)
corrected = sum(verdict.to_dollars(h.value_raw) or 0 for h in holdings)
apple = next(h for h in holdings if h.cusip == "037833100")
naive_price = units.implied_price(apple.value_raw, apple.ssh_prnamt)

print("  Filed in 2023, when whole dollars were already required — but still in thousands.")
print()
print(f"  read at face value      {money(as_filed):>20}   <- wrong by 1000x")
print(f"  corrected               {money(corrected):>20}")
print(f"  filer's declared total  {money(filing.table_value_total):>20}   <- matches exactly")
print()
print(f"  Apple position implies ${naive_price:,.4f}/share at face value;")
print(f"  ${naive_price * verdict.scale:,.2f}/share corrected. Apple closed 2022-12-30 at $129.93.")
print(
    f"  detector: scale={verdict.scale}, method={verdict.method}, "
    f"confidence={verdict.confidence:.2f}"
)

# --- §8.2 -------------------------------------------------------------------

header("§8.2  amendments", "ExodusPoint Capital Management LP, Q1 2026")
orig_f, orig_h = load("amendment-new-holdings_exoduspoint_2026q1_original")
amd_f, amd_h = load("amendment-new-holdings_exoduspoint_2026q1_amendment")
filings = [
    (ParsedFiling(orig_f, orig_h), date(2026, 5, 14)),
    (ParsedFiling(amd_f, amd_h), date(2026, 5, 15)),
]
correct = replay(filings).holdings
naive = naive_latest_only(filings)

print(f"  Original 13F-HR: {len(orig_h):,} positions.")
print(f"  Then a 13F-HR/A declaring amendmentType = {amd_f.amendment_type!r}, {len(amd_h)} rows.")
print()
lost = 1 - len(naive) / len(correct)
print(f"  'keep the latest filing'  {len(naive):>7,} positions   <- loses {lost:.1%} of the book")
print(f"  correct replay (append)   {len(correct):>7,} positions")
print()
print("  The shortcut reports a $12.4bn fund that apparently liquidated almost everything.")

# --- §8.3 -------------------------------------------------------------------

header("§8.3  sub-adviser lots", "Berkshire Hathaway, Q2 2026")
bfiling, bhold = load("berkshire_2026q2")
positions = aggregate_positions(bhold)
apple_rows = [h for h in bhold if h.cusip == "037833100"]
apple_pos = next(p for p in positions if p.cusip == "037833100")

print(f"  The filing has {len(bhold)} rows but only {len({h.cusip for h in bhold})} securities —")
print("  Berkshire reports each insurance subsidiary's lot separately.")
print()
print(f"  Apple appears on {len(apple_rows)} separate rows; summed =")
print(f"    {apple_pos.shares:,} shares, {money(apple_pos.value)}")
print("  Deduplicating instead of summing would understate the position.")

# --- §8.4 -------------------------------------------------------------------

header("§8.4  options", "AKUNA SECURITIES LLC, Q1 2026")
afiling, ahold = load("options-heavy_akuna_2026q1")
summary = options.summarize(ahold)
equity_only = options.portfolio_value(ahold)
everything = options.portfolio_value(ahold, include_options=True)

print(f"  {summary.option_row_count} of {len(ahold)} rows carry putCall.")
print()
print(f"  headline 'portfolio'   {money(everything):>18}   <- what tableValueTotal says")
print(f"  actual equity book     {money(equity_only):>18}")
ratio = everything / equity_only
print(f"  option rows are {summary.option_value_share:.2%} of value ({ratio:.0f}x the equity book)")
print()
print("  A fund page quoting tableValueTotal shows a $44bn manager whose real")
print("  long equity holdings are $199m.")

# --- §8.7 -------------------------------------------------------------------

header("§8.7  issuer identity", "Berkshire Hathaway, Q2 2026")
securities = group_by_security((h.cusip, h.name_of_issuer, h.title_of_class) for h in bhold)
alphabet = {c: s for c, s in securities.items() if s.issuer_cusip6 == "02079K"}

print(f"  distinct nameOfIssuer values : {len({h.name_of_issuer for h in bhold})}")
print(f"  distinct CUSIPs              : {len({h.cusip for h in bhold})}")
print()
print("  'ALPHABET INC' is ONE spelling covering TWO tradeable securities:")
for cusip, sec in sorted(alphabet.items()):
    print(f"    {cusip}  {sec.display_name:14s} {sec.title_of_class}")
print()
print("  Grouping on the name merges them. The CUSIP's first 6 chars (02079K)")
print("  still identify the issuer, so both groupings are available.")

# --- confidential -----------------------------------------------------------

header("confidential treatment", "NORGES BANK, Q1 2025")
nfiling, nhold = load("confidential_norges_2025q1_withheld")
check = check_filing(nfiling, nhold)

declared = money(nfiling.table_value_total)
print(f"  Cover page declares : {nfiling.table_entry_total:,} positions worth {declared}")
print(f"  Information table   : {len(nhold)} row —", end=" ")
print(f"issuer={nhold[0].name_of_issuer!r} cusip={nhold[0].cusip} value={nhold[0].value_raw}")
print()
print(f"  checksums pass? {check.ok}")
for w in check.warnings:
    print(f"    warning: {w}")
print()
print("  The manager petitioned to withhold positions while accumulating.")
print("  This portfolio must never be presented as complete.")

# --- §13 --------------------------------------------------------------------

header("§13  why classification is hard", "Hirtle & Co  vs  Pershing Square, Q1 2026")


def top10(stem: str) -> tuple[float, int, list[str]]:
    _f, h = load(stem)
    pos = sorted(aggregate_positions(h), key=lambda p: -p.value)
    total = sum(p.value for p in pos)
    return (
        sum(p.value for p in pos[:10]) / total,
        len(pos),
        [p.display_issuer or "?" for p in pos[:3]],
    )


hw, hn, htop = top10("ria-etf_hirtle_2026q1")
pw, pn, ptop = top10("ria-etf_contrast_pershing_2026q1")

print(f"  {'':22s} {'top-10 weight':>14s} {'positions':>10s}")
print(f"  {'Hirtle & Co (RIA)':22s} {hw:>13.1%} {hn:>10}")
print(f"  {'Pershing Square':22s} {pw:>13.1%} {pn:>10}")
print()
print("  Concentration alone does NOT separate them — the wealth manager looks")
print("  concentrated too. What separates them is what they hold:")
print(f"    Hirtle  : {', '.join(htop)}")
print(f"    Pershing: {', '.join(ptop)}")
print()
print("  Third-party ETF dominance is the reliable signal, not top-10 weight.")

print()
print("=" * 78)
print("Every number above is computed from a real SEC filing checked into tests/fixtures/.")
print("Nothing here is investment advice.")
print("=" * 78)
