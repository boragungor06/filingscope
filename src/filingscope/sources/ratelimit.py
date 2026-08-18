"""Thread-safe token-bucket rate limiter.

Clock and sleep are injectable so the limiter can be tested deterministically
without real time passing.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

# Refilling is `elapsed * rate`, and `elapsed` is a difference of two floats. At
# clock values in the thousands of seconds that difference loses enough precision
# that a bucket which *should* hold exactly one token holds 0.9999999999999432.
# Without a tolerance the caller then asks to wait ~1e-15s, which is below the
# resolution of the clock it is waiting on, so time never advances and acquire()
# spins forever. Compare with a tolerance, and never sleep for less than a
# resolvable interval.
_TOKEN_EPSILON = 1e-9
_MIN_SLEEP_SECONDS = 1e-6


class RateLimiter:
    """Allows at most `rate_per_sec` acquisitions per second, averaged over time.

    A bucket of `capacity` tokens refills continuously at `rate_per_sec`. Callers
    block in `acquire()` until a token is available. Shared safely across threads.
    """

    def __init__(
        self,
        rate_per_sec: float,
        capacity: float | None = None,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if rate_per_sec <= 0:
            raise ValueError("rate_per_sec must be positive")
        self.rate_per_sec = rate_per_sec
        # Default capacity of 1 means strictly paced requests with no burst. A
        # burst would let a fresh process fire N requests instantly and trip the
        # SEC's limiter before our own average has any say.
        self.capacity = capacity if capacity is not None else 1.0
        if self.capacity <= 0:
            raise ValueError("capacity must be positive")
        self._monotonic = monotonic
        self._sleep = sleep
        self._tokens = self.capacity
        self._updated_at = monotonic()
        self._lock = threading.Lock()

    def _refill_locked(self) -> None:
        now = self._monotonic()
        elapsed = now - self._updated_at
        if elapsed > 0:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate_per_sec)
            self._updated_at = now

    def acquire(self, tokens: float = 1.0) -> float:
        """Block until `tokens` are available. Returns the seconds actually waited."""
        if tokens <= 0:
            return 0.0
        if tokens > self.capacity:
            raise ValueError(f"cannot acquire {tokens} tokens from a bucket of {self.capacity}")

        waited = 0.0
        while True:
            with self._lock:
                self._refill_locked()
                if self._tokens + _TOKEN_EPSILON >= tokens:
                    self._tokens = max(0.0, self._tokens - tokens)
                    return waited
                deficit = tokens - self._tokens
                wait_for = max(deficit / self.rate_per_sec, _MIN_SLEEP_SECONDS)
            # Sleep outside the lock so other threads can refill/observe.
            self._sleep(wait_for)
            waited += wait_for
