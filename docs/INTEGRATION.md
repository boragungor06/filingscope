# Integrating filingscope

Written for the agent or developer wiring this into a website. It assumes nothing
about your stack.

Start here, then read `AGENTS.md` if you need to change the engine itself, and
`docs/KNOWN-ISSUES.md` before you trust any number to the last decimal.

---

## 1. What this data is, before you render any of it

Form 13F gives you **long US equity positions, quarterly, 45–134 days stale, with
no cost basis and no shorts.** That is roughly 30–60% of a typical hedge fund's
actual risk, and near zero for a macro or credit fund.

Not visible, at all:

- short positions, cash, leverage, borrowings
- bonds, loans, FX, swaps, CFDs
- non-US-listed equities, private and pre-IPO holdings
- any position opened *and* closed inside one quarter

A 13F is a **snapshot with no trade dates**. Nothing in this dataset is an
observed transaction. A position whose reported size grew could have grown on any
day between two quarter ends.

Copy-paste disclosure, which every API response and JSON file also carries:

> Long US equity positions from SEC Form 13F, disclosed 45–134 days after the
> quarter they describe. No short positions, cash, leverage, bonds or non-US
> listings. Changes are differences between two filings, not observed trades.
> Not investment advice.

---

## 2. Pick an integration

| | You get | You run | Best when |
|---|---|---|---|
| **A. Static files** | Parquet + JSON on disk | nothing | A site that rebuilds when data changes. **Start here.** |
| **B. HTTP API** | JSON over HTTP, OpenAPI schema | one process | You need live queries or arbitrary filters |
| **C. In-process** | Python function calls | nothing | Your backend is already Python |
| **D. MCP** | Tools for an agent | one process | Claude Code should query this during research |

### A. Static files — no backend

```bash
uv run filingscope export --out dist --period 2026-03-31
```

```
dist/
  manifest.json           what was exported, and a snapshot_version to gate on
  managers.json           index: cik, name, value, position count  (~1.4 MB)
  managers/<cik>.json     one page payload per manager             (~130 KB each)
  manager_period.parquet  every manager-quarter                    (~0.8 MB)
  position.parquet        every position                           (~114 MB)
  position_delta.parquet  every quarter-over-quarter difference    (~184 MB)
  crowding.parquet  manager_change.parquet  security.parquet
```

Sizes are for one real quarter (10,648 managers, 2.4M positions).

The JSON files are **page payloads, not archives**: capped at 250 rows with the
full counts alongside, because BlackRock's 5,606 positions in one uncompressed
file is 5 MB a browser must parse before painting anything. A page showing the
top N must say so — use `totals.positions`, not `positions.length`.

```ts
// Next.js, build time. No backend, no runtime dependency on this project.
import index from "@/dist/managers.json";

export async function generateStaticParams() {
  return index.managers.map((m) => ({ cik: m.cik }));
}

export default async function Page({ params }: { params: { cik: string } }) {
  const fund = await import(`@/dist/managers/${params.cik}.json`);
  return <Fund data={fund} />;   // fund.disclosure is already in the payload
}
```

For the full tables, query the Parquet directly — DuckDB, pandas, polars, Arrow
and every warehouse read it:

```sql
SELECT display_name, sum(value_usd) AS held
FROM 'dist/position.parquet'
WHERE leg = 'EQUITY'
GROUP BY 1 ORDER BY held DESC LIMIT 20;
```

**Check `manifest.json.snapshot_version` in your build.** It exists so a renamed
column fails your build loudly instead of being read as `undefined`.

### B. HTTP API

```bash
uv run filingscope serve --host 0.0.0.0 --port 8000
```

Read-only by construction — the connection is opened `read_only=True`, so no
route can write. DuckDB is single-writer/many-reader, so a nightly rebuild can
run against the same file while this keeps serving.

```
GET /health
GET /meta/coverage                    what is loaded, and what it omits
GET /managers                         ?q= &max_positions= &min_equity_usd= &exclude_affiliate_covered=
GET /managers/{cik}                   profile + positions
GET /managers/{cik}/changes           quarter-over-quarter differences
GET /securities/{cusip}/holders       who reported it
GET /screens/crowding                 ?direction=increased|decreased
GET /openapi.json
```

Generate types rather than hand-writing them:

```bash
npx openapi-typescript http://localhost:8000/openapi.json -o src/filingscope.d.ts
```

The response models are declared, not inferred, so this produces real types and
breaks loudly when the schema changes.

### C. In-process (Python backend)

```python
from datetime import date
from filingscope.store.db import connect
from filingscope.derive import aggregates

con = connect("data/filingscope.duckdb", read_only=True)
for row in aggregates.most_increased(con, date(2026, 3, 31), limit=20):
    ...
```

### D. MCP

```bash
uv sync --extra mcp
uv run filingscope mcp        # stdio
```

Tools: `search_managers`, `get_manager`, `get_changes`, `get_security_holders`,
`coverage`. Each returns text that carries its own caveats, because an agent
quotes what it is handed.

---

## 3. Keeping it current

13F deadlines are **45 days after** each quarter end — mid-February, mid-May,
mid-August, mid-November. Amendments then arrive for months; the 2026Q1 bulk
window contains late filings for periods going back to 2024.

```bash
uv run filingscope backfill --period 2026-06-30 --refresh   # re-reads SEC, ~9s ingest
uv run filingscope build     --period 2026-06-30            # ~250s
uv run filingscope deltas    --period 2026-06-30            # ~320s, needs the prior quarter
uv run filingscope export    --out dist                     # ~85s
```

**`--refresh` is not optional on a scheduled run.** Layer 0 is keyed on URL and
never re-fetches — that is what makes rebuilds free — but the SEC's dataset
*listing* is a URL too. Without `--refresh`, a second run consults the listing as
it looked on the first run: a quarter published since then is invisible, and a
quarter already loaded never picks up the amendments that arrive for months
afterwards. The job runs, reports success, and changes nothing.

Use it the other way round for a rebuild. Reprocessing after a parser fix should
*not* pass `--refresh`: replaying the bytes already in Layer 0 is the point, and
it needs no network at all.

Every step is idempotent — re-running replaces rather than duplicates.

Nothing here schedules itself. There is no daemon and no built-in cron; wire it
up with whatever your host provides. A filing deadline is the only moment the
data can change, so daily is generous:

`refresh.sh` — the most recent *completed* quarter, derived so it never needs a
quarterly edit (`date -d` is avoided deliberately: it is GNU-only and breaks on
macOS and Alpine):

```bash
#!/usr/bin/env bash
set -euo pipefail
cd /srv/filingscope
Q=$(python3 -c "import datetime as d,calendar as c;t=d.date.today();\
q=(t.month-1)//3;y=t.year-(q==0);m=12 if q==0 else q*3;\
print(d.date(y,m,c.monthrange(y,m)[1]))")

uv run filingscope backfill --period "$Q" --refresh
uv run filingscope build    --period "$Q"
uv run filingscope deltas   --period "$Q"
uv run filingscope tickers  --period "$Q"     # new quarter, new securities
uv run filingscope export   --out /srv/www/dist
```

`tickers` resolves only what it has not already seen, so on a steady quarter it
is a handful of requests. It is safe to interrupt and safe to omit -- everything
still works with null symbols, there is just nothing to search by.

```cron
0 6 * * *  /srv/filingscope/refresh.sh >> /var/log/filingscope.log 2>&1
```

`set -e` matters here: without it a failed `backfill` still lets `export`
run, and the site republishes stale data while the log records a success.

Check `filingscope status` after a run: the `deltas` column for the newest period
is 0 until `deltas` has been run against a loaded prior quarter.

**Requires `FILINGSCOPE_SEC_USER_AGENT="<name> <email>"`.** The SEC blocks
requests without a declared contact and throttles above ~10 req/s. If you run
several processes on one IP, lower `FILINGSCOPE_SEC_RATE_LIMIT_PER_SEC` — the
ceiling is per IP, not per process.

Deployment is deliberately open: the same Docker image runs as a one-shot job or
a long-lived service.

```bash
docker build -t filingscope .
docker run -v fs:/data -e FILINGSCOPE_SEC_USER_AGENT="you you@example.com" \
  filingscope backfill --period 2026-03-31
docker run -v fs:/data -p 8000:8000 filingscope serve --host 0.0.0.0
```

---

## 4. Required UI elements

These are correctness features. Dropping one turns a true number into a
misleading one.

**Staleness, on every position row.** Use `staleness_days_min/max`. Never print
the filing date as though it were a trade date:

> Executed between 1 Jan and 31 Mar · disclosed 15 May · 45–134 days stale

**Coverage, on every manager page.** Say what the 13F does not contain. See §1.

**Never say "bought" or "sold".** The vocabulary is *increased* / *decreased* /
*NEW* / *ADDED* / *HELD* / *TRIMMED* / *EXITED*. No trade was observed.

**Separate a position change from a price move.** Every change row carries
`position_change_usd` and `price_change_usd`, which sum exactly to the reported
value change:

```
value change  =  share change × later price  +  shares held × price move
                 (the manager's book differs)   (the market re-marked it)
```

Rank on `position_change_usd`. Ranking on the sum ranks a quarter by the market:
Berkshire's largest reported change in 2026Q1 was American Express at −$10.2bn
across a share count that **did not move**, and 378,666 rows in that boundary
carry $0.40tn of pure re-marking.

**Mark option legs.** `leg` is `EQUITY`, `PUT` or `CALL`. An option's `weight` is
`null` on purpose — its reported value is inconsistently the premium or the
notional of the underlying, so it is not comparable. Show `option_value_basis`.
Susquehanna reports $816bn of option value against a $77bn equity book; that is
exposure, not capital.

**Exclude affiliate-covered filers from any cross-manager total.**
`is_covered_by_affiliate` is true when another filer's report already includes
those holdings — 2,788 of 10,648 managers in 2026Q1. Counting both counts the
same shares twice. A covered manager is still valid on its own page.

**Surface `quality_flags`.** They say when a filing withheld positions, when
values needed unit correction, when a correction changed a verdict.

**"Not investment advice", on every view.**

---

## 5. Things that will bite you

- **`nameOfIssuer` is not an identifier.** "ALPHABET INC" is one spelling over
  two securities (Class A `02079K305`, Class C `02079K107`). Group on `cusip`
  for a tradeable line, `issuer_cusip6` for economic exposure. Never on the name.
- **`tableValueTotal` is not AUM.** It is the 13(f)-eligible long equity sleeve.
  A 60%-cash fund looks identical to a fully invested one.
- **A holder base emptying is usually a corporate action.** Crowding rows carry
  `corporate_action_suspected`; screens exclude them by default. Five of the six
  largest holder-base falls in 2026Q1 were acquisitions.
- **Do not sell speed.** 13Fs drop at 4pm ET on the deadline and machines reprice
  named stocks in after-hours. Retail alerting always arrives after the move.
- **Never scrape WhaleWisdom, Fintel, Dataroma, Stockcircle or HedgeFollow.**
  Their terms prohibit it. SEC EDGAR is public domain; everything here comes from
  it directly.
- **Filter `manager_absent_from_prev_period_book_is_new_to_the_record` out of
  any value ranking.** When a manager files no book in the previous quarter,
  every position it reports is NEW by construction rather than by trading, and
  fund families reorganise their registrants regularly. Vanguard did into
  2026-03-31: three new CIKs, **68.5% of all NEW dollars at that boundary**,
  zero shares traded. Holder-count screens shrug this off; a "biggest new
  positions" page built on raw `mart.position_delta` is dominated by it.
- **A null `ticker` means unresolved, not "no ticker".** Symbols come from
  OpenFIGI and are attached for display only; `cusip` is the join key and always
  will be. Roughly 2% of widely held CUSIPs have no US composite listing there,
  and those stay null on purpose: asked without that filter, OpenFIGI answers
  "Exxon" with `EXMOC` and "Honeywell" with `HONEUR`. Render a blank, never a
  fallback symbol, and never key anything on the ticker — they get reassigned
  between companies, which is the same class of problem §8.5 exists for.
- **`data/` does not ship.** It is gitignored and rebuildable. A fresh clone has
  an empty store until you run `backfill` and `build`, which is why option A
  exists — ship the export, not the database.

---

## 6. Verifying you wired it up right

Reconcile a period, the way the engine's own tests do:

```sql
-- staged rows, minus rows a restatement superseded, must equal resolved rows
SELECT
  (SELECT count(*) FROM 'dist/position.parquet')                    AS positions,
  (SELECT sum(equity_position_count) FROM 'dist/manager_period.parquet') AS declared;
```

Spot-check one manager you can verify by hand. Berkshire (CIK 1067983) is
publicly cross-checked: 2026Q1 is 29 positions, $263,095,703,570, Apple at
227,917,808 shares. If your page shows something else, the wiring is wrong before
the data is.
