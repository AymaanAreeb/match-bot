"""Moderation and the in-app abuse-report path.

Discord's Developer Policy requires apps to provide a reporting mechanism and
user support, so ``/report`` is not an optional nicety -- it is a condition of
running the bot. Reports land in a table an admin can work through, and the
moderation actions here are the ones that resolve them.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import Database
from ..enums import ListingStatus, ReportReason
from ..errors import ValidationError
from ..logging_config import get_logger
from ..models import AbuseReport, BotBan, Listing
from ..outbox.repository import OutboxKind, enqueue

log = get_logger(__name__)


class ModerationService:
    def __init__(self, *, database: Database) -> None:
        self._db = database

    # --- reporting --------------------------------------------------------
    async def report(
        self,
        *,
        guild_id: int,
        reporter_user_id: int,
        reported_user_id: int,
        reason: ReportReason,
        details: str | None = None,
        listing_id: int | None = None,
        now: dt.datetime | None = None,
    ) -> AbuseReport:
        now = now or dt.datetime.now(dt.UTC)
        if reporter_user_id == reported_user_id:
            raise ValidationError("self-report", user_message="You can't report yourself.")

        async with self._db.transaction() as session:
            # Rate-limit reports per reporter/target pair: a report queue that
            # can be flooded is a harassment vector rather than a safety tool.
            recent = (
                await session.execute(
                    select(func.count())
                    .select_from(AbuseReport)
                    .where(
                        AbuseReport.guild_id == guild_id,
                        AbuseReport.reporter_user_id == reporter_user_id,
                        AbuseReport.reported_user_id == reported_user_id,
                        AbuseReport.created_at >= now - dt.timedelta(hours=24),
                    )
                )
            ).scalar() or 0
            if int(recent) >= 3:
                raise ValidationError(
                    "report flood",
                    user_message=(
                        "You've already reported this user recently. A moderator "
                        "will review the existing reports."
                    ),
                )

            report = AbuseReport(
                guild_id=guild_id,
                reporter_user_id=reporter_user_id,
                reported_user_id=reported_user_id,
                listing_id=listing_id,
                reason=reason,
                details=(details or "").strip()[:1000] or None,
                created_at=now,
            )
            session.add(report)
            await session.flush()

        log.warning(
            "moderation.report_filed",
            report_id=report.id,
            guild_id=guild_id,
            reason=reason.value,
            listing_id=listing_id,
        )
        return report

    async def open_reports(self, *, guild_id: int, limit: int = 25) -> list[AbuseReport]:
        async with self._db.session() as session:
            return list(
                (
                    await session.execute(
                        select(AbuseReport)
                        .where(
                            AbuseReport.guild_id == guild_id,
                            AbuseReport.handled.is_(False),
                        )
                        .order_by(AbuseReport.created_at.asc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )

    async def resolve_report(self, *, guild_id: int, report_id: int, handled_by: int) -> bool:
        async with self._db.transaction() as session:
            result = await session.execute(
                update(AbuseReport)
                .where(
                    AbuseReport.id == report_id,
                    AbuseReport.guild_id == guild_id,
                    AbuseReport.handled.is_(False),
                )
                .values(handled=True, handled_by=handled_by)
            )
        return bool(result.rowcount)

    # --- enforcement ------------------------------------------------------
    async def ban(
        self,
        *,
        guild_id: int,
        user_id: int,
        banned_by: int,
        reason: str | None = None,
        remove_listings: bool = True,
        notify: bool = True,
        now: dt.datetime | None = None,
    ) -> int:
        """Block a user from the bot in this guild. Returns listings removed.

        Guild-scoped on purpose: one server's moderators do not get to decide
        who may trade in another's.
        """
        now = now or dt.datetime.now(dt.UTC)
        removed = 0
        async with self._db.transaction() as session:
            await session.execute(
                pg_insert(BotBan)
                .values(
                    guild_id=guild_id,
                    user_id=user_id,
                    banned_by=banned_by,
                    reason=(reason or "").strip()[:500] or None,
                    created_at=now,
                )
                .on_conflict_do_update(
                    index_elements=[BotBan.guild_id, BotBan.user_id],
                    set_={"reason": reason, "banned_by": banned_by},
                )
            )
            if remove_listings:
                result = await session.execute(
                    update(Listing)
                    .where(
                        Listing.guild_id == guild_id,
                        Listing.user_id == user_id,
                        Listing.status == ListingStatus.ACTIVE,
                    )
                    .values(status=ListingStatus.CANCELLED, updated_at=now)
                )
                removed = int(result.rowcount or 0)
            if notify:
                await enqueue(
                    session,
                    guild_id=guild_id,
                    recipient_user_id=user_id,
                    kind=OutboxKind.MODERATION_NOTICE,
                    payload={
                        "action": "banned",
                        "guild_id": guild_id,
                        "reason": reason,
                        "listings_removed": removed,
                    },
                    discriminator=f"ban:{int(now.timestamp())}",
                )

        log.warning(
            "moderation.user_banned",
            guild_id=guild_id,
            user_id=user_id,
            by=banned_by,
            listings_removed=removed,
        )
        return removed

    async def unban(self, *, guild_id: int, user_id: int) -> bool:
        from sqlalchemy import delete

        async with self._db.transaction() as session:
            result = await session.execute(
                delete(BotBan).where(BotBan.guild_id == guild_id, BotBan.user_id == user_id)
            )
        log.info("moderation.user_unbanned", guild_id=guild_id, user_id=user_id)
        return bool(result.rowcount)

    async def is_banned(self, session: AsyncSession, *, guild_id: int, user_id: int) -> bool:
        found = await session.execute(
            select(BotBan.user_id).where(BotBan.guild_id == guild_id, BotBan.user_id == user_id)
        )
        return found.scalar() is not None

    async def remove_listing(
        self,
        *,
        guild_id: int,
        listing_id: int,
        moderator_id: int,
        reason: str | None = None,
        now: dt.datetime | None = None,
    ) -> Listing:
        now = now or dt.datetime.now(dt.UTC)
        async with self._db.transaction() as session:
            listing = await session.get(Listing, listing_id)
            if listing is None or listing.guild_id != guild_id:
                raise ValidationError(
                    f"listing {listing_id} not in guild {guild_id}",
                    user_message="I couldn't find that listing in this server.",
                )
            listing.status = ListingStatus.CANCELLED
            listing.updated_at = now
            await enqueue(
                session,
                guild_id=guild_id,
                recipient_user_id=listing.user_id,
                kind=OutboxKind.MODERATION_NOTICE,
                payload={
                    "action": "listing_removed",
                    "guild_id": guild_id,
                    "listing_name": listing.name_raw,
                    "reason": reason,
                },
                listing_id=listing_id,
                discriminator="removed",
            )

        log.warning(
            "moderation.listing_removed",
            listing_id=listing_id,
            guild_id=guild_id,
            by=moderator_id,
        )
        return listing
