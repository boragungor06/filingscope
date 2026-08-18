"""Read Layer 1 back out of DuckDB as parse-model objects.

The normalisation modules are written against `Filing` / `Holding` rather than
SQL rows so they can be unit-tested without a database and reused from either
ingest path. This module is the single adapter between the two.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import duckdb

from filingscope.parse.models import Filing, Holding, OtherManager, ParsedFiling

_FILING_COLUMNS = """
    accession, cik, submission_type, report_type, period_of_report, filed_at,
    filing_manager_name, is_amendment, amendment_no, amendment_type,
    form_13f_file_number, crd_number, sec_file_number, provide_info_for_instruction5,
    street1, street2, city, state_or_country, zip_code,
    signature_name, signature_title, signature_phone, signature_city,
    signature_state, signature_date,
    other_included_managers_count, table_entry_total, table_value_total,
    is_confidential_omitted
"""

_HOLDING_COLUMNS = """
    row_num, name_of_issuer, title_of_class, cusip, figi, value_raw,
    ssh_prnamt, ssh_prnamt_type, put_call, investment_discretion, other_manager,
    voting_sole, voting_shared, voting_none
"""


def _filing_from_row(row: tuple, other_managers: tuple[OtherManager, ...]) -> Filing:
    return Filing(
        accession=row[0],
        cik=row[1],
        submission_type=row[2],
        report_type=row[3],
        period_of_report=row[4],
        filing_manager_name=row[6],
        is_amendment=row[7],
        amendment_no=row[8],
        amendment_type=row[9],
        form_13f_file_number=row[10],
        crd_number=row[11],
        sec_file_number=row[12],
        provide_info_for_instruction5=row[13],
        street1=row[14],
        street2=row[15],
        city=row[16],
        state_or_country=row[17],
        zip_code=row[18],
        signature_name=row[19],
        signature_title=row[20],
        signature_phone=row[21],
        signature_city=row[22],
        signature_state=row[23],
        signature_date=row[24],
        other_included_managers_count=row[25],
        table_entry_total=row[26],
        table_value_total=row[27],
        is_confidential_omitted=row[28],
        other_managers=other_managers,
    )


def _holding_from_row(row: tuple) -> Holding:
    return Holding(
        row_num=row[0],
        name_of_issuer=row[1],
        title_of_class=row[2],
        cusip=row[3],
        figi=row[4],
        value_raw=row[5],
        ssh_prnamt=row[6],
        ssh_prnamt_type=row[7],
        put_call=row[8],
        investment_discretion=row[9],
        other_manager=row[10],
        voting_sole=row[11],
        voting_shared=row[12],
        voting_none=row[13],
    )


def load_filings(
    con: duckdb.DuckDBPyConnection,
    *,
    period: date | None = None,
    cik: str | None = None,
) -> Iterator[tuple[ParsedFiling, date | None]]:
    """Yield (parsed filing, filing date) for every staged filing that matches.

    The filing date comes from the EDGAR index rather than the document: the
    signature date inside a filing is what the signatory typed and is not
    reliably the submission date, and amendment ordering depends on it.
    """
    where: list[str] = []
    params: list[object] = []
    if period is not None:
        where.append("period_of_report = ?")
        params.append(period)
    if cik is not None:
        where.append("cik = ?")
        params.append(cik)
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    rows = con.execute(
        f"SELECT {_FILING_COLUMNS} FROM staging.filing {clause} "
        "ORDER BY cik, period_of_report, accession",
        params,
    ).fetchall()

    for row in rows:
        accession = row[0]
        managers = tuple(
            OtherManager(
                sequence_number=m[0],
                name=m[1],
                form_13f_file_number=m[2],
                cik=m[3],
                origin=m[4],
            )
            for m in con.execute(
                """
                SELECT sequence_number, name, form_13f_file_number, cik, origin
                FROM staging.other_manager WHERE accession = ?
                ORDER BY origin, sequence_number
                """,
                [accession],
            ).fetchall()
        )
        holdings = tuple(
            _holding_from_row(h)
            for h in con.execute(
                f"SELECT {_HOLDING_COLUMNS} FROM staging.holding "
                "WHERE accession = ? ORDER BY row_num",
                [accession],
            ).fetchall()
        )
        yield ParsedFiling(_filing_from_row(row, managers), holdings), row[5]


def iter_manager_groups(
    con: duckdb.DuckDBPyConnection,
    period: date,
    *,
    batch_rows: int = 100_000,
) -> Iterator[tuple[str, list[tuple[ParsedFiling, date | None]]]]:
    """Stream one period's filings grouped by CIK, in a single pass over staging.

    `load_filings` issues one holdings query per accession, which is fine for a
    handful of filings and catastrophic for a quarter: DuckDB is columnar, so
    `WHERE accession = ?` scans the whole table rather than seeking an index. A
    real quarter has ~11,800 filings over ~5M holdings rows, so that pattern
    costs tens of billions of row reads.

    Instead this does one ordered scan and emits each manager as its boundary is
    crossed. Peak memory is one manager's holdings — the largest filer in 2026Q1
    is FMR LLC at 13,282 rows.

    The scan runs on its OWN cursor. DuckDB ties a pending result to the
    connection that produced it, so any write issued on `con` while this
    generator is suspended — and the caller writes as it consumes — would
    silently truncate the stream. That failure is invisible: the build completes,
    reports success, and quietly drops every manager after the first write.
    """
    reader = con.cursor()

    filings_by_accession: dict[str, tuple] = {}
    order: list[tuple[str, str]] = []  # (cik, accession), in scan order
    for row in reader.execute(
        f"SELECT {_FILING_COLUMNS} FROM staging.filing WHERE period_of_report = ? "
        "ORDER BY cik, accession",
        [period],
    ).fetchall():
        filings_by_accession[row[0]] = row
        order.append((row[1], row[0]))

    if not order:
        reader.close()
        return

    managers: dict[str, list[OtherManager]] = {}
    for m in reader.execute(
        """
        SELECT om.accession, om.sequence_number, om.name, om.form_13f_file_number,
               om.cik, om.origin
        FROM staging.other_manager om
        JOIN staging.filing f USING (accession)
        WHERE f.period_of_report = ?
        ORDER BY om.accession, om.origin, om.sequence_number
        """,
        [period],
    ).fetchall():
        managers.setdefault(m[0], []).append(
            OtherManager(
                sequence_number=m[1],
                name=m[2],
                form_13f_file_number=m[3],
                cik=m[4],
                origin=m[5],
            )
        )

    # One ordered scan of the large table, sorted to match the emission order
    # above: filings by (cik, accession), holdings by (cik, accession, row_num).
    # Because the two orderings agree, the scan can be consumed in lockstep.
    qualified = ", ".join(f"h.{c.strip()}" for c in _HOLDING_COLUMNS.split(","))
    cursor = reader.execute(
        f"SELECT h.accession, {qualified} "
        "FROM staging.holding h JOIN staging.filing f USING (accession) "
        "WHERE f.period_of_report = ? "
        "ORDER BY f.cik, h.accession, h.row_num",
        [period],
    )

    def _rows() -> Iterator[tuple]:
        while True:
            batch = cursor.fetchmany(batch_rows)
            if not batch:
                return
            yield from batch

    stream = _rows()
    lookahead: tuple | None = None

    def _take(target_accession: str) -> list[Holding]:
        """Consume this accession's rows. Empty when it has none (a 13F-NT)."""
        nonlocal lookahead
        collected: list[Holding] = []
        while True:
            row = lookahead if lookahead is not None else next(stream, None)
            lookahead = None
            if row is None:
                return collected
            if row[0] != target_accession:
                lookahead = row  # belongs to a later filing; hand it back
                return collected
            collected.append(_holding_from_row(row[1:]))

    current_cik: str | None = None
    group: list[tuple[ParsedFiling, date | None]] = []

    for cik, accession in order:
        if current_cik is not None and cik != current_cik:
            yield current_cik, group
            group = []
        current_cik = cik

        row = filings_by_accession[accession]
        parsed = ParsedFiling(
            _filing_from_row(row, tuple(managers.get(accession, ()))),
            tuple(_take(accession)),
        )
        group.append((parsed, row[5]))

    if current_cik is not None:
        yield current_cik, group

    reader.close()


def staged_periods(con: duckdb.DuckDBPyConnection) -> list[date]:
    rows = con.execute(
        "SELECT DISTINCT period_of_report FROM staging.filing "
        "WHERE period_of_report IS NOT NULL ORDER BY period_of_report"
    ).fetchall()
    return [r[0] for r in rows]
