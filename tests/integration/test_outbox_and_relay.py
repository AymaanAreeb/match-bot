"""The outbox contract: at-least-once, idempotent, with a fallback chain.

At-least-once delivery is only safe because duplicates are. These tests are the
proof of that claim, so they exercise the real unique constraint and the real
``FOR UPDATE SKIP LOCKED`` claim rather than a stand-in.
"""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import func, select

from whmatch.config import Settings
from whmatch.db import Database
from whmatch.enums import DeliveryChannel, OutboxStatus, Side
from whmatch.models import GuildConfig, OutboxMessage
from whmatch.outbox.relay import (
    InvalidRequestTracker,
    OutboxRelay,
    PermanentDeliveryError,
    RetryableDeliveryError,
)
from whmatch.outbox.repository import (
    OutboxKind,
    backlog_size,
    claim_due,
    enqueue,
    purge_delivered,
)

from .conftest import GUILD

CARD = {"condition": "Near mint", "grader": "PSA", "grade": 9}


class RecordingDeliverer:
    """A deliverer that does exactly what the test tells it to."""

    def __init__(self, *, behaviour: object = DeliveryChannel.DM) -> None:
        self.behaviour = behaviour
        self.delivered: list[int] = []
        self.calls = 0

    async def deliver(
        self, message: OutboxMessage, guild_config: GuildConfig | None
    ) -> DeliveryChannel:
        self.calls += 1
        if isinstance(self.behaviour, Exception):
            raise self.behaviour
        if callable(self.behaviour):
            return self.behaviour(message, guild_config)
        self.delivered.append(message.id)
        return self.behaviour  # type: ignore[return-value]


def make_relay(
    database: Database, settings: Settings, deliverer: object, **kwargs: object
) -> OutboxRelay:
    return OutboxRelay(
        database=database,
        settings=settings,
        deliverer=deliverer,  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )


class TestIdempotency:
    async def test_the_same_notification_enqueues_once(self, database: Database) -> None:
        async with database.transaction() as session:
            first = await enqueue(
                session,
                guild_id=GUILD,
                recipient_user_id=1,
                kind=OutboxKind.MATCH_FOUND,
                payload={"n": 1},
                listing_id=None,
                match_event_id=None,
            )
            second = await enqueue(
                session,
                guild_id=GUILD,
                recipient_user_id=1,
                kind=OutboxKind.MATCH_FOUND,
                payload={"n": 2},
                listing_id=None,
                match_event_id=None,
            )
        assert first is True
        assert second is False

        async with database.session() as session:
            rows = (await session.execute(select(OutboxMessage))).scalars().all()
        assert len(rows) == 1
        # The first payload wins; a duplicate must not overwrite a queued row.
        assert rows[0].payload == {"n": 1}

    async def test_different_recipients_get_separate_rows(self, database: Database) -> None:
        async with database.transaction() as session:
            for recipient in (1, 2):
                await enqueue(
                    session,
                    guild_id=GUILD,
                    recipient_user_id=recipient,
                    kind=OutboxKind.MATCH_FOUND,
                    payload={},
                )
        async with database.session() as session:
            count = (
                await session.execute(select(func.count()).select_from(OutboxMessage))
            ).scalar()
        assert count == 2

    async def test_a_duplicate_across_transactions_is_still_suppressed(
        self, database: Database
    ) -> None:
        for _ in range(3):
            async with database.transaction() as session:
                await enqueue(
                    session,
                    guild_id=GUILD,
                    recipient_user_id=1,
                    kind=OutboxKind.TRADE_CONFIRM_REQUEST,
                    payload={},
                    discriminator="request",
                )
        async with database.session() as session:
            count = (
                await session.execute(select(func.count()).select_from(OutboxMessage))
            ).scalar()
        assert count == 1

    async def test_delivering_twice_is_a_no_op(
        self, database: Database, integration_settings: Settings
    ) -> None:
        """The core at-least-once safety property.

        A relay that crashes after sending but before committing will re-claim
        the row; the second pass must not produce a second message.
        """
        async with database.transaction() as session:
            await enqueue(
                session,
                guild_id=GUILD,
                recipient_user_id=1,
                kind=OutboxKind.MATCH_FOUND,
                payload={},
            )
        deliverer = RecordingDeliverer()
        relay = make_relay(database, integration_settings, deliverer)

        assert await relay.drain_once() == 1
        assert await relay.drain_once() == 0
        assert deliverer.calls == 1


class TestClaiming:
    async def test_only_due_rows_are_claimed(self, database: Database) -> None:
        now = dt.datetime.now(dt.UTC)
        async with database.transaction() as session:
            await enqueue(
                session,
                guild_id=GUILD,
                recipient_user_id=1,
                kind=OutboxKind.MATCH_FOUND,
                payload={},
                available_at=now + dt.timedelta(hours=1),
            )
            await enqueue(
                session,
                guild_id=GUILD,
                recipient_user_id=2,
                kind=OutboxKind.MATCH_FOUND,
                payload={},
                available_at=now - dt.timedelta(minutes=1),
            )
        async with database.transaction() as session:
            claimed = await claim_due(session, limit=10, now=now)
        assert [m.recipient_user_id for m in claimed] == [2]

    async def test_backlog_counts_only_due_rows(self, database: Database) -> None:
        now = dt.datetime.now(dt.UTC)
        async with database.transaction() as session:
            await enqueue(
                session,
                guild_id=GUILD,
                recipient_user_id=1,
                kind=OutboxKind.MATCH_FOUND,
                payload={},
                available_at=now + dt.timedelta(hours=1),
            )
        async with database.session() as session:
            assert await backlog_size(session, now=now) == 0


class TestRelayOutcomes:
    async def _seed(self, database: Database, count: int = 1) -> None:
        async with database.transaction() as session:
            for i in range(count):
                await enqueue(
                    session,
                    guild_id=GUILD,
                    recipient_user_id=i + 1,
                    kind=OutboxKind.MATCH_FOUND,
                    payload={},
                )

    async def test_success_marks_sent_and_records_the_channel(
        self, database: Database, integration_settings: Settings
    ) -> None:
        await self._seed(database)
        relay = make_relay(
            database, integration_settings, RecordingDeliverer(behaviour=DeliveryChannel.THREAD)
        )
        await relay.drain_once()

        async with database.session() as session:
            row = (await session.execute(select(OutboxMessage))).scalar_one()
        assert row.status is OutboxStatus.SENT
        assert row.delivered_via is DeliveryChannel.THREAD
        assert row.sent_at is not None
        assert row.attempts == 1

    async def test_a_retryable_failure_is_rescheduled(
        self, database: Database, integration_settings: Settings
    ) -> None:
        await self._seed(database)
        relay = make_relay(
            database,
            integration_settings,
            RecordingDeliverer(behaviour=RetryableDeliveryError("gateway hiccup")),
        )
        await relay.drain_once()

        async with database.session() as session:
            row = (await session.execute(select(OutboxMessage))).scalar_one()
        assert row.status is OutboxStatus.PENDING
        assert row.attempts == 1
        assert row.next_attempt_at > dt.datetime.now(dt.UTC)
        assert "hiccup" in (row.last_error or "")

    async def test_a_429_uses_discords_own_retry_after(
        self, database: Database, integration_settings: Settings
    ) -> None:
        await self._seed(database)
        relay = make_relay(
            database,
            integration_settings,
            RecordingDeliverer(
                behaviour=RetryableDeliveryError("rate limited", status=429, retry_after=1800.0)
            ),
        )
        before = dt.datetime.now(dt.UTC)
        await relay.drain_once()

        async with database.session() as session:
            row = (await session.execute(select(OutboxMessage))).scalar_one()
        # Discord's own figure, not our backoff curve.
        assert (row.next_attempt_at - before).total_seconds() > 1500
        assert relay.tracker.count() == 1

    async def test_a_permanent_failure_is_not_retried(
        self, database: Database, integration_settings: Settings
    ) -> None:
        await self._seed(database)
        relay = make_relay(
            database,
            integration_settings,
            RecordingDeliverer(behaviour=PermanentDeliveryError("user is gone", status=404)),
        )
        await relay.drain_once()

        async with database.session() as session:
            row = (await session.execute(select(OutboxMessage))).scalar_one()
        assert row.status is OutboxStatus.FAILED

    async def test_retries_are_eventually_exhausted(
        self, database: Database, integration_settings: Settings
    ) -> None:
        await self._seed(database)
        settings = integration_settings.model_copy(
            update={"outbox_max_attempts": 2, "outbox_base_backoff_seconds": 0.1}
        )
        relay = make_relay(
            database, settings, RecordingDeliverer(behaviour=RetryableDeliveryError("nope"))
        )
        for _ in range(5):
            async with database.transaction() as session:
                from sqlalchemy import update

                await session.execute(
                    update(OutboxMessage).values(next_attempt_at=dt.datetime.now(dt.UTC))
                )
            await relay.drain_once()

        async with database.session() as session:
            row = (await session.execute(select(OutboxMessage))).scalar_one()
        assert row.status is OutboxStatus.FAILED
        assert row.attempts == 2

    async def test_one_bad_row_does_not_stop_the_batch(
        self, database: Database, integration_settings: Settings
    ) -> None:
        await self._seed(database, count=3)

        def behaviour(message: OutboxMessage, _config: GuildConfig | None) -> DeliveryChannel:
            if message.recipient_user_id == 2:
                raise RuntimeError("something unexpected")
            return DeliveryChannel.DM

        relay = make_relay(database, integration_settings, RecordingDeliverer(behaviour=behaviour))
        assert await relay.drain_once() == 3

        async with database.session() as session:
            rows = (await session.execute(select(OutboxMessage))).scalars().all()
        by_user = {r.recipient_user_id: r for r in rows}
        assert by_user[1].status is OutboxStatus.SENT
        assert by_user[3].status is OutboxStatus.SENT
        assert by_user[2].status is OutboxStatus.PENDING

    async def test_the_relay_stands_down_at_the_invalid_request_budget(
        self, database: Database, integration_settings: Settings
    ) -> None:
        """Cloudflare bans an app at 10k invalid responses per 10 minutes."""
        await self._seed(database)
        tracker = InvalidRequestTracker(budget=1, window_seconds=600)
        tracker.record(403)
        deliverer = RecordingDeliverer()
        relay = make_relay(database, integration_settings, deliverer, tracker=tracker)

        assert await relay.drain_once() == 0
        assert deliverer.calls == 0

        async with database.session() as session:
            row = (await session.execute(select(OutboxMessage))).scalar_one()
        assert row.status is OutboxStatus.PENDING


class TestRetention:
    async def test_settled_rows_are_purged_after_the_window(self, database: Database) -> None:
        old = dt.datetime.now(dt.UTC) - dt.timedelta(days=60)
        async with database.transaction() as session:
            await enqueue(
                session,
                guild_id=GUILD,
                recipient_user_id=1,
                kind=OutboxKind.MATCH_FOUND,
                payload={"copy": "of listing content"},
            )
            from sqlalchemy import update

            await session.execute(
                update(OutboxMessage).values(status=OutboxStatus.SENT, created_at=old)
            )

        async with database.transaction() as session:
            purged = await purge_delivered(
                session, older_than=dt.datetime.now(dt.UTC) - dt.timedelta(days=30)
            )
        assert purged == 1

    async def test_pending_rows_are_never_purged(self, database: Database) -> None:
        async with database.transaction() as session:
            await enqueue(
                session,
                guild_id=GUILD,
                recipient_user_id=1,
                kind=OutboxKind.MATCH_FOUND,
                payload={},
            )
        async with database.transaction() as session:
            purged = await purge_delivered(
                session, older_than=dt.datetime.now(dt.UTC) + dt.timedelta(days=1)
            )
        assert purged == 0


class TestMatchNotificationsAreStagedTransactionally:
    async def test_a_rolled_back_match_stages_nothing(
        self, database: Database, make_listing
    ) -> None:
        """The dual-write problem, tested directly.

        If the transaction that writes the match rolls back, no notification
        may survive it -- otherwise a DM goes out for a listing that does not
        exist.
        """
        await make_listing(
            Side.HAVE, "Charizard VMAX Alt Art", user_id=1, price=240.0, attributes=CARD
        )

        with pytest.raises(RuntimeError, match="simulated"):
            async with database.transaction() as session:
                await enqueue(
                    session,
                    guild_id=GUILD,
                    recipient_user_id=99,
                    kind=OutboxKind.MATCH_FOUND,
                    payload={},
                    match_event_id=None,
                    listing_id=None,
                )
                raise RuntimeError("simulated failure after staging")

        async with database.session() as session:
            count = (
                await session.execute(select(func.count()).select_from(OutboxMessage))
            ).scalar()
        assert count == 0
