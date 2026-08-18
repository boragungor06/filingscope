# Institutional Holdings Data — Sourcing Reference

**Purpose:** A build reference for an application that ingests institutional portfolio data from EDGAR and adjacent sources, visualizes holdings, and tracks quarter-over-quarter change.

**Product goal:** Surface what **risk-taking managers** — hedge funds, activists, concentrated stock-pickers — are actually positioned in. Explicitly *not* a tool for tracking index giants and wealth managers. BlackRock, Vanguard, State Street, and the thousands of RIAs that file 13F are noise for this use case, and filtering them out is a **core feature, not a display option**. See §13, which is the most important section in this document for that goal.

**Compiled:** August 2026
**Status note:** Regulatory compliance dates in Section 9 are moving targets. Endpoint URLs are accurate as of compilation but SEC has reorganized its data pages several times — verify before hardcoding.

---

## 1. Executive summary — the honest framing

Form 13F gives you **long U.S. equity positions, quarterly, 45 days stale, with no cost basis and no shorts.** That is roughly 30–60% of a typical hedge fund's actual risk, and for a macro or credit fund it can be near zero.

Everything else in this document exists to recover the missing portion. The three highest-leverage additions, in order:

1. **Forms 3/4/5** — real trades with dates and prices, but only where the manager holds >10% of a class
2. **Non-US short registers (FCA, ESMA, JPX)** — named short positions, daily, which the SEC will not give you until 2028 at the earliest
3. **Schedules 13D/13G** — intent and funding source, not just position

If you build only on 13F, you are building the same product as Dataroma and WhaleWisdom. The differentiation is in the gap-filling and in the honesty of the coverage disclosure.

**And the single largest differentiator is §13 — manager classification.** Every competitor treats all ~11,000 filers as equivalent. That is why their "top hedge fund holdings" lists are dominated by Apple and Microsoft: an artifact of including index complexes, not a finding about risk-takers. Separating the few hundred managers who actually take concentrated risk from the thousands who do not is the product.

---

## 2. Quick lookup — "I want X, where do I get it?"

| I want… | Source | Free? | Latency |
|---|---|---|---|
| Long US equity positions per manager | Form 13F-HR | Yes | 45 days after quarter end |
| Short positions, per manager, US | **Nothing public.** Form SHO from ~2028, and only in aggregate | — | — |
| Short positions, per manager, UK/EU/JP | FCA / ESMA / JPX registers | Yes | ~1 day |
| Short interest per security (not per manager) | FINRA | Yes | Twice monthly |
| Actual trade dates and execution prices | Forms 4/5 (only >10% holders) | Yes | 2 business days |
| Why a fund bought something | Schedule 13D, Item 4 | Yes | 5 business days |
| Bonds, derivatives, cash, leverage | Form N-PORT (registered funds only) | Yes | ~60 days after quarter |
| Manager's true AUM | Form ADV Part 1, Item 5 | Yes | Annual + amendments |
| Futures positioning by trader type | CFTC COT | Yes | Weekly, 3-day lag |
| Fund-level performance / returns | **Nothing public** for private funds | — | — |
| Cost basis / P&L per position | **Nothing public**, ever | — | — |
| CUSIP → ticker mapping | OpenFIGI, SEC company_tickers, CRSP | Mixed | Static |
| Corporate actions / split history | CRSP (WRDS), commercial vendors | Via university | Static |
| Cleaned historical 13F for validation | WRDS Thomson s34 | Via university | Quarterly |

---

## 3. Form 13F — complete field specification

### 3.1 Filing variants

| Type | Meaning | Contains holdings? |
|---|---|---|
| `13F-HR` | Holdings report | Yes |
| `13F-HR/A` | Amendment to holdings report | Yes |
| `13F-NT` | Notice — holdings reported by an affiliate | **No** |
| `13F-NT/A` | Amended notice | No |

`reportType` on the cover page distinguishes: `13F HOLDINGS REPORT`, `13F NOTICE`, `13F COMBINATION REPORT`.

### 3.2 `primary_doc.xml` — cover page and summary

| Field | Type | Notes |
|---|---|---|
| `submissionType` | enum | See above |
| `periodOfReport` | date | Quarter end (MM-DD-YYYY) |
| `filingManager.name` | string | Legal entity, not brand name |
| `filingManager.address` | block | Street, city, state, zip |
| `form13FFileNumber` | string | Format `028-XXXXX` |
| `crdNumber` | string | Often blank; links to Form ADV |
| `secFileNumber` | string | Often blank |
| `reportType` | enum | |
| `amendmentNo` | int | |
| `amendmentType` | enum | **`RESTATEMENT`** or **`NEW HOLDINGS`** — see §8.2 |
| `dateDenied` / `dateReported` | date | Confidential treatment tracking |
| `provideInfoForInstruction5` | Y/N | Whether other managers' holdings included |
| `otherManagers[]` | array | Sequence number, CIK, file number, name |
| `signatureBlock.name` | string | |
| `signatureBlock.title` | string | |
| `signatureBlock.phone` | string | |
| `signatureBlock.city` / `stateOrCountry` | string | |
| `signatureBlock.signatureDate` | date | Filing date proxy |
| `otherIncludedManagersCount` | int | |
| `tableEntryTotal` | int | Number of line items — checksum |
| `tableValueTotal` | int | Total portfolio value — checksum |
| `isConfidentialOmitted` | bool | **Flag this**; positions are being withheld |

### 3.3 `infotable.xml` — one record per position

| Field | Type | Notes |
|---|---|---|
| `nameOfIssuer` | free text | Wildly inconsistent. Never group on this. |
| `titleOfClass` | free text | `COM`, `CL A`, `SPON ADR`, `NOTE 3.5% 5/15/29` |
| `cusip` | char(9) | The only real identifier. Unstable over time. |
| `figi` | char(12) | Optional column added 2023. Usually blank. |
| `value` | int | Market value. **Units changed in 2023** — see §8.1 |
| `shrsOrPrnAmt.sshPrnamt` | int | Quantity |
| `shrsOrPrnAmt.sshPrnamtType` | enum | `SH` (shares) or `PRN` (principal) |
| `putCall` | enum | `Put`, `Call`, or absent. **See §8.4** |
| `investmentDiscretion` | enum | `SOLE`, `DFND` (shared-defined), `OTR` (shared-other) |
| `otherManager` | string | Index numbers referencing cover page `otherManagers[]` |
| `votingAuthority.Sole` | int | Share count |
| `votingAuthority.Shared` | int | Share count |
| `votingAuthority.None` | int | Share count |

**That is the complete universe. Thirteen columns.** Everything else in your app is derived or joined from elsewhere.

### 3.4 Filing obligation

- Applies to institutional investment managers with discretion over **>$100 million** in Section 13(f) securities as of the last trading day of any month in a calendar year
- Due **within 45 days** of quarter end
- "Institutional investment manager" includes banks, insurers, broker-dealers, pensions, corporations, and investment advisers — not just hedge funds

---

## 4. What 13F does not contain — the exclusion matrix

### Tier 1 — breaks core analytical value

| Missing | Consequence for your app |
|---|---|
| **Short positions** | Cannot compute net exposure. A large "long" may be a hedge leg. Merger-arb and convert-arb books look like directional bets. |
| **Cost basis, entry dates** | Cannot compute realized or unrealized P&L. Value change ≠ performance. |
| **Intra-quarter activity** | Round trips inside a quarter are invisible. Position built and exited in May shows as nothing. |
| **Cash and total AUM** | `tableValueTotal` is the 13(f)-eligible long equity sleeve only. A 60%-cash fund looks identical to a fully invested one. |
| **Leverage** | No borrowings, no margin, no financing disclosure. |

### Tier 2 — asset classes excluded outright

- Corporate and government bonds, bank debt, loans
- Commodities, futures, forwards
- FX and currency positions
- Swaps, CFDs, and other OTC derivatives
- Non-US-listed equities (a fund heavy in BIST, Euronext, or TSE names shows almost nothing)
- Private and pre-IPO holdings
- Physical assets, real estate
- Directly-held crypto (though US-listed spot ETFs like IBIT *do* appear)
- Most open-end mutual fund shares
- Many warrants and rights

### Tier 3 — structural blind spots

| Issue | Detail |
|---|---|
| Confidential treatment | Managers may petition to delay disclosure while accumulating. Revealed later via amendment, sometimes several quarters on. |
| Sub-adviser attribution | Which internal PM or strategy owns a position. |
| Sub-$100M managers | No filing at all. |
| Hedging context | Impossible to distinguish outright long from hedge leg. |
| Aggregate vs. disaggregate | Some managers consolidate all accounts; others file separately by entity. |

---

## 5. Source catalog — SEC / EDGAR

### 5.1 Ownership and position forms

| Form | What it adds | Deadline | Endpoint |
|---|---|---|---|
| **13F-HR** | Long US equity holdings | 45 days post-quarter | Bulk datasets + EDGAR |
| **Forms 3 / 4 / 5** | Actual transactions: date, price, share count, transaction code. Triggered at >10% ownership. **Highest-value complement to 13F.** | Form 4: 2 business days | Insider Transactions Data Sets |
| **Schedule 13D** | 5%+ with active intent. Item 3 = source of funds (incl. margin). Item 4 = purpose. Exhibits often contain the fund's actual thesis deck. | 5 business days; amendments 2 business days | EDGAR |
| **Schedule 13G** | 5%+ passive / QII / exempt | Quarterly cycle for most filers; faster for QIIs above 10% | EDGAR |
| **Form 144** | Proposed insider sales | Prior to sale | EDGAR |
| **Form D** | Private placements — capital raises, not holdings | 15 days post first sale | EDGAR |
| **STOCK Act Periodic Transaction Reports** | Congressional securities transactions with **actual trade dates** and value ranges (bracketed, not exact). Not a fund source, but a free structured feed with real dates — and a proven retail engagement hook. Filed with House Clerk and Senate Office of Public Records, not EDGAR. | ~45 days | House/Senate disclosure portals |

**Form 4 transaction codes worth knowing:** `P` purchase, `S` sale, `A` grant/award, `M` option exercise, `F` tax withholding, `G` gift, `C` conversion. For fund tracking, filter to `P` and `S`.

### 5.2 Registered fund forms — the "complete portfolio" template

| Form | Contents |
|---|---|
| **N-PORT (NPORT-P)** | The fullest public portfolio disclosure the SEC collects: every position including **shorts, bonds, derivatives with counterparty and notional, cash, currency exposure, borrowings, securities lending, and liquidity classification**. Registered funds only (mutual funds, ETFs, closed-end funds). Excludes money market funds and SBICs. |
| **N-CSR / N-CSRS** | Annual/semiannual audited schedule of investments, securities lending income, expense detail, and MD&A-style commentary. |
| **N-CEN** | Annual census: service providers, custodians, lending agents, board composition. |
| **N-MFP** | Money market fund monthly holdings. |

N-PORT is the single best structured example of what a full portfolio disclosure looks like. Even if your users care mainly about hedge funds, many managers run '40 Act vehicles alongside their LPs, and those show everything.

**Current filing regime:** Public reports remain quarterly (third month of each fiscal quarter, published ~60 days after quarter end). The 2024 amendments that would have made this monthly were delayed to Nov 17, 2027 ($10bn+ groups) and May 18, 2028 (smaller). In February 2026 the SEC proposed rolling the monthly requirement back to quarterly public disclosure with a 45-day monthly filing deadline. **Do not architect around monthly public N-PORT.**

### 5.3 Manager metadata

| Source | What it adds |
|---|---|
| **Form ADV Part 1** | Regulatory AUM (Item 5.F), number and type of clients, discretionary vs. non-discretionary, custodians, affiliate structure, disciplinary history (Item 11). **Solves your "13F value ≠ AUM" problem and helps with CIK → brand mapping.** |
| **Form ADV Part 2 (brochure)** | Narrative strategy description, fee structure, conflicts. |
| **Form PF** | Individual filings are confidential. SEC publishes quarterly **aggregate** private fund statistics — useful for industry context only. |

### 5.4 Reference and market-structure data

| Source | Cadence | Use |
|---|---|---|
| **Official List of Section 13(f) Securities** | Quarterly | Ground truth for what is even eligible. Use to validate parsing and to detect eligibility changes. |
| **Fails-to-Deliver data** | Twice monthly | Weak short-pressure proxy, per CUSIP. |
| **Financial Statement Data Sets** | Quarterly | XBRL fundamentals for the underlying issuers — join for sector, size, valuation overlays. |

---

## 6. Source catalog — non-SEC

### 6.1 Short-position registers (the critical gap-filler)

Several regulators publish **named** net short positions. This is how you recover short data the SEC will not give you.

| Jurisdiction | Regulator / venue | Disclosure threshold | Granularity | Cadence |
|---|---|---|---|---|
| **UK** | FCA | 0.2% base, +0.1% increments | ⚠️ **Aggregate only — anonymised** | Daily, T+2 |
| **EU** | ESMA + national registers (BaFin, AMF, CNMV, Consob, AFM, Finansinspektionen) | 0.5% | **Named holder** | Daily |
| **Japan** | JPX / FSA | 0.5% | **Named holder** | Daily |
| **Australia** | ASIC | Reported daily | Aggregate by security | Daily |
| **Hong Kong** | SFC | 0.02% or HK$30m | Aggregate by security | Weekly |
| **Canada** | IIROC / CIRO | — | Aggregate | Twice monthly |

**⚠️ UK REGIME CHANGE — 13 July 2026.** The Short Selling Regulations 2025 repealed public disclosure of individual net short positions at 0.5%. The FCA now publishes only anonymised **Aggregate Net Short Positions (ANSPs)** per company, built from notifications at or above the 0.2% threshold, published from 12pm on a T+2 basis. Position holders are no longer identified. Historic named data prior to 13 July 2026 remains valuable for backfill, but the UK is no longer a live source of manager-level short attribution. Phase 2 (bulk submission) lands 30 November 2026.

**Still named:** EU member states under Regulation 236/2012 (0.5% + 0.1% increments) and Japan. These remain the only jurisdictions giving you manager-level short attribution.

**Why this matters:** a US-domiciled fund short a European or Japanese name is publicly identified there, even though the same fund's US shorts are invisible. For any manager with a global book this materially improves your net-exposure picture.

**Note on prior art:** WhaleWisdom already aggregates these registers across ~15 jurisdictions (UK, Germany, France, Sweden, Hong Kong, Italy, Greece, Belgium, Austria, Ireland, Spain, Netherlands, Norway, Iceland, Japan). This is not virgin territory — the differentiation is in *joining* short data to the 13F long book in a single net-exposure view, which they do not do well.

### 6.2 Substantial shareholding regimes outside the US

| Jurisdiction | Regime | Threshold |
|---|---|---|
| UK | TR-1 major shareholding notification | 3%, then each 1% |
| Germany | BaFin Stimmrechtsmitteilungen | 3%, 5%, 10%… |
| France | AMF déclarations de franchissement de seuil | 5%, 10%… |
| Japan | Large Shareholding Report via EDINET | 5% |
| Hong Kong | SFC Disclosure of Interests | 5% |
| **Turkey** | **KAP (Kamuyu Aydınlatma Platformu)**, registry at MKK | 5%, then thresholds |

### 6.3 Positioning and flow

| Source | Contents | Cadence |
|---|---|---|
| **CFTC Commitments of Traders** | Futures/options open interest by trader category. **TFF report** (financials) splits into Dealer, Asset Manager, **Leveraged Funds**, Other Reportable, Nonreportable. **Disaggregated** (commodities) splits into Producer/Merchant, Swap Dealer, **Managed Money**, Other. Legacy report = Commercial / Non-Commercial. | Weekly — Friday 3:30pm ET, as of prior Tuesday close |
| **FINRA short interest** | Per-security short interest and days-to-cover | Twice monthly |
| **FINRA / exchange short volume files** | Daily short volume by security | Daily |
| **Treasury TIC data** | Cross-border securities flows | Monthly |
| **OCC options open interest** | Listed options OI | Daily |

COT is the only free window into leveraged-fund positioning in rates, FX, index futures, and commodities — asset classes 13F cannot see at all. Aggregate only; never per-firm. Category assignment is self-reported and imperfect.

---

## 7. Security master, enrichment, and validation

### 7.1 Identifier mapping (you must solve this)

| Tool | Covers | Cost |
|---|---|---|
| **OpenFIGI API** | CUSIP → FIGI → ticker, batch, some corporate-action lineage | Free |
| **SEC `company_tickers.json`** | Ticker ↔ CIK ↔ company name | Free |
| **CRSP historical CUSIP↔PERMNO link (via WRDS)** | Full CUSIP history, delisting, split factors | Free with university access |
| Commercial security master (Bloomberg, FactSet, Refinitiv) | Everything | Expensive |

### 7.2 University access — use this

You have **WRDS** through Questrom. Specifically relevant:

- **CRSP** — daily and monthly prices, split/dividend adjustment factors, delisting returns, PERMNO↔CUSIP historical link. This is the correct solution to your CUSIP-instability and split-adjustment problems.
- **Thomson Reuters s34 institutional holdings** — a cleaned, academically-vetted 13F history. Use as a **test oracle**: parse a quarter yourself, diff against s34, investigate every disagreement.
- **Compustat** — fundamentals for the underlying issuers.
- **CRSP/Compustat Merged (CCM)** — the linking table.

Spending a weekend in WRDS before writing your own security master will save months.

### 7.3 Aggregators — validation, not source

WhaleWisdom (has an API), Fintel, Dataroma, HedgeFollow, Stockcircle.

Use these to diff your computed position deltas against theirs. Where you disagree, one of you has an options or corporate-action bug — usually on split quarters.

Commercial pre-parsed APIs (sec-api.io, Financial Modeling Prep, Polygon, Intrinio) are fine for a prototype. But **the parsing is the moat** — don't outsource it in the shipped product.

---

## 8. Data quality — the failures that produce silently wrong numbers

### 8.1 Value units changed mid-history

Pre-2023 filings report `value` in **thousands**. From early 2023 the SEC switched to **whole dollars**. Filers botched the transition in both directions, and raw EDGAR filings inconsistently mix the two conventions.

**Mitigation:** compute implied price = `value / sshPrnamt` for every row. Flag anything outside roughly $0.10–$10,000. Cross-check against actual quarter-end close. Treat the schema as a hint, not a guarantee.

### 8.2 Amendments are two different operations

| `amendmentType` | Semantics |
|---|---|
| `RESTATEMENT` | **Replaces** the original filing entirely |
| `NEW HOLDINGS` | **Appends** to the original filing |

Treating these identically will either drop positions or double-count them. "Keep the most recent filing per manager-quarter" is only correct for restatements.

**Mitigation:** build ingest as an idempotent replay keyed on `(cik, period, accession)`, applying amendments in filing order according to type — never a blind overwrite.

### 8.3 Double counting across affiliated filers

Parent and sub-adviser may both report the same shares. Use `otherManager`, `otherIncludedManagersCount`, and `provideInfoForInstruction5` to detect. Aggregating "total institutional ownership of AAPL" without handling this overstates it, sometimes badly.

### 8.4 Options are a mess

When `putCall` is populated:
- `sshPrnamt` is the **underlying share count**, not contracts
- `value` is inconsistently either the **option's market value** or the **notional value of the underlying**

A fund's apparent position in a name can be inflated 10x. **Segregate all option rows into a separate table.** Never blend them into share-count deltas or portfolio weights without an explicit user toggle.

### 8.5 CUSIPs are not stable

CUSIPs change on reincorporation, merger, ticker change, and other corporate actions. A CUSIP change looks like a full exit plus a brand-new position. You need a CUSIP history table (CRSP or commercial) or your "exits" panel will be full of false positives.

### 8.6 Splits corrupt share-count deltas

NVDA's 10-for-1 made every holder look like they bought 9x more. Compute all quarter-over-quarter share deltas on **split-adjusted** shares using a corporate-actions calendar.

### 8.7 Issuer names are free text

`ALPHABET INC`, `ALPHABET INC CL C`, `Alphabet, Inc.` are the same issuer. Group by CUSIP → map to canonical entity → display a curated name. Never group on `nameOfIssuer`.

### 8.8 13F-NT has no holdings

Filter these out or your coverage and "manager went to cash" statistics will be wrong.

### 8.9 Filer identity ≠ fund brand

Large managers file under legal entity names, sometimes several. Maintain a hand-curated `CIK → brand` mapping for the managers your users actually search for. Form ADV affiliate data helps seed it.

### 8.10 Rounding and dust

Some managers round share counts; tiny residual positions are noise. Consider a display threshold (e.g. hide positions under 0.01% of the reported portfolio) with a toggle.

---

## 9. Regulatory calendar to watch

| Item | Status |
|---|---|
| **Rule 13f-2 / Form SHO** (short position reporting) | Adopted Oct 2023. Compliance repeatedly delayed — first exemption to Jan 2026, then on Dec 3, 2025 extended again to **Jan 2, 2028**, first filings due **Feb 14, 2028**. Follows a Fifth Circuit remand (Aug 25, 2025) requiring the SEC to reconsider cumulative economic impact. Even when it arrives: filed **confidentially**, SEC publishes only **aggregated** gross short positions per security — never per manager. |
| **Rule 10c-1a** (securities lending) | Reporting date extended to Sept 28, 2028; public dissemination to Mar 29, 2029. |
| **N-PORT monthly public disclosure** | Delayed to Nov 2027 / May 2028; Feb 2026 proposal would roll it back to quarterly public disclosure. Likely never ships as monthly. |
| **UK SSR 2025 / FCA PS26/5** | **Already live.** Phase 1 from 13 July 2026: named individual short disclosure repealed, replaced by anonymised ANSPs. Phase 2 from 30 Nov 2026. **Global trend is away from named short disclosure — do not build a product whose core promise depends on it.** |

**Practical implication:** design your schema with a `short_positions` table now, populate it from FCA/ESMA/JPX today, and leave room for aggregate Form SHO data much later. Do not promise users US short visibility.

---

## 10. Endpoint reference

Verify these before hardcoding — the SEC has reorganized its data pages multiple times.

### SEC bulk datasets
```
Form 13F data sets (landing):
https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets

Quarterly ZIP pattern:
https://www.sec.gov/files/structureddata/data/form-13f-data-sets/{YYYY}q{N}_form13f.zip

Contents (TSV): SUBMISSION, COVERPAGE, OTHERMANAGER, OTHERMANAGER2,
                SIGNATURE, SUMMARYPAGE, INFOTABLE
```

### SEC live EDGAR
```
All filings for a CIK (JSON):
https://data.sec.gov/submissions/CIK{10-digit-zero-padded}.json

Filing directory:
https://www.sec.gov/Archives/edgar/data/{cik}/{accession-no-dashes}/

Documents within: primary_doc.xml, infotable.xml

Daily/full index:
https://www.sec.gov/Archives/edgar/full-index/{YYYY}/QTR{N}/

Ticker ↔ CIK:
https://www.sec.gov/files/company_tickers.json
```

### Mandatory request etiquette
```
User-Agent: YourAppName YourName your.email@example.com
Rate limit: max 10 requests/second
```
The SEC blocks requests without a declared User-Agent. Exceeding the rate limit gets your IP throttled or banned.

### Other SEC data
```
Insider transactions data sets, fails-to-deliver data, financial statement
data sets, and the Official List of Section 13(f) Securities are all under:
https://www.sec.gov/data-research/sec-markets-data/

Form ADV bulk data: https://adviserinfo.sec.gov  (compilation downloads)
```

### Non-SEC
```
CFTC COT:        https://www.cftc.gov/MarketReports/CommitmentsofTraders/
FINRA data:      https://www.finra.org/finra-data
FCA shorts:      https://www.fca.org.uk/markets/short-selling
ESMA register:   https://registers.esma.europa.eu
JPX shorts:      https://www.jpx.co.jp/english/markets/public/short-selling/
ASIC shorts:     https://asic.gov.au/regulatory-resources/markets/short-selling/
OpenFIGI API:    https://www.openfigi.com/api
KAP (Turkey):    https://www.kap.org.tr
WRDS:            https://wrds-www.wharton.upenn.edu
```

---

## 11. Suggested architecture

### Ingest layers

```
Layer 0  Raw archive
         Store every fetched XML/TSV byte-for-byte, keyed by accession.
         Never re-fetch. Reparse from here when your parser improves.

Layer 1  Parsed staging
         One row per infotable line. Preserve as-filed values verbatim.
         Add: parse_version, ingested_at, source_url.

Layer 2  Normalized
         Unit correction, options segregated, CUSIP → canonical entity,
         amendments applied by replay, affiliated-filer dedup.

Layer 3  Derived
         Position deltas (new/added/trimmed/exited), portfolio weights,
         concentration metrics, crowding scores, coverage flags.
```

The critical design property: **Layer 2 must be fully rebuildable from Layer 0.** You will find parsing bugs for months, and amendments trickle in for six months after each quarter. Make reprocessing a routine operation, not a migration.

### Delta classification
```
NEW       position absent last quarter, present now
ADDED     share count up >X% (split-adjusted)
HELD      share count within ±X%
TRIMMED   share count down >X% (split-adjusted)
EXITED    present last quarter, absent now
```
Guard every one of these against the CUSIP-change and split false positives in §8.5–8.6.

### Metrics worth computing

- Top-10 weight, HHI concentration, effective number of positions
- Turnover proxy: sum of |Δ value| / average portfolio value
- Crowding: count of peer managers holding the same CUSIP, and QoQ change in that count
- Consensus vs. contrarian scoring against a user-defined peer group
- **Filing quality score:** implied price vs. actual close, per filing — surface this
- **Coverage disclosure:** "This 13F covers $X of long US equity. Shorts, bonds, foreign listings, and derivatives are not visible." Display this prominently. Almost nobody does, and it is the most honest thing in the product.

---

## 12. Legal and practical notes

- SEC EDGAR data is public domain. Redistribution is permitted.
- **Aggregator terms of service generally prohibit scraping.** If you diff against WhaleWisdom or Fintel, use their APIs under license or do it manually during development — do not build a scraper into production.
- FCA, ESMA, and JPX data carry their own reuse terms. Check each; most permit reuse with attribution.
- CUSIP itself is licensed IP (CUSIP Global Services). Displaying CUSIPs you obtained from public SEC filings is fine; building and redistributing a CUSIP database is a licensing question. If you ever commercialize, get this reviewed.
- Nothing you build from this data is investment advice. Say so.

---

## 13. Identifying the risk-takers — the core product problem

**This is the section that matters most for the stated goal.**

Roughly 11,000 entities file 13F. The overwhelming majority are irrelevant to a "what are the risk-takers doing" product: index complexes, insurance general accounts, pension plans, bank trust departments, and several thousand RIAs and wealth managers who file only because they crossed $100M in client assets and whose portfolios are 90% ETFs.

**13F itself contains no field identifying manager type.** Citadel and Vanguard file the identical form. You must classify externally.

### 13.1 Approaches that fail

| Approach | Why it breaks |
|---|---|
| Hardcoded list of famous funds | Doesn't scale, goes stale, misses every emerging manager — which is where the interesting signal is |
| Position count alone | Citadel and Millennium hold thousands of positions and are the most aggressive risk-takers in the market |
| AUM alone | Says nothing about risk appetite |
| Name heuristics ("Capital", "Partners LP") | Weak, high false-positive rate, fails on non-obvious names |

### 13.2 Composite classification signals, ranked by discriminating power

**Tier A — near-definitive**

1. **Form ADV Item 7.B private fund reporting.** An adviser reporting 3(c)(1) or 3(c)(7) pooled vehicles is running private funds. Item 5.D client-type breakdown separates "pooled investment vehicles" from "registered investment companies" (mutual fund complex) and "individuals" (wealth manager). This is the single strongest classifier and it's free.
2. **Appearance in EU or Japan short registers.** If a manager appears there, they run a short book. Definitionally not a long-only index manager.
3. **Any Schedule 13D filing.** Index giants file 13Gs by the thousand and essentially never 13Ds. A 13D is a declaration of active intent.
4. **`putCall` populated in the infotable.** Index funds and nearly all wealth managers never hold puts.

**Tier B — strong**

5. **Concentration.** Top-10 weight and HHI. A concentrated equity fund's top 10 is 60–100% of the book; an index complex's is a small fraction of a 3,000+ name portfolio.
6. **Turnover proxy.** Σ|Δ shares| ÷ average shares, split-adjusted. Index funds sit near zero outside rebalance windows.
7. **Form D filings** citing 3(c)(1)/3(c)(7) — private fund capital raising.
8. **Section 16 / Form 4 filer status** — crossed 10% somewhere, i.e. takes concentrated stakes.

**Anti-signals — flag as exclude**

- Thousands of 13G filings and zero 13Ds
- Position count in the thousands with near-zero turnover
- **Portfolio dominated by third-party ETFs (VTI, SPY, IVV, AGG).** This is the RIA/wealth-manager tell and it is extremely reliable. Exclude these by default.
- ADV client type predominantly "individuals"

### 13.3 Special cases you must handle explicitly

Classification is not enough — even among genuine risk-takers, 13F means very different things.

| Manager type | Examples | 13F informativeness |
|---|---|---|
| **Concentrated / activist** | Pershing Square, Third Point, Trian, Elliott | **Highest.** Few positions, real conviction, often 13D-backed. This is where the product should focus. |
| **Diversified fundamental L/S** | Typical equity hedge fund, 50–300 names | Good in aggregate; individual positions meaningful but the short leg is invisible. |
| **Quant / systematic** | Renaissance, Two Sigma, AQR | Individual positions are meaningless. Only factor tilts and aggregate exposures carry information. |
| **Multi-strat / market maker** | Citadel, Millennium, Point72, Susquehanna | **13F is actively misleading.** Huge position counts dominated by market-making inventory, hedges, and option overlays. "Citadel's top holding" is not a view. Display with an explicit warning or exclude from conviction rankings. |
| **Global macro** | Bridgewater | 13F is mostly ETFs and captures a tiny fraction of the real book. Flag as low-coverage. |
| **Index / wealth manager** | BlackRock, Vanguard, State Street, most RIA filers | Exclude by default. |

### 13.4 Recommended product implementation

Compute two scores per manager and surface both on every fund page:

**Coverage score** — estimated share of the manager's actual risk that 13F captures. Inputs: ADV regulatory AUM vs. 13F `tableValueTotal`, presence in foreign short registers, ratio of ETF holdings to single names, strategy classification.

**Conviction score** — whether positions represent views or plumbing. Inputs: concentration, turnover, option-row share of portfolio, 13D history, average position weight.

Then tier the manager universe in the UI. Default the product to Tiers 1–2, make Tiers 3–5 opt-in with warnings, and exclude Tier 6 entirely. **Getting this tiering right is the product.** Every competitor treats all 11,000 filers as equivalent, which is why their "top hedge fund holdings" lists are dominated by Apple and Microsoft — an artifact of including index funds, not a finding.

---

## 14. Competitive landscape

Surveyed August 2026. Verify pricing before relying on it.

| Product | Positioning | Distinctive features | Pricing |
|---|---|---|---|
| **WhaleWisdom** | Incumbent 13F analytics | WhaleScore (fund quality ranking), WhaleIndex, backtester to 2001, Duplicator (portfolio cloning), Excel add-in, daily 13D/G processing, **international short registers across ~15 jurisdictions** | Free tier (2yr); Standard $90/qtr or $300/yr; Pro $150/qtr or $500/yr. API capped at 50 filers + 50 stocks per quarter on Standard |
| **Fintel** | Short-side and market-signal focus | Short interest, cost-to-borrow, FINRA short volume, fails-to-deliver, institutional put/call ratios, Short Squeeze Score | ~$11–95/month |
| **Dataroma** | Curated superinvestors | Narrow fund list, **manually verified against EDGAR** — quality over coverage | Free |
| **HedgeFollow** | Broad coverage | 10,000+ filers, combines 13F/13D/13G/Form 4 | Free |
| **Holdings Channel** | Broad coverage | Standard page set: top holdings, full holdings, new/exits/increases/decreases, AUM history | Free |
| **Stockcircle** | Retail idea generation | Gurus + Congress trades + insiders + ETF pages + DCF fair value + AI earnings summaries. Estimated purchase price from period-average price | Freemium, low-cost Pro |
| **Unusual Whales** | Options-flow-first | Institutions as a secondary module | Subscription |
| **edgar.tools** | Broad SEC platform | XBRL financials, 19 filing viewers, REST API, **MCP server for AI agents** | Free tier |
| **HedgeMind** | Curated institutional | HM 1000 — 1,000+ hedge funds handpicked from 7,000+ filers using HFR strategy definitions | Subscription |
| **Bloomberg HDS / FactSet** | Institutional | Full security master, clean history | Enterprise |

### 14.1 What is commoditized

Fund page, position deltas, stock-level ownership, AUM history, filing alerts, sector heatmaps. Available free in five places. Do not differentiate here.

### 14.2 Genuine open gaps

1. **Manager tiering by conviction and coverage** (§13). Nobody does this. It is the biggest opportunity.
2. **Data-quality transparency.** WhaleWisdom's own disclosure is that collection is fully automated with little human intervention and carries a margin of error. Nobody publishes per-filing quality scores.
3. **Coverage honesty.** No site tells you a manager's 13F represents 35% of their book.
4. **Cross-asset joins.** 13F long book + EU/JP named shorts + COT positioning in one net-exposure view. WhaleWisdom has the pieces on separate pages and never joins them.
5. **Non-US and EM issuers.** Everyone is US-listed-centric. Turkish, Gulf, and broader EM institutional ownership is unserved.
6. **Trade-date staleness as a first-class field** (§16).

### 14.3 Observed quality failures in shipped products

Stockcircle's public listing pages have displayed portfolios valued at $0 while naming holdings, and trailing performance figures above 1600% — implausible for a 13F-derived long book. These are precisely the §8 failure modes reaching production. Confirmation that correctness is a viable differentiator.

---

## 15. ETF daily holdings — the highest-frequency source available

Nearly every US-listed ETF publishes **complete holdings every trading day**. This is structural: daily disclosure is a condition of ETF exemptive relief because it enables authorized-participant arbitrage against NAV. Compare mutual funds at monthly/quarterly with up to 60-day lag.

This is the only place you get near-real-time position data on an active manager, legally and free.

### 15.1 The creation/redemption contaminant — critical

You get snapshots, not trades. You infer trades by diffing consecutive days. **But fund flows move every position simultaneously.**

When an ETF takes a $200M inflow, the AP delivers a creation basket and share counts rise proportionally across the entire portfolio. No manager decided anything. Diff raw share counts and you will report forty phantom purchases.

**Fix:** never diff raw share counts. Normalize to **portfolio weight** or **shares held per ETF share outstanding**. A real purchase raises weight; a pure inflow leaves weight flat while absolute shares rise. Requires daily shares-outstanding alongside holdings.

ARK confirms the issue from the other side — their trade files explicitly exclude IPO/secondary transactions and creation/redemption unit activity.

### 15.2 ARK — the reference implementation

Six active ETFs: ARKK, ARKQ, ARKW, ARKG, ARKF, ARKX.

- **Daily holdings CSV** per fund at `assets.ark-funds.com/fund-documents/funds-etf-csv/` — the complete picture, and what to build on
- **Same-day trade notification email** — but the timestamp is file-upload time not trade time, the files are *not* comprehensive lists of a day's trades, additional files may post later, and the data is unofficial and unreconciled pending BNY Mellon's accounting

Third-party trackers reconstruct trades by diffing holdings rather than trusting the email, precisely because the email is partial.

**No historical archive is offered.** Start collecting now — a multi-year daily holdings archive is a genuine moat since nobody can retroactively build one.

Open-source prior art: `github.com/frefrik/ark-invest-api`.

### 15.3 Where daily deltas carry signal

| Category | Value |
|---|---|
| Thematic active equity | Concentrated, high turnover, real decisions |
| Active fixed income ETFs | Bond-level holdings daily — an asset class 13F cannot touch |
| Spot crypto ETFs | Cleanest institutional flow proxy in the asset class |
| Disclosure-replication ETFs | Direct competitors in fund form; study how they handle the lag problem |
| Options-overlay income ETFs | Written option positions visible |
| Passive index ETFs | No signal, but an excellent **test dataset** — expected deltas are predictable |

### 15.4 The exception — semi-transparent / ANT ETFs

Active Non-Transparent structures approved from 2019 are exempt from daily public disclosure. Under the Precidian ActiveShares model, daily holdings go only to authorized participant representatives — unaffiliated broker-dealers acting on an agency basis through confidential accounts — with the public receiving a verified intraday value instead. Check fund structure before assuming daily transparency.

### 15.5 Plumbing

No central source. Each issuer posts its own file with its own format and URL pattern, which break without notice. Maintain a schema validator and a staleness alarm per issuer. **N-PORT gives you a quarterly cross-check** against the daily files for the same funds — a useful correctness test on your normalization logic.

---

## 16. Latency reality and honest alerting

Competitors market "instant notifications the moment a fund makes a move." The push notification is real and trivial to build. The claim about *what* is being detected is not.

### 16.1 Actual staleness by source

| Source | What triggers | Real staleness |
|---|---|---|
| ETF daily holdings | Trade | **T+1** |
| Form 4 (>10% holders) | Trade | 2 business days |
| Schedule 13D amendment | Material change | 2 business days |
| Schedule 13D initial | Crossing 5% | 5 business days |
| STOCK Act PTR | Trade | Up to 45 days, often late |
| Schedule 13G | Crossing 5% passive | Quarterly cycle |
| **Form 13F** | **Nothing — it's a snapshot** | **45–134 days** |

A Berkshire position opened January 2 is disclosed May 15 — roughly 133 days stale. Instant delivery of a four-month-old fact is still a four-month-old fact.

### 16.2 You cannot win the latency race

13Fs drop at 4pm ET on the deadline. Machines parsing the EDGAR feed react in milliseconds and named stocks reprice in after-hours before a human unlocks a phone. Retail alerting always arrives after the move. Do not sell speed.

### 16.3 Honest implementation

1. **Label the event correctly.** "Filing published," never "fund traded."
2. **Show trade-date staleness as a first-class field on every position row.** e.g. *"Executed between Jan 1 and Mar 31 · disclosed May 15 · 45–134 days stale."* Nobody does this and it is the single most clarifying element you could add to a 13F view.
3. **Segment alerts by latency class.** Fast tier: ETF daily holdings, Form 4, 13D/A. Slow tier: quarterly 13F snapshots. This makes the genuinely fast feeds more valuable by contrast instead of burying them.

---

## Appendix — coverage self-test

Before shipping, verify your pipeline against these known-hard cases:

| Test case | What it catches |
|---|---|
| Berkshire Hathaway, any quarter | Baseline correctness; heavily cross-checked publicly |
| Any manager, Q1 2023 | The thousands → dollars unit transition |
| NVDA holders, Q2 2024 | 10-for-1 split delta corruption |
| A fund with heavy option positions (e.g. large put books) | Options value/notional inflation |
| Fidelity / FMR entities | Multi-entity filer aggregation |
| A quarter with a `NEW HOLDINGS` amendment | Amendment replay logic |
| Any manager with `isConfidentialOmitted = true` | Confidential treatment handling |
| A CUSIP that changed on reincorporation | False exit detection |
| **Vanguard vs. Pershing Square through your classifier** | Does §13 tiering actually separate them? |
| **Citadel through your classifier** | The hard case — thousands of positions, maximum risk-taking. Position count alone will misclassify. |
| **An RIA holding 85% VTI/SPY** | Wealth-manager exclusion logic |
| **An ETF on a large inflow day** | Creation/redemption contamination in daily deltas (§15.1) |
