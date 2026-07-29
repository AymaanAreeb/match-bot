"""Shared fixtures.

The unit tier needs no database and no Discord connection: the matching core is
pure by construction, which is what lets the pyramid be wide at the bottom.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("WHMATCH_DISCORD_TOKEN", "test-token-not-real")
os.environ.setdefault(
    "WHMATCH_DATABASE_URL", "postgresql+psycopg://whmatch:whmatch@localhost:5432/whmatch_test"
)

from whmatch.config import Settings
from whmatch.db import ensure_compatible_event_loop_policy
from whmatch.packs.registry import load_builtin_packs
from whmatch.packs.schema import PackConfig

# Tests must not read the developer's local .env. Without this, whatever
# happens to be in that gitignored file silently becomes test configuration --
# a `WHMATCH_MIN_ACCOUNT_AGE_HOURS=0` there makes the account-age tests pass
# for the wrong reason, or fail for no reason at all.
Settings.model_config["env_file"] = None

# Before pytest-asyncio builds any loop: psycopg's async driver cannot run on
# Windows' default ProactorEventLoop.
ensure_compatible_event_loop_policy()

BUILTIN_DIR = Path(__file__).resolve().parents[1] / "src" / "whmatch" / "packs" / "builtin"


@pytest.fixture(scope="session")
def settings() -> Settings:
    return Settings(
        discord_token="test-token-not-real",  # type: ignore[arg-type]
        database_url="postgresql+psycopg://whmatch:whmatch@localhost:5432/whmatch_test",  # type: ignore[arg-type]
        environment="development",
        log_json=False,
        metrics_enabled=False,
    )


@pytest.fixture(scope="session")
def builtin_packs() -> dict[str, PackConfig]:
    return {pack.category: pack for pack in load_builtin_packs(BUILTIN_DIR)}


@pytest.fixture(scope="session")
def collectibles(builtin_packs: dict[str, PackConfig]) -> PackConfig:
    return builtin_packs["collectibles-graded"]


@pytest.fixture(scope="session")
def gaming(builtin_packs: dict[str, PackConfig]) -> PackConfig:
    return builtin_packs["gaming-items"]


@pytest.fixture(scope="session")
def freelance(builtin_packs: dict[str, PackConfig]) -> PackConfig:
    return builtin_packs["freelance-gigs"]


@pytest.fixture
def minimal_pack() -> PackConfig:
    """A pack with one of every attribute mode, for exercising the scorer."""
    return PackConfig.from_json(
        {
            "category": "test-pack",
            "display_name": "Test Pack",
            "abbreviations": {"nm": "near mint", "rev holo": "reverse holofoil"},
            "stopwords": ["the"],
            "name": {"weight": 6.0, "m_probability": 0.99},
            "price": {"enabled": True, "weight": 1.5, "tolerance_pct": 0.1},
            "quantity": {"enabled": True, "weight": 0.3},
            "thresholds": {
                "auto_notify": 0.9,
                "possible_match": 0.6,
                "prior_match_probability": 0.15,
            },
            "attributes": [
                {
                    "key": "game",
                    "label": "Game",
                    "mode": "exact",
                    "gate": True,
                    "weight": 0.5,
                },
                {
                    "key": "condition",
                    "label": "Condition",
                    "mode": "ordinal",
                    "comparison": "want_at_least",
                    "tolerance": 1.0,
                    "weight": 1.4,
                    "choices": ["Poor", "Played", "Good", "Near mint", "Mint"],
                },
                {
                    "key": "grade",
                    "label": "Grade",
                    "type": "number",
                    "mode": "numeric",
                    "comparison": "want_at_least",
                    "tolerance": 0.5,
                    "weight": 1.0,
                    "min_value": 1.0,
                    "max_value": 10.0,
                },
                {
                    "key": "skills",
                    "label": "Skills",
                    "type": "string_set",
                    "mode": "set_overlap",
                    "overlap": "want_coverage",
                    "weight": 2.0,
                },
                {
                    "key": "set_name",
                    "label": "Set",
                    "mode": "fuzzy",
                    "weight": 2.0,
                },
                {
                    "key": "foil",
                    "label": "Foil",
                    "type": "boolean",
                    "mode": "exact",
                    "weight": 0.4,
                },
            ],
        }
    )
