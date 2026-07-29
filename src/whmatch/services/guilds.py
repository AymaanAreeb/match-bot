"""Per-guild configuration."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..errors import ConfigError
from ..logging_config import get_logger
from ..models import GuildConfig

log = get_logger(__name__)

#: Fields `/config` may set. Anything else is not a per-guild concern.
EDITABLE_FIELDS = frozenset(
    {
        "enabled_categories",
        "default_category",
        "auto_notify_threshold",
        "possible_match_threshold",
        "blocking_threshold",
        "expiry_hours",
        "notify_fallback",
        "fallback_channel_id",
        "max_active_listings_per_user",
        "min_account_age_hours",
        "moderator_role_id",
    }
)


class GuildConfigService:
    """Reads and writes ``guild_configs``, creating a default row on demand."""

    async def get(self, session: AsyncSession, guild_id: int) -> GuildConfig | None:
        result = await session.execute(select(GuildConfig).where(GuildConfig.guild_id == guild_id))
        return result.scalar_one_or_none()

    async def get_or_create(
        self, session: AsyncSession, guild_id: int, *, default_category: str | None = None
    ) -> GuildConfig:
        """Fetch the guild's config, inserting a default row if it has none.

        Uses ``ON CONFLICT DO NOTHING`` rather than check-then-insert: two
        listings posted simultaneously in a fresh guild would otherwise race.
        """
        existing = await self.get(session, guild_id)
        if existing is not None:
            return existing

        await session.execute(
            pg_insert(GuildConfig)
            .values(
                guild_id=guild_id,
                enabled_categories=[default_category] if default_category else [],
                default_category=default_category,
            )
            .on_conflict_do_nothing(index_elements=[GuildConfig.guild_id])
        )
        created = await self.get(session, guild_id)
        if created is None:  # pragma: no cover - only if the row vanished mid-transaction
            raise ConfigError(f"could not create config for guild {guild_id}")
        log.info("guild.config_created", guild_id=guild_id, category=default_category)
        return created

    async def update(self, session: AsyncSession, guild_id: int, **changes: Any) -> GuildConfig:
        """Apply validated changes. Unknown keys are a programming error, not user input."""
        unknown = set(changes) - EDITABLE_FIELDS
        if unknown:
            raise ConfigError(f"not editable via /config: {sorted(unknown)}")

        config = await self.get_or_create(session, guild_id)
        for key, value in changes.items():
            setattr(config, key, value)

        if (
            config.auto_notify_threshold is not None
            and config.possible_match_threshold is not None
            and config.possible_match_threshold > config.auto_notify_threshold
        ):
            raise ConfigError(
                "possible-match threshold must be <= auto-notify threshold",
            )

        await session.flush()
        log.info("guild.config_updated", guild_id=guild_id, changed=sorted(changes))
        return config

    async def enable_category(
        self, session: AsyncSession, guild_id: int, category: str
    ) -> GuildConfig:
        config = await self.get_or_create(session, guild_id)
        categories = list(config.enabled_categories or [])
        if category not in categories:
            categories.append(category)
        config.enabled_categories = categories
        if config.default_category is None:
            config.default_category = category
        await session.flush()
        return config

    async def disable_category(
        self, session: AsyncSession, guild_id: int, category: str
    ) -> GuildConfig:
        config = await self.get_or_create(session, guild_id)
        categories = [c for c in (config.enabled_categories or []) if c != category]
        config.enabled_categories = categories
        if config.default_category == category:
            config.default_category = categories[0] if categories else None
        await session.flush()
        return config
