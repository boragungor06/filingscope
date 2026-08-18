# filingscope

An SEC EDGAR institutional-holdings engine: ingests Form 13F from primary sources,
corrects the data-quality traps that silently produce wrong numbers, classifies which
managers actually take risk, and serves the result through a CLI, a read-only JSON API,
an MCP server, and static Parquet/JSON snapshots.

Built to be embedded in someone else's website without assuming anything about their
stack. See `docs/INTEGRATION.md` for the consumer-facing contract.

---

## What this data is — read before building on it

Form 13F gives you **long US equity positions, quarterly, 45–134 days stale, with no
cost basis and no shorts.** That is roughly 30–60% of a typical hedge fund's actual
risk, and for a macro or credit fund it can be near zero.

Not visible in 13F: short positions, cash, leverage, bonds, derivatives, FX,
non-US-listed equities, private holdings, and any position opened and closed inside a
single quarter.

Every response from this engine carries staleness and coverage metadata. Surfacing it is
a correctness requirement, not a display option.

**Nothing here is investment advice.**

---

## Quick start

```bash
uv sync
cp .env.example .env      # then set FILINGSCOPE_SEC_USER_AGENT
uv run pytest
```

The SEC blocks requests without a declared User-Agent carrying a contact email, and
throttles IPs above ~10 requests/second. Both are enforced centrally in
`sources/sec_client.py`; no other module issues HTTP to sec.gov.

---

## Architecture

Four layers. The critical property: **Layer 2 is fully rebuildable from Layer 0.**
Parser bugs surface for months and amendments trickle in for six months after each
quarter, so reprocessing is a routine command, not a migration.

| Layer | Contents |
|---|---|
| 0 `data/raw/` | Every fetched byte, keyed by URL. Never re-fetched. |
| 1 `staging.*` | One row per infotable line, as filed, verbatim. |
| 2 `norm.*` | Units corrected, options segregated, CUSIP→entity, amendments replayed, affiliates deduped. |
| 3 `mart.*` | Deltas, weights, concentration, crowding, classification scores, quality flags. |

## Try it

```bash
uv sync
cp .env.example .env          # set FILINGSCOPE_SEC_USER_AGENT to "<name> <email>"

uv run python scripts/why_this_matters.py   # each correction changing a real answer
uv run pytest -q -m "not network"
```

Then load a quarter and look at it:

```bash
uv run filingscope backfill --period 2026-03-31   # ~9s, the whole ~11,800-filer universe
uv run filingscope build     --period 2026-03-31   # ~250s
uv run filingscope deltas    --period 2026-03-31   # ~320s, needs the prior quarter loaded

uv run filingscope manager 1067983                 # Berkshire's book
uv run filingscope changes 1067983                 # how it differs from last quarter
uv run filingscope screen most-increased           # what more managers reported
```

A 13F names securities by CUSIP and nothing else, so symbols have to be resolved
before anything can be looked up the way a person would ask for it:

```bash
uv run filingscope tickers                         # CUSIP -> ticker, resumable
uv run filingscope holders AAPL                    # who reported holding it
uv run filingscope holders 037833100               # CUSIP always works
```

Unresolved securities stay blank rather than being filled from a foreign
listing. Asked without that filter, OpenFIGI answers "what ticker is Exxon" with
`EXMOC` and "what ticker is Honeywell" with `HONEUR` — real symbols on some
venue, wrong answers here, and indistinguishable from right ones once stored.
See `sources/openfigi.py`.

## Look at it in a browser

`docs/console.html` is a single self-contained page — data inlined, no backend,
no network — for seeing what the corrections actually do on real filings. It is
generated rather than committed, so build it after a rebuild:

```bash
uv run python scripts/export_console.py    # curated slice -> data/viz.json
uv run python scripts/build_console.py     # inline it -> docs/console.html
open docs/console.html
```

It exports a curated set of managers, not the whole store. 10,648 managers and
2.4M positions is not something a browser should be asked to hold, and the page
exists to show the corrections changing real answers rather than to be the
product.

## Using it from something else

Four ways in, described in **[`docs/INTEGRATION.md`](docs/INTEGRATION.md)**:

```bash
uv run filingscope export --out dist    # Parquet + JSON; a site reads these, no backend
uv run filingscope serve                # read-only JSON API, schema at /openapi.json
uv run filingscope mcp                  # MCP tools for an agent  (uv sync --extra mcp)
```

`docs/INTEGRATION.md` also lists the UI elements that are not optional — the
staleness window, the coverage caveat, the option-value basis — because dropping
one turns a true number into a misleading one.

## Why value change is not trading

Berkshire's Apple position across two quarters:

```
2025-12-31   227,917,808 sh   $61,961,735,283
2026-03-31   227,917,808 sh   $57,843,260,493
```

Not one share traded — the $4.1bn fall is entirely Apple's price. Diffing *value*
reports a sale that never happened; only split-adjusted *share* counts reveal a
trade. Everything in `derive/` exists to keep that distinction intact.

## Status

All four layers complete and verified at full scale on two real quarters
(2025Q4 and 2026Q1, ~23,100 filings / 7.3M staged holdings).

Layer 2 reconciles exactly on 2026Q1:

```
3,321,967 staged − 82,694 correctly superseded = 3,239,273 resolved
```

with the amendment-replay identity holding for all 10,648 manager-quarters.

Layer 3 covers the 2025-12-31 → 2026-03-31 boundary: 2,741,561 position deltas,
45 CUSIP successions rescuing 3,807 rows that would otherwise read as
sold-and-rebought, and 11 of 12 detected corporate actions applied (one declined
for sitting below the cross-manager confidence floor — declining is recorded, not
silent). The value decomposition

```
value change = share change × later price + shares held × price move
```

closes to a residual of 0.0 across all 2,741,561 rows.

Open defects and their evidence: `docs/KNOWN-ISSUES.md`.
Working on this codebase: `AGENTS.md`.
