"""Integration fixtures -- a real PostgreSQL.

These do not mock the database, and could not usefully: ``pg_trgm``, ``ON
CONFLICT``, ``FOR UPDATE SKIP LOCKED`` and JSONB containment are the parts of
the design most likely to be wrong, and none of them has a meaningful in-memory
stand-in. The schema is built by running the Alembic migrations, so the
migration itself is exercised on every run rather than trusted.

Set ``WHMATCH_TEST_DATABASE_URL`` to enable. Without it the whole tier skips.
"""

from __future__ import annotations

import datetime as dt
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import text

from whmatch.config import Settings
from whmatch.db import Database
from whmatch.enums import Side
from whmatch.matching.engine import MatchEngine
from whmatch.matching.normalize import RuleNormalizer
from whmatch.models import Listing
from whmatch.packs.registry import PackRegistry
from whmatch.packs.schema import PackConfig
from whmatch.services.analytics import AnalyticsService
from whmatch.services.guilds import GuildConfigService
from whmatch.services.listings import ListingService
from whmatch.services.ratelimit import AbuseGuard, SlidingWindowLimiter

ROOT = Path(__file__).resolve().parents[2]
TEST_DSN = os.getenv("WHMATCH_TEST_DATABASE_URL")

pytestmark = pytest.mark.integration

TABLES = (
    "outbox",
    "trade_confirmations",
    "match_events",
    "abuse_reports",
    "listings",
    "reputation",
    "bot_bans",
    "daily_stats",
    "guild_configs",
    "normalization_cache",
)


@pytest.fixture(autouse=True)
def _require_database() -> None:
    """Skip this directory when no test database is configured.

    An autouse fixture rather than ``pytest_collection_modifyitems``: a
    collection hook in a sub-directory conftest still receives the *whole*
    session's items, and would skip the unit tier too.
    """
    if TEST_DSN is None:
        pytest.skip("set WHMATCH_TEST_DATABASE_URL to run integration tests")


@pytest.fixture(scope="session")
def integration_settings() -> Settings:
    if TEST_DSN is None:
        pytest.skip("WHMATCH_TEST_DATABASE_URL is not set")
    return Settings(
        discord_token="test-token-not-real",  # type: ignore[arg-type]
        database_url=TEST_DSN,  # type: ignore[arg-type]
        metrics_enabled=False,
        log_json=False,
        min_account_age_hours=0,
        outbox_batch_size=10,
        outbox_base_backoff_seconds=1.0,
    )


@pytest.fixture(scope="session")
def _migrated(integration_settings: Settings) -> None:
    """Build the schema by running the migrations, once per session."""
    from alembic import command
    from alembic.config import Config

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    os.environ["WHMATCH_DATABASE_URL"] = integration_settings.dsn
    command.downgrade(config, "base")
    command.upgrade(config, "head")


@pytest.fixture
async def database(integration_settings: Settings, _migrated: None) -> AsyncIterator[Database]:
    db = Database(integration_settings)
    async with db.transaction() as session:
        await session.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
    try:
        yield db
    finally:
        await db.dispose()


@pytest.fixture
async def registry(database: Database) -> PackRegistry:
    packs = PackRegistry()
    async with database.transaction() as session:
        await packs.sync_builtin(session, overwrite=True)
    async with database.session() as session:
        await packs.refresh(session)
    return packs


@pytest.fixture
def listing_service(database: Database, integration_settings: Settings) -> ListingService:
    return ListingService(
        database=database,
        settings=integration_settings,
        engine=MatchEngine(integration_settings),
        guard=AbuseGuard(
            integration_settings,
            limiter=SlidingWindowLimiter(limit=10_000, per_seconds=1.0),
        ),
        guilds=GuildConfigService(),
        analytics=AnalyticsService(),
        normalizer=RuleNormalizer(),
    )


GUILD = 100_000_000_000_000_001


@pytest.fixture
def make_listing(listing_service: ListingService, registry: PackRegistry):
    """Post a listing through the real ingest path."""

    async def _make(
        side: Side,
        item: str,
        *,
        user_id: int,
        category: str = "collectibles-graded",
        price: float | None = None,
        quantity: int = 1,
        attributes: dict[str, object] | None = None,
        guild_id: int = GUILD,
    ):
        pack = registry.get(category)
        return await listing_service.create(
            guild_id=guild_id,
            channel_id=None,
            user_id=user_id,
            side=side,
            pack=pack,
            item=item,
            price=price,
            quantity=quantity,
            attributes=attributes or {"condition": "Near mint"},
            account_created_at=dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
        )

    return _make


@pytest.fixture
async def stale_listing(database: Database):
    """Insert a listing directly, bypassing validation, for lifecycle tests."""

    async def _insert(**overrides: object) -> Listing:
        now = dt.datetime.now(dt.UTC)
        defaults: dict[str, object] = {
            "guild_id": GUILD,
            "user_id": 1,
            "side": Side.HAVE,
            "category": "collectibles-graded",
            "name_raw": "thing",
            "name_norm": "thing",
            "quantity": 1,
            "created_at": now,
            "updated_at": now,
            "expires_at": now + dt.timedelta(days=1),
            "attributes": {},
        }
        defaults.update(overrides)
        listing = Listing(**defaults)  # type: ignore[arg-type]
        async with database.transaction() as session:
            session.add(listing)
            await session.flush()
            session.expunge(listing)
        return listing

    return _insert


@pytest.fixture
def collectibles_pack(registry: PackRegistry) -> PackConfig:
    return registry.get("collectibles-graded")
