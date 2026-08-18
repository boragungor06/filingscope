from __future__ import annotations

import httpx
import pytest

from filingscope.config import Settings
from filingscope.sources.ratelimit import RateLimiter
from filingscope.sources.sec_client import (
    DisallowedHost,
    FetchFailed,
    NotFound,
    SecClient,
    iter_ok,
)
from tests.conftest import FakeClock

URL = "https://data.sec.gov/submissions/CIK0001067983.json"


def _client(
    settings: Settings,
    handler: httpx.MockTransport,
    *,
    clock: FakeClock | None = None,
) -> SecClient:
    clock = clock or FakeClock()
    return SecClient(
        settings,
        limiter=RateLimiter(1000.0, monotonic=clock.monotonic, sleep=clock.sleep),
        client=httpx.Client(transport=handler, headers={"User-Agent": settings.sec_user_agent}),
        sleep=clock.sleep,
        jitter=lambda: 1.0,
    )


def _transport(*responses: httpx.Response) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    seen: list[httpx.Request] = []
    queue = list(responses)

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return queue.pop(0) if queue else httpx.Response(200, content=b"default")

    return httpx.MockTransport(handle), seen


# --- host allowlist -------------------------------------------------------


def test_rejects_non_sec_hosts(settings: Settings) -> None:
    transport, _ = _transport()
    with _client(settings, transport) as client:
        for url in (
            "https://whalewisdom.com/api/holdings",
            "https://www.stockcircle.com/fund/berkshire",
            "https://fintel.io/so/us/aapl",
        ):
            with pytest.raises(DisallowedHost):
                client.get(url)


def test_accepts_sec_hosts(settings: Settings) -> None:
    transport, seen = _transport(httpx.Response(200, content=b"{}"))
    with _client(settings, transport) as client:
        assert client.get(URL).content == b"{}"
    assert len(seen) == 1


# --- user agent -----------------------------------------------------------


def test_user_agent_is_sent(settings: Settings) -> None:
    transport, seen = _transport(httpx.Response(200, content=b"{}"))
    with _client(settings, transport) as client:
        client.get(URL)
    assert seen[0].headers["user-agent"] == "filingscope Test Runner test@example.com"


def test_settings_reject_user_agent_without_contact() -> None:
    with pytest.raises(ValueError, match="contact email"):
        Settings(sec_user_agent="filingscope")


# --- archive integration --------------------------------------------------


def test_second_get_is_served_from_archive(settings: Settings) -> None:
    transport, seen = _transport(httpx.Response(200, content=b"payload"))
    with _client(settings, transport) as client:
        first = client.get(URL)
        second = client.get(URL)

    assert first.from_cache is False
    assert second.from_cache is True
    assert second.content == b"payload"
    assert len(seen) == 1, "archive hit must not touch the network"


def test_force_bypasses_the_archive(settings: Settings) -> None:
    transport, seen = _transport(
        httpx.Response(200, content=b"v1"),
        httpx.Response(200, content=b"v2"),
    )
    with _client(settings, transport) as client:
        client.get(URL)
        refreshed = client.get(URL, force=True)

    assert refreshed.content == b"v2"
    assert len(seen) == 2


# --- retry behaviour ------------------------------------------------------


def test_retries_on_429_then_succeeds(settings: Settings) -> None:
    transport, seen = _transport(
        httpx.Response(429),
        httpx.Response(429),
        httpx.Response(200, content=b"ok"),
    )
    with _client(settings, transport) as client:
        assert client.get(URL).content == b"ok"
    assert len(seen) == 3


def test_honours_retry_after_header(settings: Settings) -> None:
    clock = FakeClock()
    transport, _ = _transport(
        httpx.Response(429, headers={"retry-after": "7"}),
        httpx.Response(200, content=b"ok"),
    )
    with _client(settings, transport, clock=clock) as client:
        client.get(URL)
    assert 7.0 in clock.sleeps


def test_retries_on_5xx(settings: Settings) -> None:
    transport, seen = _transport(
        httpx.Response(503),
        httpx.Response(200, content=b"ok"),
    )
    with _client(settings, transport) as client:
        client.get(URL)
    assert len(seen) == 2


def test_gives_up_after_max_retries(settings: Settings) -> None:
    settings.sec_max_retries = 2
    transport, seen = _transport(*[httpx.Response(503) for _ in range(5)])
    with _client(settings, transport) as client, pytest.raises(FetchFailed) as exc:
        client.get(URL)

    assert exc.value.status_code == 503
    assert exc.value.attempts == 3
    assert len(seen) == 3


def test_backoff_grows(settings: Settings) -> None:
    clock = FakeClock()
    transport, _ = _transport(
        httpx.Response(503),
        httpx.Response(503),
        httpx.Response(503),
        httpx.Response(200, content=b"ok"),
    )
    with _client(settings, transport, clock=clock) as client:
        client.get(URL)
    assert clock.sleeps == sorted(clock.sleeps)
    assert clock.sleeps[0] < clock.sleeps[-1]


def test_404_raises_not_found_without_retrying(settings: Settings) -> None:
    transport, seen = _transport(httpx.Response(404))
    with _client(settings, transport) as client, pytest.raises(NotFound):
        client.get(URL)
    assert len(seen) == 1, "a missing filing is not a transient failure"


def test_403_is_not_retried(settings: Settings) -> None:
    transport, seen = _transport(httpx.Response(403))
    with _client(settings, transport) as client, pytest.raises(FetchFailed):
        client.get(URL)
    assert len(seen) == 1


def test_failed_fetches_are_not_archived(settings: Settings) -> None:
    transport, _ = _transport(httpx.Response(404))
    with _client(settings, transport) as client:
        with pytest.raises(NotFound):
            client.get(URL)
        assert client.archive.get(URL) is None


def test_transport_errors_are_retried(settings: Settings) -> None:
    calls = {"n": 0}

    def handle(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectTimeout("boom", request=request)
        return httpx.Response(200, content=b"ok")

    with _client(settings, httpx.MockTransport(handle)) as client:
        assert client.get(URL).content == b"ok"
    assert calls["n"] == 3


# --- batch fetching -------------------------------------------------------


def test_get_many_preserves_order_and_reports_failures(settings: Settings) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("MISSING.json"):
            return httpx.Response(404)
        return httpx.Response(200, content=request.url.path.encode())

    urls = [
        "https://data.sec.gov/submissions/CIK0000000001.json",
        "https://data.sec.gov/submissions/MISSING.json",
        "https://data.sec.gov/submissions/CIK0000000003.json",
    ]
    with _client(settings, httpx.MockTransport(handle)) as client:
        results = client.get_many(urls, workers=3)

    assert len(results) == 3
    assert results[0].content == b"/submissions/CIK0000000001.json"  # type: ignore[union-attr]
    assert isinstance(results[1], NotFound)
    assert results[2].content == b"/submissions/CIK0000000003.json"  # type: ignore[union-attr]
    assert len(list(iter_ok(results))) == 2
