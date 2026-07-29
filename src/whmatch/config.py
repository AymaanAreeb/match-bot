"""Application configuration.

Twelve-Factor App, Factor III: config comes from the environment, never the
codebase. The litmus test the factor sets -- "whether the codebase could be made
open source at any moment, without compromising any credentials" -- is the
reason the token and DSN are ``SecretStr`` and are never logged or echoed.

Precedence for a matching threshold, lowest to highest:

    Settings (env)  <  niche pack config  <  per-guild /config override
"""

from __future__ import annotations

import functools
from typing import Annotated, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Probability = Annotated[float, Field(ge=0.0, le=1.0)]


class Settings(BaseSettings):
    """Process-wide configuration, read once at startup."""

    model_config = SettingsConfigDict(
        env_prefix="WHMATCH_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        # Fields with an env alias (the token, the DSN, the API key) would
        # otherwise be settable *only* by that alias, which makes constructing
        # a Settings object in a test or a script needlessly awkward.
        populate_by_name=True,
    )

    # --- Secrets -----------------------------------------------------------
    discord_token: SecretStr = Field(
        validation_alias=AliasChoices("WHMATCH_DISCORD_TOKEN", "DISCORD_TOKEN"),
        description="Bot token. Never hardcode; rotate via the secret manager.",
    )
    database_url: SecretStr = Field(
        validation_alias=AliasChoices("WHMATCH_DATABASE_URL", "DATABASE_URL"),
        description="SQLAlchemy async DSN, e.g. postgresql+psycopg://user:pw@host/db",
    )

    # --- Runtime -----------------------------------------------------------
    environment: Literal["development", "staging", "production"] = "development"
    log_level: str = "INFO"
    log_json: bool = True
    metrics_enabled: bool = True
    metrics_host: str = "0.0.0.0"  # noqa: S104 - container listener, bound by the platform
    metrics_port: int = Field(default=9090, ge=1, le=65535)
    dev_guild_id: int | None = Field(
        default=None,
        description="Register commands to this guild only. Global commands can "
        "take up to an hour to propagate; guild commands are instant.",
    )

    # --- Database ----------------------------------------------------------
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_echo: bool = False
    db_statement_timeout_ms: int = Field(default=10_000, ge=100)

    # --- Matching defaults -------------------------------------------------
    blocking_threshold: Probability = 0.30
    blocking_candidate_limit: int = Field(default=200, ge=1, le=5_000)
    auto_notify_threshold: Probability = 0.90
    possible_match_threshold: Probability = 0.60
    prior_match_probability: Probability = 0.05

    # --- Lifecycle ---------------------------------------------------------
    default_expiry_hours: int = Field(default=336, ge=1, le=8_760)
    expiry_sweep_seconds: float = Field(default=300.0, ge=5.0)
    hard_delete_after_hours: int = Field(
        default=720,
        ge=1,
        description="GDPR 5(1)(e) storage limitation: rows are hard-deleted, not "
        "just flagged, this long after they leave the active pool.",
    )

    # --- Outbox relay ------------------------------------------------------
    outbox_poll_seconds: float = Field(default=2.0, ge=0.1, le=60.0)
    outbox_batch_size: int = Field(default=25, ge=1, le=500)
    outbox_max_attempts: int = Field(default=6, ge=1, le=25)
    outbox_base_backoff_seconds: float = Field(default=5.0, ge=0.1)
    outbox_max_backoff_seconds: float = Field(default=3600.0, ge=1.0)
    outbox_jitter_ratio: Probability = 0.20

    # --- Discord safety valves --------------------------------------------
    # Cloudflare temporarily IP-bans an app that emits 10,000 invalid
    # (401/403/429) responses inside 10 minutes. A matcher that DMs strangers
    # collects 403s ("Cannot send messages to this user") in bulk, so we keep a
    # budget well under the documented ceiling and stop dialling out at it.
    invalid_request_budget: int = Field(default=2_000, ge=1)
    invalid_request_window_seconds: float = Field(default=600.0, ge=1.0)

    # --- Abuse limits ------------------------------------------------------
    max_active_listings_per_user: int = Field(default=25, ge=1, le=1_000)
    min_account_age_hours: int = Field(default=72, ge=0)
    user_command_rate: int = Field(default=10, ge=1)
    user_command_per_seconds: float = Field(default=60.0, ge=1.0)

    # --- Optional LLM normalisation ---------------------------------------
    llm_normalization_enabled: bool = False
    llm_model: str = "claude-opus-5"
    #: Thinking is on by default on this model; `low` keeps a canonicalisation
    #: call cheap without disabling thinking outright.
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    llm_max_tokens: int = Field(default=4096, ge=256, le=64_000)
    llm_max_calls_per_minute: int = Field(default=30, ge=1)
    llm_timeout_seconds: float = Field(default=8.0, ge=0.5)
    llm_max_retries: int = Field(default=1, ge=0, le=5)
    llm_cache_size: int = Field(default=10_000, ge=16)
    anthropic_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("WHMATCH_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
    )

    # --- Premium Apps stub -------------------------------------------------
    premium_enabled: bool = False
    premium_sku_id: int | None = None

    # --- Legal surface -----------------------------------------------------
    terms_url: str = "https://example.com/terms"
    privacy_url: str = "https://example.com/privacy"
    support_url: str = "https://example.com/support"

    @field_validator("log_level")
    @classmethod
    def _upper_log_level(cls, v: str) -> str:
        level = v.upper()
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
        if level not in allowed:
            raise ValueError(f"log_level must be one of {sorted(allowed)}")
        return level

    def model_post_init(self, __context: object) -> None:
        if self.possible_match_threshold > self.auto_notify_threshold:
            raise ValueError(
                "possible_match_threshold must be <= auto_notify_threshold "
                f"(got {self.possible_match_threshold} > {self.auto_notify_threshold})"
            )
        if self.outbox_max_backoff_seconds < self.outbox_base_backoff_seconds:
            raise ValueError("outbox_max_backoff_seconds must be >= outbox_base_backoff_seconds")
        if self.llm_normalization_enabled and self.anthropic_api_key is None:
            raise ValueError("llm_normalization_enabled=true requires ANTHROPIC_API_KEY")

    @property
    def dsn(self) -> str:
        """The DSN in plaintext. Call at connect time only; never log the result."""
        return self.database_url.get_secret_value()


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load and cache settings.

    Cached so that importing modules can read config without re-parsing the
    environment. Tests call ``get_settings.cache_clear()``.
    """
    return Settings()  # type: ignore[call-arg]  # values come from the environment
