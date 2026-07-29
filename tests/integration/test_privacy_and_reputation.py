"""Erasure, retention, and the double-blind trade confirmation."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import func, select

from whmatch.config import Settings
from whmatch.db import Database
from whmatch.enums import ListingStatus, ReportReason, Side
from whmatch.errors import NotPermittedError
from whmatch.models import (
    DailyStat,
    Listing,
    MatchEvent,
    OutboxMessage,
    Reputation,
    TradeConfirmation,
)
from whmatch.services.analytics import AnalyticsService
from whmatch.services.moderation import ModerationService
from whmatch.services.privacy import PrivacyService
from whmatch.services.reputation import ReputationService

from .conftest import GUILD

CARD = {"condition": "Near mint", "grader": "PSA", "grade": 9}


@pytest.fixture
def reputation(database: Database) -> ReputationService:
    return ReputationService(database=database, analytics=AnalyticsService())


@pytest.fixture
def privacy(database: Database, integration_settings: Settings) -> PrivacyService:
    return PrivacyService(database=database, settings=integration_settings)


@pytest.fixture
def moderation(database: Database) -> ModerationService:
    return ModerationService(database=database)


async def matched_pair(make_listing) -> int:
    await make_listing(Side.HAVE, "Charizard VMAX Alt Art", user_id=1, price=240.0, attributes=CARD)
    await make_listing(Side.WANT, "Charizard VMAX Alt Art", user_id=2, price=250.0, attributes=CARD)
    return 0


class TestDoubleBlindConfirmation:
    async def test_one_answer_reveals_nothing_and_moves_no_counter(
        self, database: Database, make_listing, reputation: ReputationService
    ) -> None:
        await matched_pair(make_listing)
        async with database.session() as session:
            event = (await session.execute(select(MatchEvent))).scalar_one()

        result = await reputation.confirm(match_event_id=event.id, user_id=1, completed=True)
        assert result.both_submitted is False
        assert result.trade_completed is False

        async with database.session() as session:
            confirmations = (await session.execute(select(TradeConfirmation))).scalars().all()
            reputations = (await session.execute(select(Reputation))).scalars().all()
        # Recorded, but not revealed and not counted.
        assert len(confirmations) == 1
        assert confirmations[0].revealed_at is None
        assert reputations == []

    async def test_both_answers_yes_increments_both_counters(
        self, database: Database, make_listing, reputation: ReputationService
    ) -> None:
        await matched_pair(make_listing)
        async with database.session() as session:
            event = (await session.execute(select(MatchEvent))).scalar_one()

        await reputation.confirm(match_event_id=event.id, user_id=1, completed=True)
        result = await reputation.confirm(match_event_id=event.id, user_id=2, completed=True)
        assert result.both_submitted
        assert result.trade_completed
        assert result.your_trades == 1

        async with database.session() as session:
            rows = (await session.execute(select(Reputation))).scalars().all()
        assert {r.user_id: r.completed_trades for r in rows} == {1: 1, 2: 1}

    async def test_a_single_no_blocks_the_increment(
        self, database: Database, make_listing, reputation: ReputationService
    ) -> None:
        # One party cannot move the other's number on their own, in either
        # direction. That is the anti-retaliation property.
        await matched_pair(make_listing)
        async with database.session() as session:
            event = (await session.execute(select(MatchEvent))).scalar_one()

        await reputation.confirm(match_event_id=event.id, user_id=1, completed=True)
        result = await reputation.confirm(match_event_id=event.id, user_id=2, completed=False)
        assert result.both_submitted
        assert result.trade_completed is False

        async with database.session() as session:
            rows = (await session.execute(select(Reputation))).scalars().all()
        assert rows == []

    async def test_both_learn_the_outcome_at_the_same_moment(
        self, database: Database, make_listing, reputation: ReputationService
    ) -> None:
        await matched_pair(make_listing)
        async with database.session() as session:
            event = (await session.execute(select(MatchEvent))).scalar_one()

        await reputation.confirm(match_event_id=event.id, user_id=1, completed=True)
        await reputation.confirm(match_event_id=event.id, user_id=2, completed=True)

        async with database.session() as session:
            results = (
                (
                    await session.execute(
                        select(OutboxMessage).where(OutboxMessage.kind == "trade_confirm_result")
                    )
                )
                .scalars()
                .all()
            )
        assert {r.recipient_user_id for r in results} == {1, 2}

    async def test_confirming_twice_is_idempotent(
        self, database: Database, make_listing, reputation: ReputationService
    ) -> None:
        await matched_pair(make_listing)
        async with database.session() as session:
            event = (await session.execute(select(MatchEvent))).scalar_one()

        first = await reputation.confirm(match_event_id=event.id, user_id=1, completed=True)
        second = await reputation.confirm(match_event_id=event.id, user_id=1, completed=False)
        assert first.recorded is True
        assert second.recorded is False

        async with database.session() as session:
            confirmations = (await session.execute(select(TradeConfirmation))).scalars().all()
        assert len(confirmations) == 1
        assert confirmations[0].completed is True

    async def test_a_stranger_cannot_confirm(
        self, database: Database, make_listing, reputation: ReputationService
    ) -> None:
        await matched_pair(make_listing)
        async with database.session() as session:
            event = (await session.execute(select(MatchEvent))).scalar_one()
        with pytest.raises(NotPermittedError):
            await reputation.confirm(match_event_id=event.id, user_id=999, completed=True)

    async def test_a_confirmed_trade_retires_both_listings(
        self, database: Database, make_listing, reputation: ReputationService
    ) -> None:
        await matched_pair(make_listing)
        async with database.session() as session:
            event = (await session.execute(select(MatchEvent))).scalar_one()
        await reputation.confirm(match_event_id=event.id, user_id=1, completed=True)
        await reputation.confirm(match_event_id=event.id, user_id=2, completed=True)

        async with database.session() as session:
            listings = (await session.execute(select(Listing))).scalars().all()
        assert all(listing.status is ListingStatus.MATCHED for listing in listings)


class TestErasure:
    async def test_forget_me_hard_deletes_and_cascades(
        self, database: Database, make_listing, privacy: PrivacyService
    ) -> None:
        await matched_pair(make_listing)
        receipt = await privacy.forget_user(guild_id=GUILD, user_id=1)

        assert receipt.listings == 1
        assert receipt.match_events == 1
        assert receipt.total > 0

        async with database.session() as session:
            listings = (await session.execute(select(Listing))).scalars().all()
            events = (await session.execute(select(MatchEvent))).scalars().all()
            outbox = (await session.execute(select(OutboxMessage))).scalars().all()
        # The erased user's listing is gone, and the match rows that referenced
        # it went with it. The counterparty's own listing survives.
        assert [listing.user_id for listing in listings] == [2]
        assert events == []
        assert all(row.recipient_user_id != 1 for row in outbox)

    async def test_anonymous_rollups_survive_erasure(
        self, database: Database, make_listing, privacy: PrivacyService
    ) -> None:
        """`/report` has to keep working after someone erases themselves.

        It only can because `daily_stats` never held a user identifier.
        """
        await matched_pair(make_listing)
        async with database.session() as session:
            before = (await session.execute(select(func.count()).select_from(DailyStat))).scalar()

        await privacy.forget_user(guild_id=GUILD, user_id=1)

        async with database.session() as session:
            after = (await session.execute(select(func.count()).select_from(DailyStat))).scalar()
        assert before == after
        assert after and after > 0

    async def test_erasure_is_scoped_to_the_guild_by_default(
        self, database: Database, make_listing, privacy: PrivacyService
    ) -> None:
        await make_listing(Side.HAVE, "Card A", user_id=1, attributes=CARD)
        await make_listing(Side.HAVE, "Card B", user_id=1, attributes=CARD, guild_id=GUILD + 1)
        await privacy.forget_user(guild_id=GUILD, user_id=1)

        async with database.session() as session:
            remaining = (await session.execute(select(Listing))).scalars().all()
        assert [listing.guild_id for listing in remaining] == [GUILD + 1]

    async def test_erasure_everywhere(
        self, database: Database, make_listing, privacy: PrivacyService
    ) -> None:
        await make_listing(Side.HAVE, "Card A", user_id=1, attributes=CARD)
        await make_listing(Side.HAVE, "Card B", user_id=1, attributes=CARD, guild_id=GUILD + 1)
        await privacy.forget_user(guild_id=None, user_id=1)

        async with database.session() as session:
            remaining = (await session.execute(select(Listing))).scalars().all()
        assert remaining == []

    async def test_erasing_an_unknown_user_is_harmless(self, privacy: PrivacyService) -> None:
        receipt = await privacy.forget_user(guild_id=GUILD, user_id=424242)
        assert receipt.total == 0

    async def test_export_returns_what_is_held(
        self, database: Database, make_listing, privacy: PrivacyService
    ) -> None:
        await make_listing(Side.HAVE, "Charizard VMAX", user_id=1, attributes=CARD)
        async with database.session() as session:
            export = await privacy.export_user(session, guild_id=GUILD, user_id=1)
        assert export["user_id"] == 1
        assert len(export["listings"]) == 1  # type: ignore[arg-type]
        assert export["listings"][0]["name"] == "Charizard VMAX"  # type: ignore[index]


class TestRetentionSweep:
    async def test_due_listings_are_expired(
        self, database: Database, stale_listing, privacy: PrivacyService
    ) -> None:
        await stale_listing(expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1))
        result = await privacy.sweep()
        assert result.listings_expired == 1

        async with database.session() as session:
            listing = (await session.execute(select(Listing))).scalar_one()
        assert listing.status is ListingStatus.EXPIRED

    async def test_stale_listings_are_hard_deleted(
        self, database: Database, stale_listing, privacy: PrivacyService
    ) -> None:
        # GDPR 5(1)(e): kept no longer than necessary. Deleted, not tombstoned.
        long_ago = dt.datetime.now(dt.UTC) - dt.timedelta(days=400)
        await stale_listing(status=ListingStatus.EXPIRED, updated_at=long_ago, expires_at=long_ago)
        result = await privacy.sweep()
        assert result.listings_deleted == 1

        async with database.session() as session:
            assert (await session.execute(select(Listing))).scalars().all() == []

    async def test_active_listings_are_untouched(
        self, database: Database, stale_listing, privacy: PrivacyService
    ) -> None:
        await stale_listing(expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(days=5))
        result = await privacy.sweep()
        assert result.listings_expired == 0
        assert result.listings_deleted == 0


class TestModeration:
    async def test_a_ban_blocks_posting_and_removes_listings(
        self,
        database: Database,
        make_listing,
        moderation: ModerationService,
        listing_service,
        registry,
    ) -> None:
        from whmatch.errors import UserBannedError

        await make_listing(Side.HAVE, "Charizard VMAX", user_id=5, attributes=CARD)
        removed = await moderation.ban(guild_id=GUILD, user_id=5, banned_by=1, reason="scamming")
        assert removed == 1

        with pytest.raises(UserBannedError):
            await listing_service.create(
                guild_id=GUILD,
                channel_id=None,
                user_id=5,
                side=Side.HAVE,
                pack=registry.get("collectibles-graded"),
                item="Another Card",
                attributes=CARD,
                account_created_at=dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
            )

    async def test_a_ban_tells_the_user(
        self, database: Database, moderation: ModerationService
    ) -> None:
        await moderation.ban(guild_id=GUILD, user_id=5, banned_by=1, reason="scamming")
        async with database.session() as session:
            rows = (
                (
                    await session.execute(
                        select(OutboxMessage).where(OutboxMessage.kind == "moderation_notice")
                    )
                )
                .scalars()
                .all()
            )
        assert [row.recipient_user_id for row in rows] == [5]

    async def test_unban_restores_access(
        self, database: Database, moderation: ModerationService
    ) -> None:
        await moderation.ban(guild_id=GUILD, user_id=5, banned_by=1)
        assert await moderation.unban(guild_id=GUILD, user_id=5)
        async with database.session() as session:
            assert not await moderation.is_banned(session, guild_id=GUILD, user_id=5)

    async def test_report_flooding_is_refused(self, moderation: ModerationService) -> None:
        from whmatch.errors import ValidationError

        for _ in range(3):
            await moderation.report(
                guild_id=GUILD,
                reporter_user_id=1,
                reported_user_id=2,
                reason=ReportReason.SCAM,
            )
        with pytest.raises(ValidationError, match="flood"):
            await moderation.report(
                guild_id=GUILD,
                reporter_user_id=1,
                reported_user_id=2,
                reason=ReportReason.SCAM,
            )

    async def test_self_reporting_is_refused(self, moderation: ModerationService) -> None:
        from whmatch.errors import ValidationError

        with pytest.raises(ValidationError, match="self-report"):
            await moderation.report(
                guild_id=GUILD,
                reporter_user_id=1,
                reported_user_id=1,
                reason=ReportReason.SCAM,
            )
