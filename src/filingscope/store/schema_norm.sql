-- Layer 2 (norm) and Layer 3 (mart) schema.
--
-- Kept separate from schema.sql on purpose. staging is durable and expensive to
-- rebuild (it costs an EDGAR crawl); everything here is cheap, derived, and
-- DROPPABLE. `filingscope rebuild` drops these and recomputes them from staging,
-- which is a routine operation rather than a migration, because normalisation
-- bugs surface for months and amendments keep arriving for years after a quarter
-- closes.
--
-- Idempotent: safe to run on every connection.

CREATE SCHEMA IF NOT EXISTS norm;
CREATE SCHEMA IF NOT EXISTS mart;

-- One resolved manager-quarter: the outcome of replaying every filing and
-- amendment for a (cik, period) and correcting the value scale.
CREATE TABLE IF NOT EXISTS norm.manager_period (
    cik                       VARCHAR NOT NULL,
    period                    DATE    NOT NULL,
    manager_name              VARCHAR,
    filed_at                  DATE,

    -- Which filings produced this, and which one a naive "latest filing wins"
    -- pipeline would have used. Kept so an amendment bug is visible rather than
    -- silent.
    effective_accession       VARCHAR,
    source_accessions         VARCHAR[],
    amendment_actions         VARCHAR[],

    -- §8.1
    value_scale               INTEGER,   -- 1 = dollars, 1000 = thousands
    scale_method              VARCHAR,   -- empirical | convention | insufficient-data
    scale_confidence          DOUBLE,
    scale_contradicts_convention BOOLEAN,

    -- Values in whole dollars after scale correction. Equity and options are
    -- reported separately and never summed into one headline number (§8.4).
    equity_value_usd          HUGEINT,
    option_value_usd          HUGEINT,
    total_value_usd           HUGEINT,
    declared_value_total      BIGINT,    -- tableValueTotal, as filed

    equity_position_count     INTEGER,
    option_position_count     INTEGER,
    row_count                 INTEGER,

    -- §8.3 — true when another filer's report already includes these holdings,
    -- so this row must be excluded from cross-manager aggregates.
    is_covered_by_affiliate   BOOLEAN,
    covered_by                VARCHAR[],

    -- §16 — disclosure latency, as a first-class field.
    staleness_days_min        INTEGER,
    staleness_days_max        INTEGER,

    is_confidential_omitted   BOOLEAN,
    is_notice_only            BOOLEAN,
    quality_flags             VARCHAR[],
    built_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (cik, period)
);

-- No secondary indexes here by design. DuckDB is columnar with per-row-group
-- zone maps, so most scans are already pruned; ART indexes mainly serve
-- constraint enforcement and point lookups. Measured on the full two-quarter
-- store (4.75M positions), 14 secondary indexes cost 0.55 GB -- 30% of the file
-- -- and returned 1.0-1.1x on every hot query but one.
--
-- The exception, recorded so it is not rediscovered the hard way: a lookup by
-- cusip went 0.9ms -> 2.09ms without `position_cusip`. `cusip` is unsorted, so
-- zone maps cannot prune it and the query degrades into a full column scan. At
-- two quarters that is 1.2ms and not worth 0.55 GB, but it grows linearly with
-- row count -- roughly 10ms by ten quarters. If one index ever comes back, it is
-- this one, and the trigger is the row count, not a hunch.
--
-- The primary keys stay regardless: those are the dedup guarantee, not a speed
-- bet. Re-measure before adding any index, and only add it with the number.

-- One position per manager-quarter-security-leg.
--
-- `leg` rather than a nullable put_call so the primary key has no NULLs, and so
-- that "equity" is an explicit value rather than the absence of one. Option legs
-- are separate rows and are never merged with the equity leg.
CREATE TABLE IF NOT EXISTS norm.position (
    cik                    VARCHAR NOT NULL,
    period                 DATE    NOT NULL,
    cusip                  VARCHAR NOT NULL,
    leg                    VARCHAR NOT NULL,   -- EQUITY | PUT | CALL

    issuer_cusip6          VARCHAR,
    issue_code             VARCHAR,
    display_name           VARCHAR,
    issuer_name            VARCHAR,
    title_of_class         VARCHAR,

    shares                 BIGINT,
    value_usd              HUGEINT,
    -- Weight within the equity book only. Options have no weight: their `value`
    -- is inconsistently premium or notional, so a weight computed from it is
    -- not comparable to an equity weight.
    weight                 DOUBLE,

    row_count              INTEGER,            -- sub-adviser lots summed into this
    implied_price          DOUBLE,
    option_value_basis     VARCHAR,            -- notional | premium | contracts-suspected | unknown

    discretions            VARCHAR[],
    other_manager_seqs     INTEGER[],
    voting_sole            BIGINT,
    voting_shared          BIGINT,
    voting_none            BIGINT,

    cusip_check_digit_ok   BOOLEAN,
    quality_flags          VARCHAR[],

    PRIMARY KEY (cik, period, cusip, leg)
);


-- Security master assembled from what filers actually reported, keyed on the
-- only real identifier in a 13F.
CREATE TABLE IF NOT EXISTS norm.security (
    cusip                  VARCHAR PRIMARY KEY,
    issuer_cusip6          VARCHAR,
    issue_code             VARCHAR,
    display_name           VARCHAR,
    issuer_name            VARCHAR,
    title_of_class         VARCHAR,
    name_variants          VARCHAR[],
    check_digit_ok         BOOLEAN,
    first_seen_period      DATE,
    last_seen_period       DATE,
    holder_count           INTEGER,
    quality_flags          VARCHAR[]
);


-- ---------------------------------------------------------------------------
-- Layer 3 (mart) — quarter-over-quarter change.
--
-- This is the layer that answers "what did they buy and sell", which a 13F only
-- supports by inference: the form is a snapshot with no trade dates, so every
-- row here is a DIFFERENCE BETWEEN TWO SNAPSHOTS, not an observed transaction.
-- The position could have been built or unwound on any day between them, and a
-- position opened and closed inside one quarter is invisible entirely.
--
-- Two corrections have to land before a difference means anything:
--   §8.6  a 10-for-1 split makes every holder look like they bought 9x more
--   §8.5  a CUSIP change looks like a full exit plus a brand-new position
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS mart.position_delta (
    cik                    VARCHAR NOT NULL,
    period                 DATE    NOT NULL,   -- the later snapshot
    prev_period            DATE    NOT NULL,   -- the earlier one
    cusip                  VARCHAR NOT NULL,   -- identity as of `period`
    leg                    VARCHAR NOT NULL,   -- EQUITY | PUT | CALL

    issuer_cusip6          VARCHAR,
    display_name           VARCHAR,

    -- §8.5. When the security was renamed between the two snapshots, the
    -- earlier side was filed under a different CUSIP. Recording it keeps the
    -- resolution auditable rather than silently rewriting history.
    prev_cusip             VARCHAR,
    is_identity_change     BOOLEAN NOT NULL DEFAULT FALSE,
    succession_confidence  DOUBLE,

    -- §8.6. The factor for THIS boundary only — deliberately not the product
    -- along a succession chain. A delta already published for Q1->Q2 must not
    -- change because a further corporate action is discovered in Q4; deltas are
    -- expressed in the share basis current at their own boundary.
    split_factor           DOUBLE NOT NULL DEFAULT 1.0,
    split_confidence       DOUBLE,

    prev_shares_raw        BIGINT,   -- as filed in the earlier quarter
    prev_shares_adjusted   BIGINT,   -- restated into this boundary's basis
    shares                 BIGINT,   -- as filed in the later quarter
    share_delta            BIGINT,   -- shares - prev_shares_adjusted
    share_delta_pct        DOUBLE,

    prev_value_usd         HUGEINT,
    value_usd              HUGEINT,
    value_delta_usd        HUGEINT,

    prev_weight            DOUBLE,
    weight                 DOUBLE,
    weight_delta           DOUBLE,

    classification         VARCHAR NOT NULL,  -- NEW | ADDED | HELD | TRIMMED | EXITED
    -- What a naive engine reading raw share counts would have concluded. Kept
    -- so the corrections are demonstrable rather than asserted, and so a
    -- disagreement is queryable.
    raw_classification     VARCHAR,
    is_split_corrupted     BOOLEAN NOT NULL DEFAULT FALSE,

    quality_flags          VARCHAR[],
    built_at               TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (cik, period, cusip, leg)
);


-- One row per manager-quarter: how the book moved, and how concentrated it is.
-- Concentration and turnover are two of the §13.2 Tier B classification signals.
CREATE TABLE IF NOT EXISTS mart.manager_change (
    cik                    VARCHAR NOT NULL,
    period                 DATE    NOT NULL,
    prev_period            DATE,

    new_count              INTEGER NOT NULL DEFAULT 0,
    added_count            INTEGER NOT NULL DEFAULT 0,
    held_count             INTEGER NOT NULL DEFAULT 0,
    trimmed_count          INTEGER NOT NULL DEFAULT 0,
    exited_count           INTEGER NOT NULL DEFAULT 0,

    bought_value_usd       HUGEINT,
    sold_value_usd         HUGEINT,

    -- Turnover proxy: sum |value change| / average portfolio value. Index funds
    -- sit near zero outside rebalance windows (§13.2).
    turnover_proxy         DOUBLE,

    top10_weight           DOUBLE,
    hhi                    DOUBLE,      -- sum of squared weights
    effective_positions    DOUBLE,      -- 1 / hhi
    position_count         INTEGER,

    split_corrupted_count  INTEGER NOT NULL DEFAULT 0,
    identity_change_count  INTEGER NOT NULL DEFAULT 0,
    quality_flags          VARCHAR[],
    built_at               TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (cik, period)
);

-- Per-security crowding: how many managers hold it, and how that moved.
-- Affiliate-covered filers are excluded upstream so a parent and its
-- sub-adviser are not counted as two holders of the same shares (§8.3).
CREATE TABLE IF NOT EXISTS mart.crowding (
    cusip                  VARCHAR NOT NULL,
    period                 DATE    NOT NULL,
    prev_period            DATE,
    issuer_cusip6          VARCHAR,
    display_name           VARCHAR,

    holder_count           INTEGER NOT NULL DEFAULT 0,
    prev_holder_count      INTEGER NOT NULL DEFAULT 0,
    holder_delta           INTEGER NOT NULL DEFAULT 0,

    buyers                 INTEGER NOT NULL DEFAULT 0,  -- NEW + ADDED
    sellers                INTEGER NOT NULL DEFAULT 0,  -- TRIMMED + EXITED
    new_holders            INTEGER NOT NULL DEFAULT 0,
    exiting_holders        INTEGER NOT NULL DEFAULT 0,

    value_usd              HUGEINT,
    value_delta_usd        HUGEINT,
    shares_delta           BIGINT,
    built_at               TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (cusip, period)
);


-- ---------------------------------------------------------------------------
-- Layer 3 migrations. `CREATE TABLE IF NOT EXISTS` above does not widen a table
-- that already exists, so columns added after a store was first built arrive
-- here. `ADD COLUMN IF NOT EXISTS` is idempotent, so this stays safe to run on
-- every connection.
-- ---------------------------------------------------------------------------

-- A crowding row for a security that a corporate action moved, split or retired
-- is not a change in conviction, and presenting it as one is how a screen ends
-- up reporting "500 managers exited" for a company that was simply acquired. On
-- the 2026Q1 boundary five of the six largest holder-base falls were M&A, and
-- AstraZeneca appeared on both screens at once: -281 under the retired
-- identifier and +221 under its successor, from a single event.
ALTER TABLE mart.crowding ADD COLUMN IF NOT EXISTS retired_into VARCHAR;
ALTER TABLE mart.crowding ADD COLUMN IF NOT EXISTS succeeded_from VARCHAR;
ALTER TABLE mart.crowding ADD COLUMN IF NOT EXISTS corporate_action_suspected BOOLEAN;
ALTER TABLE mart.crowding ADD COLUMN IF NOT EXISTS corporate_action_reason VARCHAR;

-- How many holder relationships the §8.3 affiliate exclusion removed, so a
-- consumer can see the size of the correction instead of inferring it. The
-- exclusion is right — a parent and its sub-adviser report the same shares — but
-- on 2026Q1 it removes 26.6% of all holder relationships, and an unsigned
-- number that large should never be invisible.
ALTER TABLE mart.crowding ADD COLUMN IF NOT EXISTS excluded_holder_count INTEGER;

-- Turnover, done the way §13.2 specifies it rather than the way §11 does.
--
--   §11    sum |change in reported VALUE| / average book value
--   §13.2  sum |change in SHARES| / average shares, split-adjusted
--
-- Only the second is a turnover measure. The first moves when the market moves:
-- a manager who changed no share count still scores their book's price return,
-- so using it as the index-fund discriminator §13.2 asks for makes the filter
-- inert. Both are kept, named for what they are.
ALTER TABLE mart.manager_change ADD COLUMN IF NOT EXISTS turnover_shares DOUBLE;
ALTER TABLE mart.manager_change ADD COLUMN IF NOT EXISTS position_change_usd HUGEINT;
ALTER TABLE mart.manager_change ADD COLUMN IF NOT EXISTS price_change_usd HUGEINT;

-- A manager whose entire book vanishes because they stopped filing, filed a
-- 13F-NT, or became affiliate-covered is a reporting change, not a liquidation.
-- Without this, VANGUARD GROUP INC reads as a $6.9tn decrease.
ALTER TABLE mart.manager_change ADD COLUMN IF NOT EXISTS book_disappeared_reason VARCHAR;
