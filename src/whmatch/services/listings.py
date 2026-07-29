"""Listing ingest: validate, normalise, persist, match -- in one transaction.

This is where the transactional outbox earns its keep. The listing row, every
``match_events`` row the pass produces, and every notification staged for
delivery are written inside a single ``db.transaction()``. Either the whole
thing commits or none of it does; there is no state where a match exists but
its notification was lost, and none where a DM went out for a listing that was
rolled back.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import Database
from ..enums import ListingStatus, Side
from ..errors import NotPermittedError, ValidationError
from ..logging_config import get_logger
from ..matching.engine import MatchEngine, MatchOutcome
from ..matching.normalize import Normalizer, RuleNormalizer
from ..metrics import ACTIVE_LISTINGS, LISTINGS_CREATED
from ..models import GuildConfig, Listing
from ..packs.schema import PackConfig
from ..packs.validation import validate_listing
from .analytics import AnalyticsService
from .guilds import GuildConfigService
from .ratelimit import AbuseGuard

log = get_logger(__name__)


@dataclass(slots=True)
class CreateListingResult:
    listing: Listing
    outcome: MatchOutcome
    expires_at: dt.datetime


class ListingService:
    """Create, cancel and query listings."""

    def __init__(
        self,
        *,
        database: Database,
        settings: Settings,
        engine: MatchEngine,
        guard: AbuseGuard,
        guilds: GuildConfigService | None = None,
        analytics: AnalyticsService | None = None,
        normalizer: Normalizer | None = None,
    ) -> None:
        self._db = database
        self._settings = settings
        self._engine = engine
        self._guard = guard
        self._guilds = guilds or GuildConfigService()
        self._analytics = analytics or AnalyticsService()
        self._normalizer: Normalizer = normalizer or RuleNormalizer()

    def _expiry(
        self, guild_config: GuildConfig | None, now: dt.datetime, override_hours: int | None
    ) -> dt.datetime:
        hours = override_hours
        if hours is None and guild_config is not None and guild_config.expiry_hours is not None:
            hours = guild_config.expiry_hours
        if hours is None:
            hours = self._settings.default_expiry_hours
        hours = max(1, min(hours, 8_760))
        return now + dt.timedelta(hours=hours)

    async def create(
        self,
        *,
        guild_id: int,
        channel_id: int | None,
        user_id: int,
        side: Side,
        pack: PackConfig,
        item: str,
        price: float | Decimal | str | None = None,
        quantity: int = 1,
        notes: str | None = None,
        attributes: dict[str, Any] | None = None,
        account_created_at: dt.datetime | None = None,
        expiry_hours: int | None = None,
        now: dt.datetime | None = None,
    ) -> CreateListingResult:
        """Validate and persist a listing, then run a match pass over it."""
        now = now or dt.datetime.now(dt.UTC)

        # Cheap, purely local checks first: no point opening a transaction for
        # input that a length rule is going to reject.
        self._guard.check_rate(guild_id, user_id, side.value)
        validated = validate_listing(
            pack,
            side=side,
            name=item,
            price=price,
            quantity=quantity,
            notes=notes,
            attributes=attributes,
        )

        normalized = await self._normalizer.normalize(validated.name, pack)
        if not normalized.norm:
            raise ValidationError(
                "name normalised to nothing",
                user_message="That item name doesn't contain anything searchable.",
            )

        # The model may recover attributes the user did not fill in, but never
        # overrides one they did: an explicit answer always wins over inference.
        merged_attributes = dict(validated.attributes)
        for key, value in (normalized.inferred or {}).items():
            merged_attributes.setdefault(key, value)

        async with self._db.transaction() as session:
            guild_config = await self._guilds.get_or_create(
                session, guild_id, default_category=pack.category
            )
            await self._guard.check_not_banned(session, guild_id=guild_id, user_id=user_id)
            self._guard.check_account_age(account_created_at, guild_config, now=now)
            await self._guard.check_listing_cap(
                session,
                guild_id=guild_id,
                user_id=user_id,
                guild_config=guild_config,
                now=now,
            )

            expires_at = self._expiry(guild_config, now, expiry_hours)
            listing = Listing(
                guild_id=guild_id,
                channel_id=channel_id,
                user_id=user_id,
                side=side,
                category=pack.category,
                name_raw=validated.name,
                name_norm=normalized.norm,
                price=validated.price,
                quantity=validated.quantity,
                notes=validated.notes,
                status=ListingStatus.ACTIVE,
                attributes=merged_attributes,
                created_at=now,
                expires_at=expires_at,
            )
            session.add(listing)
            # The matcher needs the listing's id to write match_events rows
            # against it, and those rows must land in this same transaction.
            await session.flush()

            outcome = await self._engine.run_for_listing(
                session,
                listing=listing,
                pack=pack,
                guild_config=guild_config,
                now=now,
            )

            await self._analytics.record_listing(
                session,
                guild_id=guild_id,
                category=pack.category,
                day=now.date(),
                pairs_scored=outcome.scored,
                matches_auto=len(outcome.matches),
                matches_possible=len(outcome.possibles),
            )

        LISTINGS_CREATED.inc(category=pack.category, side=side.value)
        log.info(
            "listing.created",
            listing_id=listing.id,
            guild_id=guild_id,
            category=pack.category,
            side=side.value,
            normalizer=normalized.source,
            matches=len(outcome.matches),
            possibles=len(outcome.possibles),
        )
        return CreateListingResult(listing=listing, outcome=outcome, expires_at=expires_at)

    async def cancel(
        self, *, guild_id: int, user_id: int, listing_id: int, is_moderator: bool = False
    ) -> Listing:
        """Cancel one listing. Only its owner, or a moderator, may do so."""
        async with self._db.transaction() as session:
            listing = await session.get(Listing, listing_id)
            if listing is None or listing.guild_id != guild_id:
                raise ValidationError(
                    f"listing {listing_id} not found in guild {guild_id}",
                    user_message="I couldn't find that listing in this server.",
                )
            if listing.user_id != user_id and not is_moderator:
                raise NotPermittedError(
                    f"user {user_id} may not cancel listing {listing_id}",
                    user_message="That listing isn't yours.",
                )
            if listing.status is not ListingStatus.ACTIVE:
                raise ValidationError(
                    f"listing {listing_id} already {listing.status.value}",
                    user_message=f"That listing is already {listing.status.value}.",
                )
            listing.status = ListingStatus.CANCELLED
            await session.flush()

        log.info("listing.cancelled", listing_id=listing_id, by=user_id, moderator=is_moderator)
        return listing

    async def list_for_user(
        self,
        *,
        guild_id: int,
        user_id: int,
        include_inactive: bool = False,
        limit: int = 25,
    ) -> list[Listing]:
        stmt = select(Listing).where(Listing.guild_id == guild_id, Listing.user_id == user_id)
        if not include_inactive:
            stmt = stmt.where(Listing.status == ListingStatus.ACTIVE)
        stmt = stmt.order_by(Listing.created_at.desc()).limit(limit)
        async with self._db.session() as session:
            return list((await session.execute(stmt)).scalars().all())

    async def get(self, listing_id: int) -> Listing | None:
        async with self._db.session() as session:
            return await session.get(Listing, listing_id)

    async def expire_due(self, *, now: dt.datetime | None = None, limit: int = 500) -> int:
        """Retire listings past their expiry. Returns how many were retired."""
        now = now or dt.datetime.now(dt.UTC)
        async with self._db.transaction() as session:
            due = (
                (
                    await session.execute(
                        select(Listing.id)
                        .where(
                            Listing.status == ListingStatus.ACTIVE,
                            Listing.expires_at <= now,
                        )
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            if not due:
                return 0
            await session.execute(
                update(Listing)
                .where(Listing.id.in_(due))
                .values(status=ListingStatus.EXPIRED, updated_at=now)
            )

        log.info("listing.expired_batch", count=len(due))
        return len(due)

    async def refresh_active_gauge(self, session: AsyncSession | None = None) -> None:
        """Publish active-listing counts for the saturation dashboard."""
        from sqlalchemy import func

        stmt = (
            select(Listing.category, Listing.side, func.count())
            .where(Listing.status == ListingStatus.ACTIVE)
            .group_by(Listing.category, Listing.side)
        )
        if session is not None:
            rows = (await session.execute(stmt)).all()
        else:
            async with self._db.session() as own_session:
                rows = (await own_session.execute(stmt)).all()
        for category, side, count in rows:
            ACTIVE_LISTINGS.set(float(count), category=category, side=Side(side).value)
