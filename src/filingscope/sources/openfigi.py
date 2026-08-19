"""CUSIP -> ticker resolution via OpenFIGI.

Why this is not a violation of the SEC-primary-sources rule
-----------------------------------------------------------
Everything about *holdings* comes from SEC EDGAR and nothing else; that rule is
enforced structurally by the host allowlist in `sec_client.py` and is not
relaxed here. This module fetches **identifier reference data only** -- the
mapping from a CUSIP to a ticker symbol -- and never a position, a manager, a
valuation or anything derived from a filing.

That mapping cannot come from the SEC. CUSIP is licensed by CUSIP Global
Services, and the SEC publishes no CUSIP-to-ticker crosswalk; its own
`company_tickers.json` is keyed on CIK, which a 13F never gives you for the
*issuer* of a held security. OpenFIGI is Bloomberg's open symbology service,
published for exactly this purpose and free to use without registration.

A ticker is display sugar
-------------------------
`cusip` remains the join key everywhere in this codebase. Tickers are attached
for search and display only, and are deliberately never used to identify a
security internally: they are reassigned between companies, differ by vendor
(OpenFIGI returns `BRK/B` where most sites write `BRK.B`), and say nothing about
which entity held what. §8.5 exists because identifiers change; resolving to a
ticker does not make that go away.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass

import httpx

from filingscope.config import Settings
from filingscope.sources.ratelimit import RateLimiter

ENDPOINT = "https://api.openfigi.com/v3/mapping"

#: Hard server-side cap on jobs per request. 10 without an API key, 100 with one
#: -- exceeding it is a 413, not a truncation, so these are ceilings not hints.
JOBS_PER_REQUEST_ANON = 10
JOBS_PER_REQUEST_KEYED = 100

#: Documented request rates. Anonymous is 25/minute; a key raises it to 25 per
#: 6 seconds. Expressed per-second because that is what RateLimiter takes.
#:
#: Pacing to the documented ceiling is not enough by itself. The window is
#: rolling and shared with everything else the same address has already spent,
#: so a job starting after a handful of unrelated probes gets throttled inside
#: its first twenty requests -- observed here, not theorised. Hence a margin
#: under the published rate, and the retry below.
RATE_ANON = 20 / 60
RATE_KEYED = 20 / 6

#: A 429 over a run of this length is routine rather than exceptional: a full
#: pass is thousands of requests across more than an hour. Aborting on the first
#: one discards the whole run, so back off and carry on; give up only when the
#: server keeps refusing.
MAX_RETRIES = 6
_DEFAULT_BACKOFF_SECONDS = 5.0
_MAX_BACKOFF_SECONDS = 120.0

#: Every job asks for the US composite explicitly, and there is deliberately no
#: fallback to other venues.
#:
#: Filtering client-side does not work and falling back is actively harmful. An
#: unfiltered query for Exxon (30231G102) returns eleven listings, none of them
#: the US composite, led by `EXMOC` on `CP`. Honeywell (438516106) returns only
#: `HONEUR`, `HONGBP`, `HONGBX`, `HONRUB`. Those are real symbols on foreign
#: venues, and every one of them is the wrong answer to "what ticker is this" --
#: but each is indistinguishable from a right answer once it is sitting in a
#: column called `ticker`. On the most widely held CUSIPs this filter misses
#: about 2%; recording those as unresolved is the honest outcome, because a
#: confidently wrong symbol is worse than a blank.
_US_COMPOSITE = "US"


def id_type_for(cusip: str) -> str:
    """`ID_CINS` for a foreign-domiciled identifier, `ID_CUSIP` otherwise.

    13Fs are full of CINS numbers -- the international sibling of CUSIP, where a
    leading *letter* encodes the domicile -- because plenty of the largest US-
    listed companies are incorporated abroad: Accenture (`G1151C101`, Ireland),
    Chubb (`H1467J104`, Switzerland), ASML (`N07059210`, Netherlands), Eaton,
    Medtronic, Linde, Trane, Johnson Controls, Seagate.

    OpenFIGI indexes those under `ID_CINS` and returns nothing at all for them
    under `ID_CUSIP`. Querying everything as `ID_CUSIP` silently loses the lot:
    of 27,735 identifiers, every one of the 2,961 letter-first misses resolves
    once asked the right way, and not a single letter-first identifier had
    resolved as `ID_CUSIP`. A domestic CUSIP's issuer number is numeric, so the
    leading character separates the two cleanly.
    """
    return "ID_CINS" if cusip[:1].isalpha() else "ID_CUSIP"


class OpenFigiError(RuntimeError):
    """A mapping request failed in a way the caller should see."""


@dataclass(frozen=True, slots=True)
class Identifier:
    """One resolved security. `ticker is None` means looked up and not found."""

    cusip: str
    ticker: str | None
    exch_code: str | None
    name: str | None
    security_type: str | None
    figi: str | None

    @property
    def resolved(self) -> bool:
        return self.ticker is not None


class OpenFigiClient:
    """Batching, rate-limited client for the OpenFIGI mapping endpoint.

    Rate limiting is centralised here for the same reason it is in `SecClient`:
    the published ceiling is per *caller*, so every request in the process has to
    pass through one limiter or the average means nothing.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings or Settings()
        self.api_key = self.settings.openfigi_api_key
        self.batch_size = JOBS_PER_REQUEST_KEYED if self.api_key else JOBS_PER_REQUEST_ANON
        self._limiter = RateLimiter(RATE_KEYED if self.api_key else RATE_ANON)
        headers = {
            "Content-Type": "application/json",
            "User-Agent": self.settings.sec_user_agent or "filingscope",
        }
        if self.api_key:
            headers["X-OPENFIGI-APIKEY"] = self.api_key
        self._client = httpx.Client(headers=headers, timeout=30.0, transport=transport)
        self._sleep = sleep

    @property
    def requests_per_sec(self) -> float:
        """The ceiling this client is pacing itself to, for progress estimates."""
        return self._limiter.rate_per_sec

    def __enter__(self) -> OpenFigiClient:
        return self

    def __exit__(self, *exc: object) -> bool:
        self.close()
        return False

    def close(self) -> None:
        self._client.close()

    def _backoff_seconds(self, response: httpx.Response, attempt: int) -> float:
        """How long to wait. Trust the server's hint, but only as a floor.

        OpenFIGI answers a throttle with `retry-after: 1` while the window it is
        enforcing is a minute long, so obeying that number literally just earns
        another 429.
        """
        header = response.headers.get("retry-after")
        if header:
            try:
                return min(_MAX_BACKOFF_SECONDS, max(float(header), _DEFAULT_BACKOFF_SECONDS))
            except ValueError:
                pass
        return min(_MAX_BACKOFF_SECONDS, _DEFAULT_BACKOFF_SECONDS * (2**attempt))

    def _post(self, batch: Sequence[str]) -> list[dict[str, object]]:
        body = [{"idType": id_type_for(c), "idValue": c, "exchCode": _US_COMPOSITE} for c in batch]
        payload = json.dumps(body)
        for attempt in range(MAX_RETRIES):
            self._limiter.acquire()
            response = self._client.post(ENDPOINT, content=payload)
            if response.status_code != 429:
                break
            # No sleep after the last attempt: there is no request left for it
            # to pace, so it is 120 idle seconds charged to a run that is about
            # to fail anyway.
            if attempt < MAX_RETRIES - 1:
                self._sleep(self._backoff_seconds(response, attempt))
        else:
            raise OpenFigiError(
                f"rate limited by OpenFIGI (HTTP 429) after {MAX_RETRIES} attempts. "
                f"Set FILINGSCOPE_OPENFIGI_API_KEY to raise the ceiling, or lower the rate."
            )
        if response.status_code != 200:
            raise OpenFigiError(f"OpenFIGI HTTP {response.status_code}: {response.text[:200]}")
        payload = response.json()
        if not isinstance(payload, list) or len(payload) != len(batch):
            raise OpenFigiError(
                f"OpenFIGI returned {len(payload) if isinstance(payload, list) else '?'} "
                f"blocks for {len(batch)} jobs; refusing to guess the alignment"
            )
        return payload

    def resolve(self, cusips: Iterable[str]) -> Iterator[Identifier]:
        """Yield one `Identifier` per input CUSIP, in order, including misses.

        A miss is yielded rather than skipped so the caller can record that the
        lookup happened. Without that distinction an unresolvable CUSIP is
        retried on every run forever.
        """
        batch: list[str] = []
        for cusip in cusips:
            batch.append(cusip)
            if len(batch) == self.batch_size:
                yield from self._resolve_batch(batch)
                batch = []
        if batch:
            yield from self._resolve_batch(batch)

    def _resolve_batch(self, batch: Sequence[str]) -> Iterator[Identifier]:
        for cusip, block in zip(batch, self._post(batch), strict=True):
            entries = block.get("data") if isinstance(block, dict) else None
            if not entries:
                # `warning`/`error` in the block means OpenFIGI knows nothing
                # about it -- a private placement, a retired identifier, a
                # non-US line. That is an answer, not a failure.
                yield Identifier(cusip, None, None, None, None, None)
                continue
            best = entries[0]
            yield Identifier(
                cusip=cusip,
                ticker=str(best.get("ticker")) if best.get("ticker") else None,
                exch_code=str(best.get("exchCode")) if best.get("exchCode") else None,
                name=str(best.get("name")) if best.get("name") else None,
                security_type=str(best.get("securityType")) if best.get("securityType") else None,
                figi=str(best.get("figi")) if best.get("figi") else None,
            )
