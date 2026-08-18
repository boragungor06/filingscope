from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from filingscope.config import Settings


class FakeClock:
    """Deterministic monotonic clock + sleep pair for rate-limiter tests."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    @property
    def total_slept(self) -> float:
        return sum(self.sleeps)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        sec_user_agent="filingscope Test Runner test@example.com",
        data_dir=tmp_path / "data",
        dist_dir=tmp_path / "dist",
    )


@pytest.fixture
def noop_sleep() -> Callable[[float], None]:
    def _sleep(_seconds: float) -> None:
        return None

    return _sleep
