"""CUSIP -> ticker resolution.

The behaviour worth defending here is mostly about *refusing to guess*. An
unfiltered OpenFIGI query answers "what ticker is Exxon" with `EXMOC` and
"what ticker is Honeywell" with `HONEUR`, because it returns every listing venue
on earth and those are real symbols on some of them. Both are wrong, and once a
wrong symbol is sitting in a column called `ticker` nothing downstream can tell
it from a right one. These tests pin the US-composite filter, the absence of a
fallback, and the recording of a miss as an answer.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import httpx
import pytest

from filingscope.config import Settings
from filingscope.normalize import tickers
from filingscope.sources.openfigi import (
    JOBS_PER_REQUEST_ANON,
    JOBS_PER_REQUEST_KEYED,
    MAX_RETRIES,
    OpenFigiClient,
    OpenFigiError,
)


def _transport(*responses: httpx.Response) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    seen: list[httpx.Request] = []
    queue = list(responses)

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return queue.pop(0) if queue else httpx.Response(200, json=[])

    return httpx.MockTransport(handle), seen


def _hit(cusip: str, ticker: str) -> dict[str, object]:
    return {"data": [{"ticker": ticker, "exchCode": "US", "name": ticker, "figi": f"BBG{cusip}"}]}


def _miss() -> dict[str, object]:
    return {"warning": "No identifier found."}


def _settings(tmp_path: Path, **kw: object) -> Settings:
    return Settings(
        sec_user_agent="filingscope test test@example.com", data_dir=str(tmp_path), **kw
    )


# --------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------


def test_every_job_asks_for_the_us_composite(tmp_path: Path) -> None:
    """Without `exchCode: US` the answer is a foreign listing, not a miss.

    This is the whole reason the filter exists rather than client-side picking:
    Exxon's unfiltered response contains no US entry at all, so any "pick the
    best of what came back" rule returns something confidently wrong.
    """
    transport, seen = _transport(httpx.Response(200, json=[_hit("A", "AAPL")]))
    with OpenFigiClient(_settings(tmp_path), transport=transport) as client:
        list(client.resolve(["037833100"]))

    body = json.loads(seen[0].content)
    assert body == [{"idType": "ID_CUSIP", "idValue": "037833100", "exchCode": "US"}]


def test_a_miss_is_yielded_not_skipped(tmp_path: Path) -> None:
    """Skipping a miss makes it un-recordable, so it is retried forever."""
    transport, _ = _transport(httpx.Response(200, json=[_hit("A", "AAPL"), _miss()]))
    with OpenFigiClient(_settings(tmp_path), transport=transport) as client:
        got = list(client.resolve(["037833100", "30231G102"]))

    assert [i.cusip for i in got] == ["037833100", "30231G102"]
    assert [i.resolved for i in got] == [True, False]
    assert got[1].ticker is None


def test_batches_at_the_server_ceiling(tmp_path: Path) -> None:
    """11 jobs is a 413, not a truncation, so the cap is a hard boundary."""
    transport, seen = _transport(
        httpx.Response(200, json=[_hit(str(i), f"T{i}") for i in range(JOBS_PER_REQUEST_ANON)]),
        httpx.Response(200, json=[_hit("x", "TX")]),
    )
    with OpenFigiClient(_settings(tmp_path), transport=transport) as client:
        assert client.batch_size == JOBS_PER_REQUEST_ANON
        list(client.resolve([f"{i:09d}" for i in range(JOBS_PER_REQUEST_ANON + 1)]))

    assert len(seen) == 2
    assert len(json.loads(seen[0].content)) == JOBS_PER_REQUEST_ANON
    assert len(json.loads(seen[1].content)) == 1


def test_an_api_key_raises_the_batch_size_and_is_sent(tmp_path: Path) -> None:
    transport, seen = _transport(httpx.Response(200, json=[_hit("A", "AAPL")]))
    settings = _settings(tmp_path, openfigi_api_key="secret-key")
    with OpenFigiClient(settings, transport=transport) as client:
        assert client.batch_size == JOBS_PER_REQUEST_KEYED
        assert client.requests_per_sec > 1
        list(client.resolve(["037833100"]))

    assert seen[0].headers["X-OPENFIGI-APIKEY"] == "secret-key"


def test_misaligned_response_is_an_error_not_a_guess(tmp_path: Path) -> None:
    """Two CUSIPs in, one block back: any pairing is a fabrication."""
    transport, _ = _transport(httpx.Response(200, json=[_hit("A", "AAPL")]))
    with (
        OpenFigiClient(_settings(tmp_path), transport=transport) as client,
        pytest.raises(OpenFigiError, match="refusing to guess"),
    ):
        list(client.resolve(["037833100", "30231G102"]))


def test_a_throttle_is_waited_out_not_fatal(tmp_path: Path) -> None:
    """A full pass is thousands of requests over an hour; one 429 is routine.

    The first version raised here, and a real run died after 200 of 27,735
    CUSIPs. Retrying is the difference between a usable command and a toy.
    """
    slept: list[float] = []
    transport, seen = _transport(
        httpx.Response(429, headers={"retry-after": "1"}),
        httpx.Response(200, json=[_hit("A", "AAPL")]),
    )
    client = OpenFigiClient(_settings(tmp_path), transport=transport, sleep=slept.append)
    with client:
        got = list(client.resolve(["037833100"]))

    assert [i.ticker for i in got] == ["AAPL"]
    assert len(seen) == 2, "should have retried"
    # `retry-after: 1` inside a one-minute window earns another 429, so the
    # server's hint is a floor rather than the answer.
    assert slept == [5.0]


def test_persistent_throttling_eventually_gives_up(tmp_path: Path) -> None:
    slept: list[float] = []
    transport, seen = _transport(*[httpx.Response(429) for _ in range(MAX_RETRIES)])
    client = OpenFigiClient(_settings(tmp_path), transport=transport, sleep=slept.append)
    with client, pytest.raises(OpenFigiError, match="after 6 attempts"):
        list(client.resolve(["037833100"]))

    assert len(seen) == MAX_RETRIES
    assert slept == [5.0, 10.0, 20.0, 40.0, 80.0, 120.0], "exponential, capped"


# --------------------------------------------------------------------------
# The table
# --------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(tmp_path / "t.duckdb"))
    con.execute("CREATE SCHEMA norm")
    con.execute("CREATE TABLE norm.position (cik VARCHAR, period DATE, cusip VARCHAR, leg VARCHAR)")
    rows = (
        [("A", "2026-03-31", "037833100", "EQUITY")] * 1
        + [("B", "2026-03-31", "037833100", "EQUITY")]
        + [("C", "2026-03-31", "037833100", "EQUITY")]
        + [("A", "2026-03-31", "30231G102", "EQUITY")]
        + [("B", "2026-03-31", "30231G102", "EQUITY")]
        + [("A", "2026-03-31", "999999999", "EQUITY")]
        + [("A", "2026-03-31", "888888888", "PUT")]  # options are not resolved
    )
    con.executemany("INSERT INTO norm.position VALUES (?, ?, ?, ?)", rows)
    return con


def test_read_paths_work_before_the_table_exists(store: duckdb.DuckDBPyConnection) -> None:
    """A reader must not need DDL rights. This raised on a read-only store."""
    assert tickers.pending_cusips(store) == ["037833100", "30231G102", "999999999"]
    cov = tickers.coverage(store)
    assert cov["with_ticker"] == 0
    assert cov["securities"] == 3


def test_pending_is_ordered_most_widely_held_first(store: duckdb.DuckDBPyConnection) -> None:
    """A partial run has to be a useful run; ordering is what makes it one."""
    assert tickers.pending_cusips(store, limit=2) == ["037833100", "30231G102"]


def test_options_are_never_queued(store: duckdb.DuckDBPyConnection) -> None:
    assert "888888888" not in tickers.pending_cusips(store)


def test_a_recorded_miss_is_not_re_queued(store: duckdb.DuckDBPyConnection) -> None:
    """Otherwise the dead tail is retried on every run and the rest never runs."""
    from filingscope.sources.openfigi import Identifier

    tickers.record(store, [Identifier("30231G102", None, None, None, None, None)])
    pending = tickers.pending_cusips(store)
    assert "30231G102" not in pending
    assert "037833100" in pending

    # ...unless explicitly asked for.
    assert "30231G102" in tickers.pending_cusips(store, include_misses=True)


def test_record_upserts_rather_than_duplicating(store: duckdb.DuckDBPyConnection) -> None:
    from filingscope.sources.openfigi import Identifier

    tickers.record(store, [Identifier("037833100", "WRONG", "US", "x", "Common Stock", "BBG1")])
    tickers.record(store, [Identifier("037833100", "AAPL", "US", "APPLE INC", "Common Stock", "B")])
    rows = store.execute("SELECT cusip, ticker FROM ref.security_identifier").fetchall()
    assert rows == [("037833100", "AAPL")]


def test_coverage_counts_rows_not_just_securities(store: duckdb.DuckDBPyConnection) -> None:
    """Securities resolved is the wrong headline: 30 names cover 6% of rows."""
    from filingscope.sources.openfigi import Identifier

    tickers.record(store, [Identifier("037833100", "AAPL", "US", "APPLE INC", "Common Stock", "B")])
    cov = tickers.coverage(store)
    assert cov["securities"] == 3
    assert cov["with_ticker"] == 1
    assert cov["position_rows"] == 6  # equity legs only
    assert cov["rows_with_ticker"] == 3  # Apple is held by three managers


def test_resolve_checkpoints_so_an_interrupted_run_is_not_lost(
    store: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    """A full pass runs over an hour; losing it to one error is unusable."""
    payload = [_hit(f"{i}", f"T{i}") for i in range(JOBS_PER_REQUEST_ANON)]
    transport, _ = _transport(
        httpx.Response(200, json=payload),
        httpx.Response(500, text="boom"),
    )
    cusips = [f"{i:09d}" for i in range(JOBS_PER_REQUEST_ANON * 2)]
    with (
        OpenFigiClient(_settings(tmp_path), transport=transport) as client,
        pytest.raises(OpenFigiError),
    ):
        tickers.resolve(store, client, cusips, checkpoint_every=JOBS_PER_REQUEST_ANON)

    kept = store.execute("SELECT count(*) FROM ref.security_identifier").fetchone()[0]
    assert kept == JOBS_PER_REQUEST_ANON
