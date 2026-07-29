"""Erasure and retention.

GDPR Article 5(1)(c) requires data to be "adequate, relevant and limited to
what is necessary in relation to the purposes for which they are processed",
and 5(1)(e) requires it be kept "no longer than is necessary for the purposes".
CPRA s.1798.100 says much the same. Two consequences shape this module:

* ``/forget-me`` **hard-deletes**. Soft-deleting a row and calling it erased
  would be a lie, and would leave the data sitting in the same breach surface.
  ``ON DELETE CASCADE`` carries the deletion through match events, outbox rows
  and trade confirmations.
* Everything expires on a clock, whether or not anyone asks. A listing that has
  been expired or cancelled past the retention window is deleted by the sweeper,
  so the steady-state database holds roughly the live market and nothing else.

The counters in ``daily_stats`` survive both, because they never held a user
identifier to begin with.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import Database
from ..enums import ListingStatus
from ..logging_config import get_logger
from ..models import (
    AbuseReport,
    Listing,
    MatchEvent,
    OutboxMessage,
    Reputation,
    TradeConfirmation,
)
from ..outbox.repository import purge_delivered

log = get_logger(__name__)


@dataclass(slots=True)
class ErasureReceipt:
    """What ``/forget-me`` actually removed, so the user can be told plainly."""

    listings: int = 0
    match_events: int = 0
    outbox_messages: int = 0
    trade_confirmations: int = 0
    reputation_rows: int = 0
    reports_filed: int = 0

    @property
    def total(self) -> int:
        return (
            self.listings
            + self.match_events
            + self.outbox_messages
            + self.trade_confirmations
            + self.reputation_rows
            + self.reports_filed
        )


@dataclass(slots=True)
class RetentionSweepResult:
    listings_expired: int = 0
    listings_deleted: int = 0
    outbox_purged: int = 0


class PrivacyService:
    def __init__(self, *, database: Database, settings: Settings) -> None:
        self._db = database
        self._settings = settings

    async def forget_user(self, *, guild_id: int | None, user_id: int) -> ErasureReceipt:
        """Hard-delete a user's data. ``guild_id=None`` erases everywhere.

        Order matters: listings cascade into match events and outbox rows, so
        they are counted before being deleted.
        """
        receipt = ErasureReceipt()

        async with self._db.transaction() as session:
            listing_filter = [Listing.user_id == user_id]
            if guild_id is not None:
                listing_filter.append(Listing.guild_id == guild_id)

            listing_ids = list(
                (await session.execute(select(Listing.id).where(*listing_filter))).scalars().all()
            )

            if listing_ids:
                receipt.match_events = int(
                    (
                        await session.execute(
                            select(func.count())
                            .select_from(MatchEvent)
                            .where(
                                or_(
                                    MatchEvent.have_id.in_(listing_ids),
                                    MatchEvent.want_id.in_(listing_ids),
                                )
                            )
                        )
                    ).scalar()
                    or 0
                )

            outbox_filter = [OutboxMessage.recipient_user_id == user_id]
            if guild_id is not None:
                outbox_filter.append(OutboxMessage.guild_id == guild_id)
            receipt.outbox_messages = int(
                (await session.execute(delete(OutboxMessage).where(*outbox_filter))).rowcount or 0
            )

            confirmation_filter = [
                or_(
                    TradeConfirmation.user_id == user_id,
                    TradeConfirmation.counterparty_user_id == user_id,
                )
            ]
            if guild_id is not None:
                confirmation_filter.append(TradeConfirmation.guild_id == guild_id)
            receipt.trade_confirmations = int(
                (
                    await session.execute(delete(TradeConfirmation).where(*confirmation_filter))
                ).rowcount
                or 0
            )

            report_filter = [
                or_(
                    AbuseReport.reporter_user_id == user_id,
                    AbuseReport.reported_user_id == user_id,
                )
            ]
            if guild_id is not None:
                report_filter.append(AbuseReport.guild_id == guild_id)
            receipt.reports_filed = int(
                (await session.execute(delete(AbuseReport).where(*report_filter))).rowcount or 0
            )

            reputation_filter = [Reputation.user_id == user_id]
            if guild_id is not None:
                reputation_filter.append(Reputation.guild_id == guild_id)
            receipt.reputation_rows = int(
                (await session.execute(delete(Reputation).where(*reputation_filter))).rowcount or 0
            )

            # Last, because the cascades hang off it.
            receipt.listings = int(
                (await session.execute(delete(Listing).where(*listing_filter))).rowcount or 0
            )

        log.info(
            "privacy.user_erased",
            guild_id=guild_id,
            listings=receipt.listings,
            match_events=receipt.match_events,
            outbox=receipt.outbox_messages,
            reputation=receipt.reputation_rows,
        )
        return receipt

    async def sweep(
        self, *, now: dt.datetime | None = None, batch: int = 500
    ) -> RetentionSweepResult:
        """One retention pass: expire what is due, delete what is past the window."""
        now = now or dt.datetime.now(dt.UTC)
        cutoff = now - dt.timedelta(hours=self._settings.hard_delete_after_hours)
        result = RetentionSweepResult()

        async with self._db.transaction() as session:
            due = list(
                (
                    await session.execute(
                        select(Listing.id)
                        .where(
                            Listing.status == ListingStatus.ACTIVE,
                            Listing.expires_at <= now,
                        )
                        .limit(batch)
                    )
                )
                .scalars()
                .all()
            )
            if due:
                from sqlalchemy import update

                await session.execute(
                    update(Listing)
                    .where(Listing.id.in_(due))
                    .values(status=ListingStatus.EXPIRED, updated_at=now)
                )
                result.listings_expired = len(due)

            stale = list(
                (
                    await session.execute(
                        select(Listing.id)
                        .where(
                            Listing.status.in_(
                                [
                                    ListingStatus.EXPIRED,
                                    ListingStatus.CANCELLED,
                                    ListingStatus.MATCHED,
                                ]
                            ),
                            Listing.updated_at <= cutoff,
                        )
                        .limit(batch)
                    )
                )
                .scalars()
                .all()
            )
            if stale:
                result.listings_deleted = int(
                    (await session.execute(delete(Listing).where(Listing.id.in_(stale)))).rowcount
                    or 0
                )

            result.outbox_purged = await purge_delivered(session, older_than=cutoff)

        if result.listings_expired or result.listings_deleted or result.outbox_purged:
            log.info(
                "privacy.sweep",
                expired=result.listings_expired,
                deleted=result.listings_deleted,
                outbox_purged=result.outbox_purged,
            )
        return result

    async def export_user(
        self, session: AsyncSession, *, guild_id: int, user_id: int
    ) -> dict[str, object]:
        """Everything held about a user in this guild, for a data-access request."""
        listings = list(
            (
                await session.execute(
                    select(Listing).where(Listing.guild_id == guild_id, Listing.user_id == user_id)
                )
            )
            .scalars()
            .all()
        )
        reputation = (
            await session.execute(
                select(Reputation).where(
                    Reputation.guild_id == guild_id, Reputation.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        return {
            "user_id": user_id,
            "guild_id": guild_id,
            "listings": [
                {
                    "id": listing.id,
                    "side": listing.side.value,
                    "category": listing.category,
                    "name": listing.name_raw,
                    "price": float(listing.price) if listing.price is not None else None,
                    "quantity": listing.quantity,
                    "notes": listing.notes,
                    "attributes": listing.attributes,
                    "status": listing.status.value,
                    "created_at": listing.created_at.isoformat(),
                    "expires_at": listing.expires_at.isoformat(),
                }
                for listing in listings
            ],
            "reputation": {
                "completed_trades": reputation.completed_trades if reputation else 0,
                "first_seen_at": reputation.first_seen_at.isoformat() if reputation else None,
            },
        }
