"""The relay: drains the outbox and delivers notifications.

Runs as an asyncio task inside the bot process. Its contract with the rest of
the system is narrow -- it reads pending rows, hands each to a
:class:`Deliverer`, and records what happened. It knows nothing about Discord;
:mod:`whmatch.bot.delivery` supplies that.

Claimed rows are locked with ``FOR UPDATE SKIP LOCKED`` for the duration of the
delivery attempt. That holds a row lock across a network call, which is only
acceptable because the batches are small and the calls are short -- but it is
what makes the lock a *lease*: a relay that dies mid-batch releases its rows on
connection teardown and another instance picks them up.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import time
from collections import deque
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import Database
from ..enums import DeliveryChannel
from ..logging_config import correlation_scope, get_logger
from ..metrics import (
    DELIVERY_LATENCY,
    DISCORD_INVALID_RESPONSES,
    ERRORS,
    INVALID_REQUEST_BUDGET_USED,
    NOTIFICATIONS_DELIVERED,
    OUTBOX_BACKLOG,
    OUTBOX_FAILED,
)
from ..models import GuildConfig, OutboxMessage
from .repository import (
    backlog_size,
    claim_due,
    compute_backoff,
    mark_failed,
    mark_retry,
    mark_sent,
)

log = get_logger(__name__)


class DeliveryError(Exception):
    """Base class for delivery failures."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RetryableDeliveryError(DeliveryError):
    """Transient: rate limited, gateway hiccup, transport error."""

    def __init__(
        self, message: str, *, status: int | None = None, retry_after: float | None = None
    ) -> None:
        super().__init__(message, status=status)
        self.retry_after = retry_after


class PermanentDeliveryError(DeliveryError):
    """Nothing will make this succeed: user gone, guild gone, every channel closed."""


class Deliverer(Protocol):
    """Whatever actually puts the notification in front of a human."""

    async def deliver(
        self, message: OutboxMessage, guild_config: GuildConfig | None
    ) -> DeliveryChannel: ...


class InvalidRequestTracker:
    """Rolling count of 401/403/429 responses.

    Cloudflare temporarily bans an application that emits 10,000 invalid
    requests inside 10 minutes. A matcher that DMs strangers earns 403s in bulk
    -- every user with DMs closed is one -- so this keeps a running count and
    lets the relay stand down before the platform makes that decision for it.
    """

    def __init__(self, budget: int, window_seconds: float) -> None:
        self.budget = budget
        self.window_seconds = window_seconds
        self._events: deque[float] = deque()

    def record(self, status: int, *, now: float | None = None) -> None:
        if status not in (401, 403, 429):
            return
        now = now if now is not None else time.monotonic()
        self._events.append(now)
        DISCORD_INVALID_RESPONSES.inc(status=str(status))
        self._prune(now)
        INVALID_REQUEST_BUDGET_USED.set(min(len(self._events) / self.budget, 1.0))

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._events and self._events[0] < cutoff:
            self._events.popleft()

    def count(self, *, now: float | None = None) -> int:
        self._prune(now if now is not None else time.monotonic())
        return len(self._events)

    def exhausted(self, *, now: float | None = None) -> bool:
        return self.count(now=now) >= self.budget


class OutboxRelay:
    """Polls the outbox and delivers due notifications."""

    def __init__(
        self,
        *,
        database: Database,
        settings: Settings,
        deliverer: Deliverer,
        tracker: InvalidRequestTracker | None = None,
    ) -> None:
        self._db = database
        self._settings = settings
        self._deliverer = deliverer
        self.tracker = tracker or InvalidRequestTracker(
            settings.invalid_request_budget, settings.invalid_request_window_seconds
        )
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    # --- lifecycle --------------------------------------------------------
    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="whmatch-outbox-relay")
        return self._task

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(self._task, timeout=15)

    async def run(self) -> None:
        log.info("relay.started", poll_seconds=self._settings.outbox_poll_seconds)
        while not self._stop.is_set():
            try:
                delivered = await self.drain_once()
            except asyncio.CancelledError:  # pragma: no cover - shutdown path
                raise
            except Exception as exc:
                ERRORS.inc(component="relay", type=type(exc).__name__)
                log.exception("relay.iteration_failed", error=str(exc))
                delivered = 0

            # A full batch means there is probably more waiting; loop straight
            # back round rather than sleeping through a backlog.
            if delivered >= self._settings.outbox_batch_size:
                await asyncio.sleep(0)
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self._settings.outbox_poll_seconds
                )
        log.info("relay.stopped")

    # --- one pass ---------------------------------------------------------
    async def drain_once(self, *, now: dt.datetime | None = None) -> int:
        """Claim and attempt one batch. Returns how many rows were attempted."""
        now = now or dt.datetime.now(dt.UTC)

        if self.tracker.exhausted():
            log.error(
                "relay.invalid_request_budget_exhausted",
                count=self.tracker.count(),
                budget=self.tracker.budget,
                hint="pausing delivery to stay under the Cloudflare ban threshold",
            )
            return 0

        async with self._db.transaction() as session:
            messages = await claim_due(session, limit=self._settings.outbox_batch_size, now=now)
            if not messages:
                OUTBOX_BACKLOG.set(0)
                return 0

            guild_configs = await self._load_guild_configs(session, {m.guild_id for m in messages})

            for message in messages:
                with correlation_scope():
                    await self._attempt(session, message, guild_configs.get(message.guild_id), now)

            OUTBOX_BACKLOG.set(await backlog_size(session, now=now))
            return len(messages)

    async def _load_guild_configs(
        self, session: AsyncSession, guild_ids: set[int]
    ) -> dict[int, GuildConfig]:
        if not guild_ids:
            return {}
        rows = (
            (await session.execute(select(GuildConfig).where(GuildConfig.guild_id.in_(guild_ids))))
            .scalars()
            .all()
        )
        return {row.guild_id: row for row in rows}

    async def _attempt(
        self,
        session: AsyncSession,
        message: OutboxMessage,
        guild_config: GuildConfig | None,
        now: dt.datetime,
    ) -> None:
        attempt_number = message.attempts + 1
        try:
            channel = await self._deliverer.deliver(message, guild_config)
        except RetryableDeliveryError as exc:
            self.tracker.record(exc.status or 0)
            await self._schedule_retry(session, message, attempt_number, exc, now)
            return
        except PermanentDeliveryError as exc:
            self.tracker.record(exc.status or 0)
            await mark_failed(session, message.id, error=str(exc))
            OUTBOX_FAILED.inc()
            log.warning(
                "relay.delivery_permanently_failed",
                outbox_id=message.id,
                kind=message.kind,
                recipient=message.recipient_user_id,
                error=str(exc),
            )
            return
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the batch
            ERRORS.inc(component="relay", type=type(exc).__name__)
            await self._schedule_retry(
                session,
                message,
                attempt_number,
                RetryableDeliveryError(f"unexpected: {exc}"),
                now,
            )
            return

        await mark_sent(session, message.id, channel=channel, now=now)
        NOTIFICATIONS_DELIVERED.inc(channel=channel.value)
        if message.created_at is not None:
            DELIVERY_LATENCY.observe(max((now - message.created_at).total_seconds(), 0.0))
        log.info(
            "relay.delivered",
            outbox_id=message.id,
            kind=message.kind,
            channel=channel.value,
            attempts=attempt_number,
        )

    async def _schedule_retry(
        self,
        session: AsyncSession,
        message: OutboxMessage,
        attempt_number: int,
        exc: RetryableDeliveryError,
        now: dt.datetime,
    ) -> None:
        if attempt_number >= self._settings.outbox_max_attempts:
            await mark_failed(  # type: ignore[arg-type]
                session, message.id, error=f"gave up after {attempt_number} attempts: {exc}"
            )
            OUTBOX_FAILED.inc()
            log.warning(
                "relay.retries_exhausted",
                outbox_id=message.id,
                kind=message.kind,
                attempts=attempt_number,
                error=str(exc),
            )
            return

        # Discord tells us exactly how long to wait on a 429; honour it rather
        # than applying our own curve on top.
        delay = exc.retry_after
        if delay is None:
            delay = compute_backoff(
                attempt_number,
                base_seconds=self._settings.outbox_base_backoff_seconds,
                max_seconds=self._settings.outbox_max_backoff_seconds,
                jitter_ratio=self._settings.outbox_jitter_ratio,
            )
        await mark_retry(  # type: ignore[arg-type]
            session, message.id, delay_seconds=delay, error=str(exc), now=now
        )
        log.info(
            "relay.retry_scheduled",
            outbox_id=message.id,
            attempts=attempt_number,
            delay_seconds=round(delay, 2),
            error=str(exc),
        )
