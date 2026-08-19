# Known issues

Defects that survived adversarial review and were deliberately left open, with
the evidence. Nothing here is a surprise waiting to be discovered — each was
measured, and most are pinned by a test asserting the current (sometimes wrong)
behaviour so it cannot drift silently.

Two rounds of review ran against §8.5 and §8.6: an independent reviewer tried to
break each module, a second agent fixed what it found, and a third re-reviewed by
mutation testing. Mutation coverage went from 12 of 16 deliberate breakages
*surviving* the suite to 33 of 37 being *killed* (§8.5) and 32 of 34 (§8.6).
Both modules were re-verified against the real 2024 bulk market data.

Severity is about impact on a user of the shipped product, not on code aesthetics.

---

## §8.5 — CUSIP succession (`normalize/identifiers.py`)

### LOW · `classify_changes` restates in the chain's final basis

`identifiers.classify_changes` scales every row by `resolver.share_factor(cusip)`
— the product of factors to the *end* of the succession chain — so a succession
discovered two quarters later would retro-scale a delta already computed for an
earlier boundary. "What did this manager buy last quarter" must not change its
answer because of something that happened afterwards.

**Layer 3 does not use that path.** `derive/deltas.py` builds a resolver scoped
to the boundary and takes the factor as
`share_factor(prev_filed) / share_factor(cur_filed)`, which is invariant to any
edge appended after the boundary. The invariant is pinned by a test that computes
a boundary, adds a later succession and split, recomputes, and asserts every value
is unchanged.

So this is a latent trap in a function nothing currently calls that way, not a
live defect. Anything new that reaches for `classify_changes` needs to scope the
resolver first.

### LOW · SPAC successions cannot be separated from de-SPAC lookalikes

*Downgraded MEDIUM → LOW on 2026-08-19.* The luck has been replaced by a rule.

`SEELOS → QUALIGEN` was never really a contest between a right and a wrong
answer — it was a contest between two candidates for the same successor,
`74754R301`, one of which (`74754R202`) shares that successor's issuer base and
one of which does not. Within `AMBIGUITY_MARGIN` the scores are indistinguishable
by definition, so the detector now prefers the same-issuer candidate: CUSIP 1-6
*is* the issuer, making that pair one company reissuing its own security while
its rival is two companies that merely share holders.

Implemented as a sort bump of exactly one margin — enough to overtake a rival
inside the margin, never enough to overtake one outside it — plus an exclusion
so a cross-issuer rival cannot render a same-issuer pairing ambiguous.

Measured across all eight boundaries before and after: **475 → 476 successions,
+1, nothing lost.** The one addition is Qualigen's real reverse split, which was
previously suppressed alongside the false pair. Contested successors where
exactly one candidate shares the issuer base occur **twice in eight boundaries**,
and the same-issuer candidate is correct in both — once it already wins on
score, once it needed the tie-break.

The honest caveat: n=2 is thin. The justification is structural rather than
statistical — it rests on what CUSIP 1-6 means, not on the sample — and the rule
cannot cost recall, because it only reorders candidates that were already tied
within the margin and already suppressing each other.

The underlying weakness is still real, which is why this stays open rather than
resolved: nothing separates a de-SPAC from a lookalike when *neither* candidate
shares an issuer base, and that is the general case. The tie-break resolves the
sub-case where one does.

On the raw 2024Q3→2024Q4 bulk market the detector accepted 62 successions, of
which two were provably wrong:

| accepted pair | confidence |
|---|---|
| SEELOS `81577F406` → QUALIGEN `74754R301` | 0.6686 |
| NOVA VISION rights `G6759A134` → FUTURE VISION II rights `G37068114` | 0.6742 |

Both clear `MIN_CONFIDENCE` 0.65 by under 0.03. The first also outranks the true
succession `74754R202` → `74754R301` (Qualigen's own reverse split) — though that
one scores 0.5786 and would have been rejected anyway, so the true pair is not
recoverable by re-ranking.

They were left because every rule that separates them from five *genuine* de-SPAC
successions on the same boundary (ACASTI→GRACE, SWIFTMERGE→ALEANNA,
EXCELFIN→BAIRD MEDICAL, THUNDER BRIDGE IV→COINCHECK, PIERIS→PALVELLA) does so by
under one switcher or under 0.01 of name similarity. That is fitting the rule to
the cases. A SPAC completing its merger really is renamed, so "no issuer-name
agreement" cannot be the discriminator.

**Caveat on the module's own docstring:** it states this separation is
*impossible*. That is an overclaim — the honest statement is "not found yet".

*Two of the three named signals were tested 2026-08-18 against eight boundaries
(431 successions). Both fail.*

**Security leg / issue code — does not separate.** The CUSIP's issue characters
are identical between a genuine case and a false one: SWIFTMERGE → ALEANNA is
`11→11` and is real; NOVA VISION → FUTURE VISION II is `13→11` and is not. The
genuine ACASTI (`86→10`) and PIERIS (`20→10`) land on common stock, but so would
plenty of spurious pairs. No rule survives contact.

**Holder-cohort size — separates here, at a ruinous price.** On this boundary it
looks clean: the two false positives carry 9 and 10 switchers, the three genuine
de-SPACs 11, 20 and 23. Raising `MIN_SWITCHERS` from 8 to 11 removes both.
Measured across all eight boundaries it also removes **77 of 431 successions
(17.9%) — and 73 of those 77 have effectively the same issuer name on both
sides**: GALECTO → GALECTO, ORGENESIS → ORGENESIS, PURPLE BIOTECH → PURPLE
BIOTECH. Those are companies reissuing their own identifier after a reverse
split, which is the single most common real succession there is. The trade is
roughly **36 genuine detections lost per false positive removed**. Not viable.

The third signal, issuer CIK linkage, remains untested and is not testable from
this data: a 13F never carries the CIK of the *issuer* of a held security, only
of the filer. It needs a source this project does not have.

**Neither false positive is currently produced**, which is worth knowing and not
worth relying on. On the Layer 2 path SEELOS → QUALIGEN scores 0.6900 — above
`MIN_CONFIDENCE` — and survives only because a competing candidate scores 0.6954
and `AMBIGUITY_MARGIN` suppresses both. That is two wrong answers cancelling, not
a correction: remove the competitor and the false positive is recorded. NOVA
VISION → FUTURE VISION II scores 0.6251 and simply falls below the threshold.
The scores differ from those tabled above (0.6686 / 0.6742) because those were
measured on raw bulk holder counts, before §8.3 affiliate deduplication.

### RESOLVED (not a defect) · the carryover guard is a veto, not a penalty

The concern was that returning `None` rather than reducing confidence would
reject a genuine succession whose successor happens to carry a small unrelated
holder base — "false negative, not a false positive".

*Measured 2026-08-18 by instrumenting the veto across three boundaries.* It
fires on 16, 9 and 7 candidates (against 45, 67 and 60 successions recorded),
so it is not rare. But **0 of those 32 rejected pairs have matching issuer
names**, and every one is a visibly spurious cross-pairing:

```
CIDARA THERAPEUTICS INC      -> QIAGEN NV                 108 switchers
GUESS INC                    -> ATAIBECKLEY INC            53
TREEHOUSE FOODS INC          -> ATAIBECKLEY INC            67
CYBERARK SOFTWARE LTD        -> ASTRAZENECA PLC           395
LAM RESEARCH CORP            -> BLACKROCK INC             808
MASONITE INTL CORP           -> CELESTICA INC              91
```

`ATAIBECKLEY INC` appears eleven times paired with unrelated companies, and
`CELESTICA INC` seven — a newly listed identifier will pair with almost any
delisted one on holder overlap alone. The guard is what stops them, and the
LAM RESEARCH line is the sharpest evidence: the module cites that security as a
*genuine* reissue (116 carryover holders converting at 10.0), and the guard
still correctly rejects BLACKROCK as its successor.

Converting it to a penalty would admit all 32, and `AMBIGUITY_MARGIN` means a
spurious candidate scoring near a real one suppresses both. The theoretical
false negative does not occur in the data; the false positives it prevents do.
Left exactly as it is, now with the measurement on record.

### IMPROVED 2026-08-18 · a shared issuer base is now credited

Not a defect that was fixed, but a signal that was sitting unused. CUSIP
characters 1-6 *are* the issuer; only 7-8 identify the issue. Two identifiers
sharing that base are two securities of one company — a reverse split or a new
class — which is structural rather than heuristic, unlike a name or a holder
overlap. Scoring used the CINS first character but never the issuer base.

Measured across eight boundaries and 431 successions: where the base matches the
issuer name also matches **98.4%** of the time, against 47.8% where it differs.
`BONUS_SAME_ISSUER = 0.10`, weighted above the existing CINS-prefix bonus of
0.07 because it is the stronger evidence.

Swept before choosing, over three boundaries:

| bonus | recorded | added | added with name match | lost |
|---|---|---|---|---|
| 0.00 | 172 | — | — | — |
| 0.05 | 189 | 17 | 14/17 (82%) | 0 |
| 0.10 | 194 | 22 | 18/22 (82%) | 0 |
| 0.15 | 194 | 22 | 18/22 (82%) | 0 |

The gain saturates at 0.10 and nothing is displaced at any level. It buys
recall: genuine same-issuer reissues were clustering just under the gate — SOS
LIMITED, LUXURBAN HOTELS, SOBR SAFE, URBAN ONE, GEOVAX LABS, all name-identical
on both sides, all scoring 0.61–0.64 against `MIN_CONFIDENCE` 0.65.

**Rebuilt across all eight boundaries after the change: 431 → 475
successions, +44 added, 0 lost, and all 44 share an issuer base** — the
mechanism and nothing else. The sweep predicted this on three boundaries and it
held at full scale.

37 of the 44 have a matching issuer name. The other seven are the ones nothing
else would find, because the name evidence argues *against* every one of them:

| | name similarity |
|---|---|
| SILVERSUN TECHNOLOGIES → QXO INC | 0.08 |
| MESA AIR GROUP → REPUBLIC AWYS HLDGS | 0.22 |
| AEROVATE THERAPEUTICS → JADE BIOSCIENCES | 0.32 |
| IKENA ONCOLOGY → IMAGENEBIO | 0.33 |
| PINEAPPLE ENERGY → SUNATION ENERGY | 0.58 |
| HERZFELD CREDIT INCOME → HERZFELD CARIBBEAN BASIN | 0.61 |
| VIRIOS THERAPEUTICS → DOGWOOD THERAPEUTICS | 0.72 |

Each is a reverse merger or rename under an unchanged issuer, the shape where a
name-similarity signal is not merely weak but actively misleading.

The 475 successions now rescue **31,171 manager-positions** across the eight
boundaries — an average of 66 each — that would otherwise read as a sale plus an
unrelated purchase.

A de-SPAC correctly earns nothing here — a blank-cheque company merging into a
target genuinely changes issuer, so the bases differ. **This therefore does not
address the SPAC entry above**, and SEELOS → QUALIGEN is unchanged: the true
pair rises 0.5786 → 0.6786 but the false one sits at 0.6900, still inside
`AMBIGUITY_MARGIN`, so both remain suppressed.

### LOW · known gaps, each documented in the module

- SPAC unit / rights / warrant lines are treated as ordinary equity — the leg is
  not in 13F data.
- A stock-for-stock merger at parity into a lightly held acquirer is undetectable:
  at an exchange ratio of 1.0, converting and not converting produce identical
  share counts.
- Rows with no succession are still passed through the restatement path.
- `AMBIGUITY_MARGIN` is covered in one direction only; widening it to 0.15 costs
  14 of the 62 accepted pairs, at least twelve apparently genuine.
- The real-market tests hardcode bulk window directory names and exact holder
  counts (157/195/114/3 for Teekay). Late amendments will drift these.

---

## §8.6 — split detection (`normalize/splits.py`)

### LOW · stock dividends below 5% are undetectable, by choice

`21/20` and smaller are deliberately outside the candidate space: at the snap
tolerance a 21/20 candidate would claim every median from roughly 1.03 to 1.07,
which is an ordinary quarter of accumulation. Buying that coverage would cost
more than it returns. Pinned by a test asserting the decline.

10%, 12.5%, 20%, 25% and 3-for-2 *are* detected end to end — verified through
the whole pipeline to a verdict, not just at `snap_to_simple_ratio` — and an
accumulation wave at the same scale is refused by the price control.

### LOW · `MAX_OLD_BASIS_SHARE` is a ceiling, not a discriminator — and one threshold serves two populations

*Re-measured 2026-08-18 across eight boundaries (2024-03-31 → 2026-03-31), 115
accepted actions, against the single boundary and 12 actions the original
calibration used.*

The positive class runs:

```
min 0.000   median 0.044   p90 0.118   p95 0.133   p99 0.242   max 0.250
```

So 0.25 rejects **0 of 115** genuine actions — it sits exactly at the ceiling of
the true class, not in the middle of it. Lowering it starts costing real
detections immediately: 0.20 loses one, 0.15 loses five. The earlier framing
("the median of the negative class") described the *negative* side and read as
though recall were suffering; it is not, and the gate does what its own comment
claims — a backstop for the thinly-held case the price column cannot judge,
rather than a filter carrying the census.

The real defect is that **one threshold serves two populations with different
physics**:

| | n | median | max |
|---|---|---|---|
| SPLIT | 108 | 0.043 | **0.174** |
| REVERSE-SPLIT | 7 | 0.160 | **0.250** |

A reverse split cashes out odd lots and sub-round-lot holders, so more of the
base legitimately remains on the pre-boundary count. Forward splits never come
close to 0.25 — the gate is 44% looser than the widest one observed — while
every action actually pressed against it is a reverse split, one of them
(`003009107`, 1-for-6) sitting on 0.250 exactly, with zero margin.

Not acted on, deliberately: n=7 is anecdote by this module's own standard, the
same standard `min_switchers` applies to a cohort. Splitting the threshold by
action type is the right change once enough reverse splits exist to calibrate
one. The negative class was *not* re-measured here — that needs the candidate
stage re-run across all eight boundaries — so no claim is made about how many
false positives a looser forward-split gate would admit.

### LOW · a sub-3-for-1 split cannot reach full confidence

The price term is `min(1, |log r| / log 3)` and `r ≈ 1/f` across a real action,
so a factor below 3 cannot saturate it. A 2-for-1 earns 0.631 of the price
credit, which caps its confidence at 0.889 even with perfect coverage,
clustering and contrast; 3-for-1 and above reach 1.0.

*Corrected 2026-08-18.* This entry previously claimed such splits "earn no
price credit at all" and that the behaviour was "undocumented in the module".
Both were wrong: the credit is 0.631 rather than zero, and the reasoning is
documented at `PRICE_DECISIVE_MOVE`, which cites the real boundary separating
NVDA (0.137) and CMG (0.022) from the 2-for-1s (0.46–0.58).

The cap is also defensible rather than merely tolerated. The price term measures
how *incredible* the do-nothing reading is, and for a 2-for-1 it genuinely is
less incredible — "everyone doubled their position while the price halved" is an
ordinary quarter, whereas the same story at 10x is not. Nor does the cap bite in
practice: acceptance needs 0.5 (`MIN_SPLIT_CONFIDENCE`), so 0.889 clears it
comfortably. Pinned by a test so the curve and this description cannot drift.

### LOW · the price control is bounded, not closed

The new population gate rejects the constructed cases where a coordinated
purchase into an inversely-moving price looked like a split, but the bound is
looser than claimed. A purchase where *every* holder scales by the same factor
while the price moves inversely by exactly that factor is genuinely
indistinguishable from a split using 13F alone — both hypotheses predict identical
share and value columns. Not fixable from this data.

### FIXED 2026-08-18 · `SpanFactor.verified` was blind to the loader's filters

`load_calendar(con, min_confidence=0.9)` against a store holding a detected
10-for-1 at confidence 0.85 yielded a span reported as verified-with-no-split,
reintroducing "an absence you cannot interpret" one level above where it was
fixed.

`SplitCalendar` now records which boundaries a confidence filter withheld an
action from, `SpanFactor.suppressed` reports the ones inside a given span, and
`verified` is False while any are present. Demonstrated on exactly the case
above:

```
min_confidence=0.0   ratio=10.0  covered=True  suppressed=0  verified=True
min_confidence=0.9   ratio=1.0   covered=True  suppressed=1  verified=False
```

Withheld and absent are different claims and now read differently. Suppression
is scoped per CUSIP. Two mutants confirm both the flag and its scoping are
load-bearing.

---

## Layer 3 — fixed after adversarial review

Three reviewers returned `improved-but-flawed` on the delta engine, the
aggregates and the CLI. The following were fixed; each is pinned by a test that
was confirmed to fail when the fix is reverted.

| Defect | Evidence that it mattered | Fix |
|---|---|---|
| The flagship `changes` view ranked a quarter by value change, which price dominates | Berkshire's top row was AMERICAN EXPRESS, `HELD`, **+0 shares**, −$10.2bn; four of the top eight rows moved no shares | Exact decomposition into `position $` and `price $`; ranked on the first. Identity verified to residual 0.0 across all 2,741,561 rows |
| `turnover_proxy` measured price, not turnover, so the §13.2 anti-index filter was inert | BlackRock 0.154 by value vs 0.082 by shares; Tiger Global 0.430 vs 0.563 — the measure inverts index and active books | Added `turnover_shares` (§13.2: share change over mean shares) and repointed the filter and tiebreak |
| Crowding screens returned corporate actions, not conviction | Five of the six largest holder-base falls were M&A; AstraZeneca appeared at −281 and +221 simultaneously from one rename | `corporate_action_suspected` on `mart.crowding`, excluded from screens by default, count disclosed in the output |
| A book that vanished for reporting reasons read as a liquidation | VANGUARD GROUP INC showed a $6.9tn decrease because it filed a 13F-NT | `book_disappeared_reason` names the cause |
| The §8.3 exclusion removed 26.6% of holder relationships invisibly | — | `excluded_holder_count` per security |
| `changes` dropped option legs while its header counted them | Susquehanna: header said 14,613, table showed 7,579 | The header now names the omission |
| `manager` printed `Disclosed None-None days` | — | Routed through `_staleness_line` |
| `manager --db <missing>` raised a raw DuckDB traceback | — | Uses `_open_reader` |
| §8.5 scoping stranded stragglers on every boundary after a rename was detected | CIK 0000312069 filed Teekay's retired CUSIP a year after the change | The guard is now one-sided: an edge detected *later* is still excluded (so a published delta cannot move), but one detected *earlier* stays applicable |
| Screen staleness quoted two outliers as the range | `0-148 days` on 2026Q1, where the 0 was one filer who filed on the quarter end and the median manager sat at 41-130 | Whole-period views report the median and name the full span separately |
| `share_delta` disagreed with `shares - prev_shares_adjusted` by one share on 147 rows | Both derive from one unrounded value — 73,299 × 1.5 is 109,948.5 — and were rounded independently | The delta is derived from the rounded restatement. Identity violations: 0 of 2,741,561 |
| `MIN_SUPPORT_SHARE` and `MIN_SUPPORTING_HOLDERS` survived mutation | With the gates off, a population where 5 of 100 holders cluster on a factor is accepted as a split | Populations built to an exact support count isolate each gate; all three consensus gates now killed |
| No confidence floor on the §8.6 path, so a weak verdict rewrote real positions | FEDERATED HERMES scored 0.394 on a 9/8 shape with 16.7% support; it restated CIK 0001848237's 9,314 shares as 10,478 and called an unchanged position `TRIMMED` | `MIN_SPLIT_CONFIDENCE = 0.5`, and declined verdicts are *named* in the build report rather than silently absent |

**A note on the mutation harness.** Python validates a cached `.pyc` on
(mtime, size), so restoring a mutant of the *same byte length* — `0.0` for `2.0`
— can leave stale bytecode in place. A gate then reports as covered when the run
never used the real source. That happened here: it made a green suite look
broken and briefly hid two live gates. `scripts/mutate.py` clears `__pycache__`
around every run, and every mutation claim in this document was re-verified with it.

**A note on the §8.5 asymmetry.** The scoping guard has to be one-sided, and it
is easy to get wrong in either direction. Requiring `from_period >= prev_period`
as well as `to_period <= period` keeps published answers stable but strands every
straggler. Dropping both lets a rename discovered in Q4 retro-express a delta
published for Q1. Only `to_period <= period` does both jobs, and both wrong
versions are pinned as failing mutations.

**A note on the corporate-action rule.** The first attempt keyed on the *ratio*
of holders lost, which flagged genuine abandonment too. The second keyed on the
value remaining being exactly zero, which missed every real case — the residue
after an acquisition is small but never nil (SYNOVUS $5.85bn → $4,020, CYBERARK
$21.3bn → $376k). The rule that works is *under 1% of the prior value remains*,
and both weaker versions are pinned as failing mutations.

### Still open in Layer 3

The reviewers logged 42 defects. The above are the ones that changed an answer a
user would read. The remainder are mostly untested-but-correct paths — gates that
survive mutation because nothing pins them, rather than gates that are wrong.
The substantive ones left:

- **`highest_conviction` ranks a wide tie.** `top10_weight` is exactly 1.0 for
  any book of ten names or fewer — 878 of 8,736 managers. The tiebreak is now
  book size, which is defensible but arbitrary.

## Cross-cutting

**§8.5 and §8.6 are consumed by Layer 3, not by `normalize/pipeline.py`.** Both
need *two* periods to compare, so they are delta inputs rather than per-period
Layer 2 corrections. `derive/deltas.py` runs both over each boundary: on the
2025-12-31 → 2026-03-31 boundary that was 45 successions rescuing 3,807 rows from
a false exit-plus-new pair, and 11 of 12 detected corporate actions changing
2,365 classifications — the twelfth fell below the confidence floor and is named
in the build report rather than silently dropped.

**A filer reorganising its entities looks like the largest buying in the
file.** Vanguard split VANGUARD GROUP INC ($6,898bn at 2025-12-31) into nine
separate registrants for 2026-03-31. Every position in that book therefore
EXITED under the old CIK and appeared NEW under the new ones. Measured at that
boundary: **$5,957bn of NEW value from three CIKs that did not exist a quarter
earlier — 68.5% of every NEW dollar** — against $6,898bn of matching EXITED. Not
one share was traded.

`derive/deltas.py` does flag it (`manager_absent_from_prev_period_book_is_new_
to_the_record` on all 7,157 rows) and `mart.manager_change.book_disappeared_
reason` records the other side, so the data is honest. What is missing is
*resolution*: nothing links the old CIK to the successors the way §8.5 links a
retired CUSIP to its replacement. This is the same problem one level up, on
managers instead of securities, and it is unsolved.

Crowding screens survive it — three phantom holders against thousands is noise.
Anything ranked by **value** does not: a "biggest new positions" view built from
`mart.position_delta` without filtering that flag is 68.5% wrong at this
boundary. `filingscope holders` marks such rows with `*` and a footnote; any
other consumer must filter the flag itself.

**Roughly 2% of widely held CUSIPs have no ticker, permanently.** Symbols come
from OpenFIGI's US composite (`sources/openfigi.py`), and some securities have no
entry under it: Exxon (`30231G102`) and Honeywell (`438516106`) are both in the
top 70 by holder count and neither resolves. Unfiltered they *do* return
something — `EXMOC` on `CP` for Exxon, `HONEUR`/`HONGBP`/`HONGBX` for Honeywell —
which is why there is no fallback. Those are real symbols on foreign venues and
wrong answers here, and once written into a column called `ticker` nothing can
distinguish them from right ones. A null is the correct output. Closing the gap
needs a second reference source, not a looser filter.

**A ticker is a display attribute, and a mutable one.** Symbols get reassigned
between companies, so a stored ticker is only true as of when it was resolved.
`ref.security_identifier` records `resolved_at` but nothing re-checks it, and a
reassignment would go unnoticed until a re-run. This is the §8.5 problem in a
different costume; it is tolerable only because nothing joins on the ticker.

**Option value basis is often undetermined.** `normalize/options.py` recovers
whether an option row's `value` is premium or notional by comparing it against the
same filing's equity row for that CUSIP. A manager holding options on names it
holds no equity in — Akuna Securities, where options are 99.55% of reported value —
gets `unknown` for every row. Resolving this needs an external price source
(Phase 3), and reporting `unknown` is the correct behaviour until then.
