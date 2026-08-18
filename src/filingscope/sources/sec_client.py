"""The only module in the project that talks to sec.gov.

Centralising SEC I/O here is a correctness and compliance requirement, not a
style preference:

* The SEC blocks requests with no declared User-Agent, and throttles or bans IPs
  that exceed ~10 requests/second. One shared rate limiter is the only way to
  hold that ceiling across a threaded backfill.
* An allowlist of SEC hosts keeps this client from ever being pointed at a
  commercial aggregator, whose terms of service prohibit scraping.
* Every successful response lands in the Layer 0 archive before any parser sees
  it, so reprocessing never re-crawls.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import httpx

from filingscope.config import Settings, get_settings
from filingscope.sources.archive import ArchivedResponse, RawArchive
from filingscope.sources.ratelimit import RateLimiter

ALLOWED_HOSTS = frozenset(
    {
        "sec.gov",
        "www.sec.gov",
        "data.sec.gov",
        "efts.sec.gov",
        "adviserinfo.sec.gov",
        "reports.adviserinfo.sec.gov",
        "files.adviserinfo.sec.gov",
    }
)

RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


class SecClientError(RuntimeError):
    """Base class for SEC transport failures."""


class DisallowedHost(SecClientError):
    pass


class NotFound(SecClientError):
    """404 from EDGAR. Common and expected — many CIK/period combinations simply
    have no filing, and callers usually want to skip rather than abort."""


class FetchFailed(SecClientError):
    def __init__(self, url: str, status_code: int | None, attempts: int) -> None:
        self.url = url
        self.status_code = status_code
        self.attempts = attempts
        detail = f"HTTP {status_code}" if status_code is not None else "transport error"
        super().__init__(f"{detail} after {attempts} attempt(s): {url}")


class SecClient:
    """Rate-limited, archiving HTTP client for SEC endpoints."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        archive: RawArchive | None = None,
        limiter: RateLimiter | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.settings = settings or get_settings()
        self.settings.ensure_dirs()
        self.archive = archive or RawArchive(self.settings.raw_dir)
        self.limiter = limiter or RateLimiter(self.settings.sec_rate_limit_per_sec)
        self._sleep = sleep
        self._jitter = jitter
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=self.settings.sec_timeout_seconds,
            follow_redirects=True,
            headers={
                "User-Agent": self.settings.sec_user_agent,
                "Accept-Encoding": "gzip, deflate",
            },
        )

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> SecClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- fetching ----------------------------------------------------------

    def get(self, url: str, *, force: bool = False) -> ArchivedResponse:
        """Fetch `url`, serving from the Layer 0 archive unless `force` is set."""
        _assert_allowed(url)

        if not force:
            cached = self.archive.get(url)
            if cached is not None:
                return cached

        last_status: int | None = None
        attempts = 0
        for attempt in range(self.settings.sec_max_retries + 1):
            attempts = attempt + 1
            self.limiter.acquire()
            try:
                response = self._client.get(url)
            except httpx.HTTPError:
                last_status = None
                if attempt >= self.settings.sec_max_retries:
                    break
                self._backoff(attempt, retry_after=None)
                continue

            if response.status_code == 404:
                raise NotFound(url)

            if response.status_code in RETRY_STATUS:
                last_status = response.status_code
                if attempt >= self.settings.sec_max_retries:
                    break
                self._backoff(attempt, retry_after=_retry_after(response))
                continue

            if response.status_code >= 400:
                raise FetchFailed(url, response.status_code, attempts)

            return self.archive.put(
                url,
                response.content,
                status_code=response.status_code,
                headers={
                    k: v
                    for k, v in response.headers.items()
                    if k.lower() in {"content-type", "last-modified", "etag"}
                },
            )

        raise FetchFailed(url, last_status, attempts)

    def get_many(
        self,
        urls: Sequence[str],
        *,
        force: bool = False,
        workers: int | None = None,
    ) -> list[ArchivedResponse | Exception]:
        """Fetch many URLs concurrently, preserving input order.

        Failures are returned in place rather than raised: a backfill over
        thousands of CIKs must not abort because one filing 404s. Callers decide
        what is fatal.
        """
        n = workers or self.settings.sec_fetch_workers
        if n <= 1 or len(urls) <= 1:
            return [_capture(self.get, u, force=force) for u in urls]

        with ThreadPoolExecutor(max_workers=n) as pool:
            return list(pool.map(lambda u: _capture(self.get, u, force=force), urls))

    # -- internals ---------------------------------------------------------

    def _backoff(self, attempt: int, *, retry_after: float | None) -> None:
        if retry_after is not None:
            self._sleep(retry_after)
            return
        # Exponential with full jitter. Jitter matters because a 429 usually
        # means several of our own threads tripped the limit together; retrying
        # them in lockstep would just trip it again.
        delay = min(30.0, (2**attempt) * 0.5)
        self._sleep(delay * self._jitter())


def _capture(
    fn: Callable[..., ArchivedResponse], url: str, **kw: object
) -> ArchivedResponse | Exception:
    try:
        return fn(url, **kw)
    except Exception as exc:  # noqa: BLE001 — deliberately returned, not swallowed
        return exc


def _assert_allowed(url: str) -> None:
    host = (urlparse(url).hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise DisallowedHost(
            f"{host!r} is not an SEC host. This client is for SEC primary sources only; "
            "aggregator terms of service prohibit scraping."
        )


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None  # HTTP-date form; fall back to exponential backoff.


def iter_ok(results: Iterable[ArchivedResponse | Exception]) -> Iterable[ArchivedResponse]:
    """Filter a `get_many` result down to successes."""
    for r in results:
        if isinstance(r, ArchivedResponse):
            yield r
