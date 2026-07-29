"""Reading and writing outbox rows."""

from __future__ import annotations

import datetime as dt
import enum
import random
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..enums import DeliveryChannel, OutboxStatus
from ..logging_config import get_logger
from ..models import OutboxMessage

log = get_logger(__name__)


class OutboxKind(enum.StrEnum):
    """What a queued notification is for."""

    MATCH_FOUND = "match_found"
    MATCH_CONFIRM = "match_confirm"
    TRADE_CONFIRM_REQUEST = "trade_confirm_request"
    TRADE_CONFIRM_RESULT = "trade_confirm_result"
    LISTING_EXPIRED = "listing_expired"
    MODERATION_NOTICE = "moderation_notice"


def make_idempotency_key(
    kind: OutboxKind | str,
    recipient_user_id: int,
    *,
    match_event_id: int | None = None,
    listing_id: int | None = None,
    discriminator: str = "",
) -> str:
    """Build the dedupe key.

    Confluent's delivery-semantics guidance for at-least-once systems is to
    "assign messages a primary key, so that updates are idempotent... if the
    message is received twice, it just overwrites the existing record". This
    key is that primary key: one logical notification, one row, forever.
    """
    kind_value = kind.value if isinstance(kind, OutboxKind) else str(kind)
    anchor = f"m{match_event_id}" if match_event_id is not None else f"l{listing_id}"
    parts = [kind_value, anchor, str(recipient_user_id)]
    if discriminator:
        parts.append(discriminator)
    return ":".join(parts)


async def enqueue(
    session: AsyncSession,
    *,
    guild_id: int,
    recipient_user_id: int,
    kind: OutboxKind | str,
    payload: dict[str, Any],
    match_event_id: int | None = None,
    listing_id: int | None = None,
    discriminator: str = "",
    available_at: dt.datetime | None = None,
) -> bool:
    """Stage a notification. Returns True if a new row was created.

    Must be called inside the transaction that writes whatever the
    notification is about -- that atomicity is the entire point of the pattern.
    A duplicate key returns False rather than raising, so a re-run of the
    matcher is safely a no-op.
    """
    key = make_idempotency_key(
        kind,
        recipient_user_id,
        match_event_id=match_event_id,
        listing_id=listing_id,
        discriminator=discriminator,
    )
    kind_value = kind.value if isinstance(kind, OutboxKind) else str(kind)
    stmt = (
        pg_insert(OutboxMessage)
        .values(
            idempotency_key=key,
            guild_id=guild_id,
            recipient_user_id=recipient_user_id,
            listing_id=listing_id,
            match_event_id=match_event_id,
            kind=kind_value,
            payload=payload,
            status=OutboxStatus.PENDING,
            attempts=0,
            next_attempt_at=available_at or dt.datetime.now(dt.UTC),
        )
        .on_conflict_do_nothing(index_elements=[OutboxMessage.idempotency_key])
        # RETURNING, not rowcount: an ORM-entity INSERT ... ON CONFLICT DO
        # NOTHING does not report a trustworthy rowcount through SQLAlchemy's
        # bulk-insert path, so it claims success on a suppressed duplicate.
        # With RETURNING, a conflict yields no row at all -- unambiguous.
        .returning(OutboxMessage.id)
    )
    created = (await session.execute(stmt)).scalar_one_or_none() is not None
    if not created:
        log.debug("outbox.duplicate_suppressed", idempotency_key=key)
    return created


async def claim_due(
    session: AsyncSession, *, limit: int, now: dt.datetime | None = None
) -> list[OutboxMessage]:
    """Lock and return up to ``limit`` rows that are due for delivery.

    ``FOR UPDATE SKIP LOCKED`` lets several relay workers (or a rolling deploy
    running two instances briefly) drain the same table without either blocking
    on the other or handing the same row to both.
    """
    now = now or dt.datetime.now(dt.UTC)
    stmt = (
        select(OutboxMessage)
        .where(
            OutboxMessage.status == OutboxStatus.PENDING,
            OutboxMessage.next_attempt_at <= now,
        )
        .order_by(OutboxMessage.next_attempt_at.asc(), OutboxMessage.id.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list((await session.execute(stmt)).scalars().all())


def compute_backoff(
    attempts: int,
    *,
    base_seconds: float,
    max_seconds: float,
    jitter_ratio: float = 0.2,
    rng: random.Random | None = None,
) -> float:
    """Exponential backoff with proportional jitter.

    Jitter matters more than usual here: a Discord outage fails every pending
    row at once, and without it they would all retry in the same instant and
    fail together again.
    """
    exponent = max(attempts - 1, 0)
    # Cap the exponent before the shift so a stuck row cannot overflow.
    delay = min(base_seconds * (2.0 ** min(exponent, 32)), max_seconds)
    if jitter_ratio > 0:
        source = rng or random
        delay *= 1.0 + source.uniform(-jitter_ratio, jitter_ratio)
    return max(delay, 0.1)


async def mark_sent(
    session: AsyncSession,
    message_id: int,
    *,
    channel: DeliveryChannel,
    now: dt.datetime | None = None,
) -> None:
    now = now or dt.datetime.now(dt.UTC)
    await session.execute(
        update(OutboxMessage)
        .where(OutboxMessage.id == message_id)
        .values(
            status=OutboxStatus.SENT,
            delivered_via=channel,
            sent_at=now,
            attempts=OutboxMessage.attempts + 1,
            last_error=None,
        )
    )


async def mark_retry(
    session: AsyncSession,
    message_id: int,
    *,
    delay_seconds: float,
    error: str,
    now: dt.datetime | None = None,
) -> None:
    now = now or dt.datetime.now(dt.UTC)
    await session.execute(
        update(OutboxMessage)
        .where(OutboxMessage.id == message_id)
        .values(
            attempts=OutboxMessage.attempts + 1,
            next_attempt_at=now + dt.timedelta(seconds=delay_seconds),
            last_error=error[:2000],
        )
    )


async def mark_failed(session: AsyncSession, message_id: int, *, error: str) -> None:
    """Give up on a row. It stays in the table as evidence, not as work."""
    await session.execute(
        update(OutboxMessage)
        .where(OutboxMessage.id == message_id)
        .values(
            status=OutboxStatus.FAILED,
            attempts=OutboxMessage.attempts + 1,
            last_error=error[:2000],
        )
    )


async def backlog_size(session: AsyncSession, *, now: dt.datetime | None = None) -> int:
    """Pending rows that are already due -- the saturation signal for the relay."""
    now = now or dt.datetime.now(dt.UTC)
    result = await session.execute(
        select(func.count())
        .select_from(OutboxMessage)
        .where(
            OutboxMessage.status == OutboxStatus.PENDING,
            OutboxMessage.next_attempt_at <= now,
        )
    )
    return int(result.scalar() or 0)


async def purge_delivered(session: AsyncSession, *, older_than: dt.datetime) -> int:
    """Delete settled rows past the retention window.

    A delivered notification's payload duplicates listing content; keeping it
    forever would quietly defeat the retention policy applied to listings
    themselves.
    """
    from sqlalchemy import delete

    result = await session.execute(
        delete(OutboxMessage).where(
            OutboxMessage.status.in_([OutboxStatus.SENT, OutboxStatus.FAILED]),
            OutboxMessage.created_at < older_than,
        )
    )
    return int(result.rowcount or 0)
