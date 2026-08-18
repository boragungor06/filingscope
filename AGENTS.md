# Working in this repo

Orientation for an agent or developer picking up `filingscope`. Read this before
changing anything. The consumer-facing contract for embedding this in a website
lives in `docs/INTEGRATION.md`; open defects and their evidence are in
`docs/KNOWN-ISSUES.md` — read that before trusting §8.5 or §8.6 output, and
before building the Layer 3 delta step, which has a design constraint recorded
there.

The design authority is `institutional-holdings-data-reference (1).md` in the repo
root. Section references below (§8.1, §13.2) point into it. When this file and
that document disagree, that document wins — and the disagreement is a bug.

---

## What this is

An engine that ingests SEC Form 13F from primary sources, corrects the errors that
otherwise produce silently wrong numbers, classifies which managers actually take
risk, and serves the result through a CLI, a JSON API, an MCP server, and static
snapshots.

**What the data is not.** 13F is long US equity only, quarterly, 45–134 days
stale, no cost basis, no shorts, no cash, no leverage, no derivatives beyond
listed options, no non-US listings. That is roughly 30–60% of a typical hedge
fund's real risk. Any feature that implies otherwise is a bug, not a shortcut.

---

## Commands

```bash
uv sync                                          # install
uv run pytest -q -m "not network"                # the suite (network tests opt-in)
uv run pytest -m network                         # live SEC calls, slow, run deliberately
uv run ruff check . && uv run ruff format .      # lint, line-length 100
```

`.env` must set `FILINGSCOPE_SEC_USER_AGENT` to `"<name> <email>"`. Config fails
fast at startup if it is missing or has no contact address.

---

## The layer model

The one architectural rule: **Layer 2 must be fully rebuildable from Layer 0.**
Parser bugs surface for months, and amendments keep arriving for *years* after a
quarter closes — the 2026Q1 bulk dataset contains late filings for periods going
back to 2024. Reprocessing is a routine command, not a migration.

| Layer | Where | Contents | Rebuildable? |
|---|---|---|---|
| 0 | `data/raw/` | Every fetched byte, keyed by URL | No — it is the source of truth |
| 1 | `staging.*` | One row per infotable line, **as filed, verbatim** | From Layer 0 |
| 2 | `norm.*` | Corrections applied | From Layer 1 |
| 3 | `mart.*` | Deltas, metrics, classification | From Layer 2 |

Layer 1 never corrects anything. No unit conversion, no dedup, no option
filtering, no dropped rows. If you find yourself "cleaning" data in `store/staging.py`,
it belongs in `normalize/` instead.

`store/schema.sql` holds Layer 1 (durable, expensive to rebuild — it costs an
EDGAR crawl). `store/schema_norm.sql` holds Layers 2–3 (cheap, droppable).

---

## Map of the code

```
sources/     sec_client.py    THE ONLY module that talks to sec.gov
             ratelimit.py     shared token bucket, injectable clock
             archive.py       Layer 0, content-addressed by URL
             live_edgar.py    per-CIK path: freshest, used for current quarter + amendments
             bulk_13f.py      quarterly TSV path: whole universe, used for backfill
parse/       xmlutil · coerce · models · primary_doc · infotable
normalize/   one module per documented failure mode (see table below)
             pipeline.py      runs them in order, writes norm.*
store/       db · schema.sql · schema_norm.sql · staging.py · load.py
```

### SEC access rules

All SEC I/O goes through `sources/sec_client.py`. This is not a style preference:

- The SEC blocks requests with no `User-Agent` carrying a contact address, and
  throttles or bans IPs above ~10 req/s. One shared limiter is the only way to
  hold that ceiling across threads *and* across concurrent processes.
- The client enforces an SEC-only host allowlist, so it cannot be pointed at a
  commercial aggregator. **Never scrape WhaleWisdom, Fintel, Dataroma,
  Stockcircle or HedgeFollow** — their terms prohibit it (§12). They are diff
  targets during development, by hand, and nothing more.
- Every successful response lands in Layer 0 before a parser sees it.

If several agents or processes run against this repo at once, lower
`FILINGSCOPE_SEC_RATE_LIMIT_PER_SEC` — the ceiling is per IP, not per process.

---

## The correctness rules

Each is one module with its own tests, and each is proven against a **real filing
located in EDGAR and adversarially verified** before being accepted as a fixture.
`tests/test_coverage_selftest.py` is the reference document's Appendix acceptance
table made executable — run it before believing any change is safe.

| § | Module | Failure it prevents | Proven against |
|---|---|---|---|
| 8.1 | `normalize/units.py` | Values 1000x wrong across the 2023 thousands→dollars switch | CULLINAN ASSOCIATES 2022Q4 — filed 2023, still in thousands |
| 8.2 | `normalize/amendments.py` | Amendments dropping or double-counting the book | ExodusPoint 2026Q1 — naive replay loses 97.3% of 1,495 positions |
| 8.3 | `normalize/affiliates.py` | Parent + sub-adviser counted twice | FMR LLC + 11 sub-adviser notices, 2026Q1 |
| 8.4 | `normalize/options.py` | Option notional inflating a position | Akuna Securities 2026Q1 — options are 99.55% of reported value |
| 8.5 | `normalize/identifiers.py` | CUSIP change read as exit + new position | Teekay Tankers, `Y8565N300`→`G8726X106` on redomiciliation |
| 8.6 | `normalize/splits.py` | Splits read as 9x buying | SoftBank/NVDA 2024Q2 — shares ×10 exactly, true delta 0 |
| 8.7 | `normalize/issuers.py` | Grouping on `nameOfIssuer` | Berkshire — "ALPHABET INC" is two CUSIPs |
| 8.8 | `store/staging.py`, `amendments.py` | 13F-NT read as "went to cash" | 17% of all 13F filings are notices |

### Traps that have already bitten, in this repo

Each of these was a real bug caught by real data. They are in the tests; do not
reintroduce them.

- **An lxml element with no children is falsy.** `child(x, "name") or wrapper`
  silently selects the wrapper. Always compare `is not None`.
- **A 13F-NT names the manager who reports *on its behalf*** — the opposite of
  "this filing includes your holdings". Reading the arrow backwards marks FMR LLC
  ($1.9tn) as a duplicate and drops the largest filer from every aggregate.
- **The information table is not named `infotable.xml`.** Berkshire's is
  `56757.xml`. Identify it structurally.
- **`(accession, cusip)` is not unique.** Multi-entity filers report one row per
  sub-adviser lot. Berkshire: 89 rows, 29 securities. Sum them; do not dedup them.
- **Bulk TSV dates are `31-MAR-2026` strings**, so they sort lexicographically,
  not chronologically. Parse with `coerce.to_date` before comparing.
- **Bulk datasets are keyed by filing window, not period.** One window holds
  mostly one period plus a long tail of late filings for older ones.
- **Float error can starve a rate limiter.** Refilling by `elapsed * rate` at
  large clock values yields 0.9999999999999432 tokens; the resulting sub-nanosecond
  sleep never advances the clock. Compare with a tolerance.
- **DuckDB invalidates a pending result when you write on the same connection.**
  The Layer 2 build streams one ordered scan of staging while writing as it goes;
  issuing the write on the reading connection silently truncated the scan and
  dropped 84% of 3.8M holdings. Nothing failed — the build reported success and
  the whole suite passed. Read streams get their own `con.cursor()`, and
  `tests/test_pipeline.py` pins it by shrinking the write batch.
- **`executemany` is ~10x slower than a multi-row `VALUES` clause** — 6,600 vs
  66,000 rows/s, and worse still on wide rows with list-typed columns. It was the
  difference between a 2,240s and a 250s quarterly build.
- **`x NOT IN (subquery containing NULL)` is never true.** `effective_accession`
  is NULL for every notice-only manager, so a reconciliation query using `NOT IN`
  silently returned "nothing discarded". Use `NOT EXISTS`.
- **Reconcile per period, not across the store.** A bulk window carries a tail of
  late filings for older quarters, so comparing whole-table staged counts against
  one period's resolved counts invents a discrepancy that is not there.

---

### Verifying a change at scale

A green suite is not evidence that a pipeline change is correct — the truncation
bug above passed 476 tests. Before trusting a change to ingest or normalisation,
run a real quarter and reconcile:

```
staged rows (for that period) − rows in superseded filings == resolved rows
```

For 2026Q1 that is `3,321,967 − 82,694 == 3,239,273`, and the discarded filings
should be exactly the originals a restatement replaced. The per-manager identity
`row_count == rows(effective_accession) + rows(appended accessions)` must hold for
every manager-quarter, with no exceptions.

## Conventions

- Frozen dataclasses with `slots=True` for records. Type hints throughout.
- Module docstrings explain **why** a rule exists and what breaks without it,
  naming the real filing that proves it. Test names state what matters.
- Comments explain non-obvious reasoning; they never restate the code.
- Coercion never raises. An unparseable field becomes `None` and a quality flag —
  aborting a filing loses a real position.
- Quality flags are strings carried on the row, surfaced through every layer.
  They are correctness features, not decoration.
- Nothing computes a portfolio weight including option rows without an explicit
  caller opt-in.

## Adding a source

1. Fetch through `SecClient` so the limiter, User-Agent and Layer 0 archive apply.
2. Parse into `parse/models.py` shapes, verbatim.
3. Land it in the **same** staging tables the other path uses, so Layer 2 has one
   input shape and the two sources stay interchangeable.
4. Add its failure modes to the table above, with a real fixture.

## Adding a correction

One module in `normalize/`, pure functions over `Filing`/`Holding` so it is
testable without a database, wired into `normalize/pipeline.py` in dependency
order. Amendments resolve first (they decide which rows exist at all), then units
(the inference needs the whole portfolio), then aggregation, options, and identity.
