"""Abuse limits: command rate, account age, listing caps, bans.

The scam literature on virtual-item trading points repeatedly at throwaway
accounts, so the cheapest defence is friction on new ones: a minimum account
age and a per-user command rate together make bulk listing spam expensive
without inconveniencing a regular trader.
"""

from __future__ import annotations

import datetime as dt
import time
from collections import defaultdict, deque

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..enums import ListingStatus
from ..errors import AccountTooNewError, ListingLimitError, RateLimitedError, UserBannedError
from ..models import BotBan, GuildConfig, Listing


class SlidingWindowLimiter:
    """Per-key sliding window. Pure and clock-injectable, so it unit-tests cleanly."""

    def __init__(self, limit: int, per_seconds: float, *, max_keys: int = 50_000) -> None:
        self.limit = max(limit, 1)
        self.per_seconds = per_seconds
        self.max_keys = max_keys
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def retry_after(self, key: str, *, now: float | None = None) -> float | None:
        """Seconds until ``key`` may act again, or None if it may act now.

        Non-mutating on the deny path: a rejected attempt does not extend the
        window, so hammering the command cannot lengthen the cooldown.
        """
        now = now if now is not None else time.monotonic()
        window = self._hits[key]
        cutoff = now - self.per_seconds
        while window and window[0] <= cutoff:
            window.popleft()

        if len(window) >= self.limit:
            return max(window[0] + self.per_seconds - now, 0.0)

        window.append(now)
        self._prune(now)
        return None

    def _prune(self, now: float) -> None:
        """Drop keys whose windows have emptied, so the map cannot grow forever."""
        if len(self._hits) <= self.max_keys:
            return
        stale = [k for k, v in self._hits.items() if not v or v[-1] <= now - self.per_seconds]
        for key in stale:
            del self._hits[key]

    def reset(self, key: str | None = None) -> None:
        if key is None:
            self._hits.clear()
        else:
            self._hits.pop(key, None)


class AbuseGuard:
    """Every gate a listing has to clear before it is written."""

    def __init__(self, settings: Settings, limiter: SlidingWindowLimiter | None = None) -> None:
        self._settings = settings
        self.limiter = limiter or SlidingWindowLimiter(
            settings.user_command_rate, settings.user_command_per_seconds
        )

    def check_rate(self, guild_id: int, user_id: int, command: str = "*") -> None:
        retry_after = self.limiter.retry_after(f"{guild_id}:{user_id}:{command}")
        if retry_after is not None:
            raise RateLimitedError(
                f"user {user_id} rate limited on {command}",
                retry_after=retry_after,
                user_message=(f"You're doing that too fast. Try again in {retry_after:.0f}s."),
            )

    def check_account_age(
        self,
        account_created_at: dt.datetime | None,
        guild_config: GuildConfig | None,
        *,
        now: dt.datetime | None = None,
    ) -> None:
        minimum = self._settings.min_account_age_hours
        if guild_config is not None and guild_config.min_account_age_hours is not None:
            minimum = guild_config.min_account_age_hours
        if minimum <= 0 or account_created_at is None:
            return

        now = now or dt.datetime.now(dt.UTC)
        if account_created_at.tzinfo is None:
            account_created_at = account_created_at.replace(tzinfo=dt.UTC)
        age_hours = (now - account_created_at).total_seconds() / 3600
        if age_hours < minimum:
            wait = minimum - age_hours
            raise AccountTooNewError(
                f"account age {age_hours:.1f}h below {minimum}h",
                user_message=(
                    "This server requires accounts to be at least "
                    f"{minimum} hours old before posting. Try again in about "
                    f"{max(wait, 1):.0f} hours."
                ),
            )

    async def check_not_banned(self, session: AsyncSession, *, guild_id: int, user_id: int) -> None:
        banned = await session.execute(
            select(BotBan.user_id).where(BotBan.guild_id == guild_id, BotBan.user_id == user_id)
        )
        if banned.scalar() is not None:
            raise UserBannedError(f"user {user_id} is banned in guild {guild_id}")

    async def check_listing_cap(
        self,
        session: AsyncSession,
        *,
        guild_id: int,
        user_id: int,
        guild_config: GuildConfig | None,
        now: dt.datetime | None = None,
    ) -> int:
        cap = self._settings.max_active_listings_per_user
        if guild_config is not None and guild_config.max_active_listings_per_user is not None:
            cap = guild_config.max_active_listings_per_user

        now = now or dt.datetime.now(dt.UTC)
        active = await session.execute(
            select(func.count())
            .select_from(Listing)
            .where(
                Listing.guild_id == guild_id,
                Listing.user_id == user_id,
                Listing.status == ListingStatus.ACTIVE,
                Listing.expires_at > now,
            )
        )
        count = int(active.scalar() or 0)
        if count >= cap:
            raise ListingLimitError(
                f"user {user_id} has {count} active listings (cap {cap})",
                user_message=(
                    f"You already have {count} active listings here (limit {cap}). "
                    "Cancel one with `/cancel` before posting another."
                ),
            )
        return count
