"""Write parsed filings into Layer 1, and check them against their own checksums.

Staging is idempotent and keyed on accession: re-staging a filing replaces its
rows rather than appending. That is what makes a full reparse from the Layer 0
archive a safe, repeatable operation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import duckdb

from filingscope.parse.coerce import is_wellformed_cusip
from filingscope.parse.models import PARSE_VERSION, Filing, Holding, ParsedFiling


@dataclass(frozen=True, slots=True)
class FilingCheck:
    """Does the filing agree with the totals it declared about itself?

    A 13F declares its own row count and total value on the summary page. Those
    two numbers are the only self-validation the format offers, and disagreement
    means either our parser dropped something or the filer's arithmetic is
    wrong — both worth knowing before the numbers reach a user.
    """

    accession: str
    rows_parsed: int
    entry_total_declared: int | None
    value_sum_parsed: int
    value_total_declared: int | None
    warnings: tuple[str, ...] = ()

    @property
    def entry_total_matches(self) -> bool | None:
        if self.entry_total_declared is None:
            return None
        return self.rows_parsed == self.entry_total_declared

    @property
    def value_total_matches(self) -> bool | None:
        """Compare with a small tolerance.

        Filers routinely round the declared total to the nearest thousand or
        drop cents. An exact-match requirement would flag a large share of
        otherwise clean filings, which trains everyone to ignore the flag.
        """
        if self.value_total_declared is None:
            return None
        if self.value_sum_parsed == self.value_total_declared:
            return True
        larger = max(abs(self.value_sum_parsed), abs(self.value_total_declared))
        if larger == 0:
            return True
        drift = abs(self.value_sum_parsed - self.value_total_declared) / larger
        return drift <= 0.001

    @property
    def ok(self) -> bool:
        return self.entry_total_matches is not False and self.value_total_matches is not False


def check_filing(filing: Filing, holdings: tuple[Holding, ...]) -> FilingCheck:
    warnings: list[str] = []

    if filing.is_confidential_omitted:
        # Not an error. The manager petitioned to withhold positions while
        # accumulating; they may be revealed by an amendment several quarters
        # later. Treating this portfolio as complete would be wrong.
        warnings.append("confidential_treatment: positions withheld from this filing")

    if filing.is_notice:
        warnings.append("notice_filing: 13F-NT carries no holdings")

    if filing.period_of_report is None:
        warnings.append("missing_period_of_report")

    bad_cusips = sum(1 for h in holdings if not is_wellformed_cusip(h.cusip))
    if bad_cusips:
        warnings.append(f"malformed_cusip: {bad_cusips} row(s)")

    missing_qty = sum(1 for h in holdings if h.ssh_prnamt is None)
    if missing_qty:
        warnings.append(f"missing_quantity: {missing_qty} row(s)")

    option_rows = sum(1 for h in holdings if h.is_option)
    if option_rows:
        # Recorded, not penalised. Options are a Tier A risk-taker signal; they
        # only become a problem if something downstream blends them into weights.
        warnings.append(f"option_rows: {option_rows}")

    return FilingCheck(
        accession=filing.accession,
        rows_parsed=len(holdings),
        entry_total_declared=filing.table_entry_total,
        value_sum_parsed=sum(h.value_raw or 0 for h in holdings),
        value_total_declared=filing.table_value_total,
        warnings=tuple(warnings),
    )


def stage_filing(
    con: duckdb.DuckDBPyConnection,
    parsed: ParsedFiling,
    *,
    source_url: str | None = None,
    infotable_url: str | None = None,
    filed_at: date | None = None,
) -> FilingCheck:
    """Insert or replace one filing and its holdings. Returns the checksum result."""
    filing = parsed.filing
    holdings = parsed.holdings
    acc = filing.accession

    con.execute("DELETE FROM staging.holding       WHERE accession = ?", [acc])
    con.execute("DELETE FROM staging.other_manager WHERE accession = ?", [acc])
    con.execute("DELETE FROM staging.filing_check  WHERE accession = ?", [acc])
    con.execute("DELETE FROM staging.filing        WHERE accession = ?", [acc])

    con.execute(
        """
        INSERT INTO staging.filing (
            accession, cik, submission_type, report_type, period_of_report, filed_at,
            filing_manager_name, is_amendment, amendment_no, amendment_type,
            form_13f_file_number, crd_number, sec_file_number, provide_info_for_instruction5,
            street1, street2, city, state_or_country, zip_code,
            signature_name, signature_title, signature_phone, signature_city,
            signature_state, signature_date,
            other_included_managers_count, table_entry_total, table_value_total,
            is_confidential_omitted, source_url, infotable_url, parse_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                  ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            acc,
            filing.cik,
            filing.submission_type,
            filing.report_type,
            filing.period_of_report,
            filed_at,
            filing.filing_manager_name,
            filing.is_amendment,
            filing.amendment_no,
            filing.amendment_type,
            filing.form_13f_file_number,
            filing.crd_number,
            filing.sec_file_number,
            filing.provide_info_for_instruction5,
            filing.street1,
            filing.street2,
            filing.city,
            filing.state_or_country,
            filing.zip_code,
            filing.signature_name,
            filing.signature_title,
            filing.signature_phone,
            filing.signature_city,
            filing.signature_state,
            filing.signature_date,
            filing.other_included_managers_count,
            filing.table_entry_total,
            filing.table_value_total,
            filing.is_confidential_omitted,
            source_url,
            infotable_url,
            PARSE_VERSION,
        ],
    )

    if filing.other_managers:
        con.executemany(
            """
            INSERT OR REPLACE INTO staging.other_manager
                (accession, origin, sequence_number, name, form_13f_file_number, cik)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                [acc, om.origin, om.sequence_number, om.name, om.form_13f_file_number, om.cik]
                for om in filing.other_managers
            ],
        )

    if holdings:
        con.executemany(
            """
            INSERT INTO staging.holding (
                accession, row_num, name_of_issuer, title_of_class, cusip, figi,
                value_raw, ssh_prnamt, ssh_prnamt_type, put_call,
                investment_discretion, other_manager,
                voting_sole, voting_shared, voting_none, parse_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                [
                    acc,
                    h.row_num,
                    h.name_of_issuer,
                    h.title_of_class,
                    h.cusip,
                    h.figi,
                    h.value_raw,
                    h.ssh_prnamt,
                    h.ssh_prnamt_type,
                    h.put_call,
                    h.investment_discretion,
                    h.other_manager,
                    h.voting_sole,
                    h.voting_shared,
                    h.voting_none,
                    PARSE_VERSION,
                ]
                for h in holdings
            ],
        )

    check = check_filing(filing, holdings)
    con.execute(
        """
        INSERT INTO staging.filing_check (
            accession, rows_parsed, entry_total_declared, entry_total_matches,
            value_sum_parsed, value_total_declared, value_total_matches, warnings
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            acc,
            check.rows_parsed,
            check.entry_total_declared,
            check.entry_total_matches,
            check.value_sum_parsed,
            check.value_total_declared,
            check.value_total_matches,
            list(check.warnings + parsed.warnings),
        ],
    )
    return check


def log_ingest(
    con: duckdb.DuckDBPyConnection,
    *,
    accession: str,
    stage: str,
    status: str,
    cik: str | None = None,
    detail: str | None = None,
    source_url: str | None = None,
) -> None:
    con.execute(
        """
        INSERT INTO meta.ingest_log
            (accession, cik, stage, status, detail, parse_version, source_url)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [accession, cik, stage, status, detail, PARSE_VERSION, source_url],
    )


def staged_accessions(
    con: duckdb.DuckDBPyConnection, *, parse_version: int | None = None
) -> set[str]:
    """Accessions already staged at the given parser version (current by default).

    Used to skip work on re-runs, and to find filings that need reparsing after
    a parser fix.
    """
    version = PARSE_VERSION if parse_version is None else parse_version
    rows = con.execute(
        "SELECT accession FROM staging.filing WHERE parse_version >= ?", [version]
    ).fetchall()
    return {r[0] for r in rows}
