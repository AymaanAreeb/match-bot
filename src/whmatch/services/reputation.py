"""Reputation: mutually confirmed trades, recorded double-blind.

Resnick & Zeckhauser found eBay feedback was left over half the time and was
"almost always positive" -- negatives from roughly 0.5% of sellers and 1.2% of
buyers -- with buyer and seller scores highly correlated, which points at
reciprocation and retaliation rather than independent judgement. Cabral &
Hortacsu then measured what a first negative costs: weekly sales growth swings
from +7% to -7%, and later negatives arrive 25% faster.

So this module deliberately does not implement ratings. It records one bit per
party -- did the trade happen -- and:

* neither side sees the other's answer until both have submitted, so nobody can
  mirror a negative out of spite;
* the counter only moves when both say yes, so a lone disgruntled party cannot
  move someone else's number at all;
* there is no free-text feedback to retaliate through.

What survives is a count of trades two people both agree happened, which is a
weaker signal than eBay's but a much harder one to game.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import Database
from ..enums import ListingStatus
from ..errors import NotPermittedError, ValidationError
from ..logging_config import get_logger
from ..metrics import TRADES_CONFIRMED
from ..models import Listing, MatchEvent, Reputation, TradeConfirmation
from ..outbox.repository import OutboxKind, enqueue
from .analytics import AnalyticsService

log = get_logger(__name__)


@dataclass(slots=True)
class ConfirmationResult:
    """Outcome of one party submitting their verdict."""

    recorded: bool
    both_submitted: bool
    trade_completed: bool
    counterparty_user_id: int
    your_trades: int = 0


class ReputationService:
    def __init__(self, *, database: Database, analytics: AnalyticsService | None = None) -> None:
        self._db = database
        self._analytics = analytics or AnalyticsService()

    async def get(self, session: AsyncSession, *, guild_id: int, user_id: int) -> Reputation | None:
        return (
            await session.execute(
                select(Reputation).where(
                    Reputation.guild_id == guild_id, Reputation.user_id == user_id
                )
            )
        ).scalar_one_or_none()

    async def trade_count(self, *, guild_id: int, user_id: int) -> int:
        async with self._db.session() as session:
            row = await self.get(session, guild_id=guild_id, user_id=user_id)
            return row.completed_trades if row else 0

    async def _increment(
        self, session: AsyncSession, *, guild_id: int, user_id: int, now: dt.datetime
    ) -> int:
        stmt = (
            pg_insert(Reputation)
            .values(
                user_id=user_id,
                guild_id=guild_id,
                completed_trades=1,
                first_seen_at=now,
                last_trade_at=now,
            )
            .on_conflict_do_update(
                index_elements=[Reputation.user_id, Reputation.guild_id],
                set_={
                    "completed_trades": Reputation.completed_trades + 1,
                    "last_trade_at": now,
                },
            )
            .returning(Reputation.completed_trades)
        )
        return int((await session.execute(stmt)).scalar_one())

    async def confirm(
        self,
        *,
        match_event_id: int,
        user_id: int,
        completed: bool,
        now: dt.datetime | None = None,
    ) -> ConfirmationResult:
        """Record one party's verdict on a match.

        Idempotent per (match, user): submitting twice is a no-op rather than a
        second vote.
        """
        now = now or dt.datetime.now(dt.UTC)

        async with self._db.transaction() as session:
            event = await session.get(MatchEvent, match_event_id)
            if event is None:
                raise ValidationError(
                    f"match event {match_event_id} not found",
                    user_message="I couldn't find that match any more.",
                )

            have = await session.get(Listing, event.have_id)
            want = await session.get(Listing, event.want_id)
            if have is None or want is None:
                raise ValidationError(
                    "one side of the match no longer exists",
                    user_message="One of those listings has been removed.",
                )

            participants = {have.user_id, want.user_id}
            if user_id not in participants:
                raise NotPermittedError(
                    f"user {user_id} is not part of match {match_event_id}",
                    user_message="You weren't part of that match.",
                )
            counterparty = (participants - {user_id}).pop()

            inserted = await session.execute(
                pg_insert(TradeConfirmation)
                .values(
                    match_event_id=match_event_id,
                    guild_id=event.guild_id,
                    user_id=user_id,
                    counterparty_user_id=counterparty,
                    completed=completed,
                    created_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=[TradeConfirmation.match_event_id, TradeConfirmation.user_id]
                )
                # RETURNING rather than rowcount -- see the note in
                # whmatch.outbox.repository.enqueue.
                .returning(TradeConfirmation.id)
            )
            recorded = inserted.scalar_one_or_none() is not None

            confirmations = (
                (
                    await session.execute(
                        select(TradeConfirmation).where(
                            TradeConfirmation.match_event_id == match_event_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            submitted = {c.user_id: c for c in confirmations}
            both = participants <= set(submitted)

            if not both:
                # Nothing is revealed and no counter moves until the other side
                # answers. This is the double-blind property.
                log.info(
                    "reputation.awaiting_counterparty",
                    match_event_id=match_event_id,
                    user_id=user_id,
                )
                return ConfirmationResult(
                    recorded=recorded,
                    both_submitted=False,
                    trade_completed=False,
                    counterparty_user_id=counterparty,
                )

            trade_completed = all(c.completed for c in confirmations)
            for confirmation in confirmations:
                confirmation.revealed_at = confirmation.revealed_at or now
            event.confirmed_at = event.confirmed_at or now

            your_total = 0
            if trade_completed:
                for participant in sorted(participants):
                    total = await self._increment(
                        session, guild_id=event.guild_id, user_id=participant, now=now
                    )
                    if participant == user_id:
                        your_total = total
                for listing in (have, want):
                    if listing.status is ListingStatus.ACTIVE:
                        listing.status = ListingStatus.MATCHED
                await self._analytics.record_trade(
                    session,
                    guild_id=event.guild_id,
                    category=event.category,
                    day=now.date(),
                )
                TRADES_CONFIRMED.inc()

            # Both sides learn the outcome at the same moment, via the outbox.
            for recipient in sorted(participants):
                await enqueue(
                    session,
                    guild_id=event.guild_id,
                    recipient_user_id=recipient,
                    kind=OutboxKind.TRADE_CONFIRM_RESULT,
                    payload={
                        "match_event_id": match_event_id,
                        "completed": trade_completed,
                        "category": event.category,
                        "counterparty_user_id": (participants - {recipient}).pop(),
                    },
                    match_event_id=match_event_id,
                    discriminator="result",
                )

        log.info(
            "reputation.trade_resolved",
            match_event_id=match_event_id,
            completed=trade_completed,
        )
        return ConfirmationResult(
            recorded=recorded,
            both_submitted=True,
            trade_completed=trade_completed,
            counterparty_user_id=counterparty,
            your_trades=your_total,
        )

    async def request_confirmations(
        self, session: AsyncSession, *, match_event_id: int, now: dt.datetime | None = None
    ) -> int:
        """Ask both parties whether the trade happened."""
        now = now or dt.datetime.now(dt.UTC)
        event = await session.get(MatchEvent, match_event_id)
        if event is None:
            return 0
        have = await session.get(Listing, event.have_id)
        want = await session.get(Listing, event.want_id)
        if have is None or want is None:
            return 0

        staged = 0
        for recipient in sorted({have.user_id, want.user_id}):
            if await enqueue(
                session,
                guild_id=event.guild_id,
                recipient_user_id=recipient,
                kind=OutboxKind.TRADE_CONFIRM_REQUEST,
                payload={"match_event_id": match_event_id, "category": event.category},
                match_event_id=match_event_id,
                discriminator="request",
            ):
                staged += 1
        return staged
