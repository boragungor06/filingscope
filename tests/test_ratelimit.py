from __future__ import annotations

import threading

import pytest

from filingscope.sources.ratelimit import RateLimiter
from tests.conftest import FakeClock


def _limiter(clock: FakeClock, rate: float = 10.0, capacity: float | None = None) -> RateLimiter:
    return RateLimiter(rate, capacity, monotonic=clock.monotonic, sleep=clock.sleep)


def test_first_acquire_is_free(clock: FakeClock) -> None:
    rl = _limiter(clock)
    assert rl.acquire() == 0.0
    assert clock.total_slept == 0.0


def test_second_acquire_waits_one_interval(clock: FakeClock) -> None:
    rl = _limiter(clock, rate=10.0)
    rl.acquire()
    waited = rl.acquire()
    assert waited == pytest.approx(0.1)


def test_sustained_rate_matches_configuration(clock: FakeClock) -> None:
    """20 requests at 8/s must span at least 19 intervals of elapsed time."""
    rl = _limiter(clock, rate=8.0)
    for _ in range(20):
        rl.acquire()
    assert clock.now == pytest.approx(19 / 8.0)


def test_tokens_accrue_while_idle(clock: FakeClock) -> None:
    rl = _limiter(clock, rate=10.0, capacity=5.0)
    clock.now += 1.0  # idle a full second -> bucket refills to capacity
    for _ in range(5):
        assert rl.acquire() == 0.0
    assert rl.acquire() == pytest.approx(0.1)


def test_capacity_caps_the_burst(clock: FakeClock) -> None:
    rl = _limiter(clock, rate=10.0, capacity=3.0)
    clock.now += 100.0  # idle far longer than it takes to fill
    for _ in range(3):
        assert rl.acquire() == 0.0
    assert rl.acquire() > 0.0


def test_default_capacity_is_one_so_a_cold_start_cannot_burst(clock: FakeClock) -> None:
    rl = _limiter(clock, rate=10.0)
    clock.now += 100.0
    assert rl.acquire() == 0.0
    assert rl.acquire() == pytest.approx(0.1)


def test_does_not_starve_on_float_imprecision(clock: FakeClock) -> None:
    """Regression: elapsed-time float error left the bucket at 0.999...94 tokens.

    The resulting wait was ~1e-15s, below the clock's resolution, so time never
    advanced and acquire() spun forever. Any clock offset large enough to lose
    precision in the subtraction must still terminate.
    """
    for offset in (100.0, 1_000.0, 86_400.0):
        c = FakeClock()
        rl = _limiter(c, rate=10.0, capacity=3.0)
        c.now += offset
        for _ in range(3):
            assert rl.acquire() == 0.0
        assert rl.acquire() > 0.0


def test_rejects_impossible_request(clock: FakeClock) -> None:
    rl = _limiter(clock, rate=10.0, capacity=2.0)
    with pytest.raises(ValueError):
        rl.acquire(3.0)


def test_rejects_bad_construction() -> None:
    with pytest.raises(ValueError):
        RateLimiter(0)
    with pytest.raises(ValueError):
        RateLimiter(1.0, 0)


def test_threads_share_the_budget() -> None:
    """Real clock, real threads: 12 acquisitions at 20/s must take >= 11/20 s."""
    import time

    rl = RateLimiter(20.0)
    start = time.monotonic()
    threads = [threading.Thread(target=rl.acquire) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - start
    assert elapsed >= 11 / 20.0
