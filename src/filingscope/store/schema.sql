-- filingscope schema.
--
-- Layer 1 (staging) is as-filed and verbatim: no unit correction, no option
-- segregation, no dedup. Layer 2 (norm) and Layer 3 (mart) are derived and are
-- always safe to DROP and rebuild from the Layer 0 archive.
--
-- Idempotent: safe to run on every connection.

CREATE SCHEMA IF NOT EXISTS staging;
CREATE SCHEMA IF NOT EXISTS norm;
CREATE SCHEMA IF NOT EXISTS mart;
CREATE SCHEMA IF NOT EXISTS ref;
CREATE SCHEMA IF NOT EXISTS meta;

-- ---------------------------------------------------------------------------
-- meta
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS meta.schema_version (
    version      INTEGER  NOT NULL,
    applied_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Ingest bookkeeping: which accessions we have seen, what happened to them, and
-- which parser version produced the staged rows. Reparsing is driven off this.
CREATE TABLE IF NOT EXISTS meta.ingest_log (
    accession      VARCHAR NOT NULL,
    cik            VARCHAR,
    stage          VARCHAR NOT NULL,   -- 'fetch' | 'parse' | 'stage'
    status         VARCHAR NOT NULL,   -- 'ok' | 'skipped' | 'error'
    detail         VARCHAR,
    parse_version  INTEGER,
    source_url     VARCHAR,
    recorded_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Layer 1 — staging. As filed. Never corrected in place.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS staging.filing (
    accession                       VARCHAR PRIMARY KEY,
    cik                             VARCHAR NOT NULL,
    submission_type                 VARCHAR,
    report_type                     VARCHAR,
    period_of_report                DATE,
    filed_at                        DATE,          -- from the EDGAR index, not the filing
    filing_manager_name             VARCHAR,

    is_amendment                    BOOLEAN,
    amendment_no                    INTEGER,
    amendment_type                  VARCHAR,       -- RESTATEMENT | NEW HOLDINGS

    form_13f_file_number            VARCHAR,
    crd_number                      VARCHAR,
    sec_file_number                 VARCHAR,
    provide_info_for_instruction5   BOOLEAN,

    street1                         VARCHAR,
    street2                         VARCHAR,
    city                            VARCHAR,
    state_or_country                VARCHAR,
    zip_code                        VARCHAR,

    signature_name                  VARCHAR,
    signature_title                 VARCHAR,
    signature_phone                 VARCHAR,
    signature_city                  VARCHAR,
    signature_state                 VARCHAR,
    signature_date                  DATE,

    other_included_managers_count   INTEGER,
    table_entry_total               INTEGER,       -- checksum: expected row count
    table_value_total               BIGINT,        -- checksum: expected value sum
    is_confidential_omitted         BOOLEAN,       -- positions are being withheld

    source_url                      VARCHAR,
    infotable_url                   VARCHAR,
    parse_version                   INTEGER NOT NULL,
    ingested_at                     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- No secondary indexes here by design. DuckDB is columnar with per-row-group
-- zone maps, so equality and range scans on these tables are already pruned;
-- ART indexes mainly serve constraint enforcement and point lookups. Measured on
-- the full two-quarter store, 14 secondary indexes cost 0.55 GB (30% of the
-- file) and returned 1.0-1.1x on the hot queries -- i.e. nothing. The primary
-- keys stay: those are the dedup guarantee, not a speed bet. Re-measure before
-- adding one back, and only add it with the number attached.

-- Affiliated managers named on the filing. Infotable rows reference the
-- summary-page list by sequence number; the cover-page list is separate and
-- numbered independently, hence `origin`.
CREATE TABLE IF NOT EXISTS staging.other_manager (
    accession             VARCHAR NOT NULL,
    origin                VARCHAR NOT NULL,   -- 'summary' | 'cover'
    sequence_number       INTEGER,
    name                  VARCHAR,
    form_13f_file_number  VARCHAR,
    cik                   VARCHAR,
    PRIMARY KEY (accession, origin, sequence_number, name)
);

-- One row per infotable line. (accession, cusip) is deliberately NOT unique:
-- a manager filing for several sub-advisers reports the same security once per
-- discretion/other-manager combination.
CREATE TABLE IF NOT EXISTS staging.holding (
    accession              VARCHAR NOT NULL,
    row_num                INTEGER NOT NULL,
    name_of_issuer         VARCHAR,
    title_of_class         VARCHAR,
    cusip                  VARCHAR,
    figi                   VARCHAR,
    value_raw              BIGINT,        -- as filed; units NOT corrected here
    ssh_prnamt             BIGINT,
    ssh_prnamt_type        VARCHAR,       -- SH | PRN
    put_call               VARCHAR,       -- Put | Call | NULL
    investment_discretion  VARCHAR,       -- SOLE | DFND | OTR
    other_manager          VARCHAR,       -- raw, e.g. '2,4,11'
    voting_sole            BIGINT,
    voting_shared          BIGINT,
    voting_none            BIGINT,
    parse_version          INTEGER NOT NULL,
    ingested_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (accession, row_num)
);


-- Per-filing checksum outcome. Recorded at stage time so a bad filing is
-- visible without reparsing, and so the filing-quality score has an input.
CREATE TABLE IF NOT EXISTS staging.filing_check (
    accession            VARCHAR PRIMARY KEY,
    rows_parsed          INTEGER,
    entry_total_declared INTEGER,
    entry_total_matches  BOOLEAN,
    value_sum_parsed     HUGEINT,
    value_total_declared BIGINT,
    value_total_matches  BOOLEAN,
    warnings             VARCHAR[],
    checked_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
