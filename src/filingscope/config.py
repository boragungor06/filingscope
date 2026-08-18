"""Runtime configuration.

Secrets and environment-specific paths live here; behavioural tunables that a
downstream consumer might want to change without editing code also live here.
Everything is validated at import of `get_settings()` so a misconfigured run
fails immediately rather than halfway through a multi-hour backfill.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from pydantic import Field, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The SEC requires a declared User-Agent carrying a contact address. A bare app
# name is not enough — requests without a parseable contact get blocked.
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FILINGSCOPE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- SEC access -------------------------------------------------------
    sec_user_agent: str = Field(
        description='Sent on every SEC request. Format: "<app/company name> <contact email>".'
    )
    # The published ceiling is 10 req/s. We sit under it so a burst of retries
    # or a second process on the same IP cannot push us over.
    sec_rate_limit_per_sec: float = Field(default=8.0, gt=0, le=10.0)
    sec_timeout_seconds: float = Field(default=30.0, gt=0)
    sec_max_retries: int = Field(default=5, ge=0)
    sec_fetch_workers: int = Field(
        default=4,
        ge=1,
        le=16,
        description=(
            "Threads used for batch fetches. The rate limiter is shared and remains "
            "the binding constraint; this only stops per-request latency from "
            "starving the allowed request rate."
        ),
    )

    # --- Storage ----------------------------------------------------------
    data_dir: Path = Field(default=Path("data"))
    dist_dir: Path = Field(default=Path("dist"))

    # --- Reference data ---------------------------------------------------
    # Reserved. Nothing reads this yet: there is no CUSIP->ticker resolution in
    # the engine. Kept so the setting name is stable for whoever adds it, but a
    # value here has no effect today. See .env.example.
    openfigi_api_key: str | None = None

    # --- Derivation tunables ---------------------------------------------
    delta_hold_band_pct: float = Field(
        default=5.0,
        ge=0,
        description=(
            "Split-adjusted share change within +/- this percent is classified HELD "
            "rather than ADDED/TRIMMED."
        ),
    )
    implied_price_floor: float = Field(default=0.10, gt=0)
    implied_price_ceiling: float = Field(default=10_000.0, gt=0)

    @field_validator("sec_user_agent")
    @classmethod
    def _must_carry_contact(cls, v: str) -> str:
        v = v.strip().strip('"').strip("'")
        if not _EMAIL_RE.search(v):
            raise ValueError(
                "sec_user_agent must include a contact email address, e.g. "
                '"filingscope Jane Doe jane@example.com". The SEC blocks requests '
                "without one."
            )
        return v

    @computed_field  # type: ignore[prop-decorator]
    @property
    def raw_dir(self) -> Path:
        """Layer 0 — every fetched byte, keyed by URL. Never deleted, never re-fetched."""
        return self.data_dir / "raw"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def db_path(self) -> Path:
        return self.data_dir / "filingscope.duckdb"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]


def reset_settings_cache() -> None:
    """Test hook — drop the memoised Settings so env changes take effect."""
    get_settings.cache_clear()
