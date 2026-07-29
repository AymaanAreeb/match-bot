"""End-to-end matching against a real Postgres: blocking, scoring, staging."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import func, select, text

from whmatch.db import Database
from whmatch.enums import ListingStatus, MatchDecision, Side
from whmatch.matching.blocking import find_candidates
from whmatch.models import Listing, MatchEvent, OutboxMessage

from .conftest import GUILD

# Matches the attribute set used by the calibrated scenario table in
# tests/unit/test_scoring.py, so decisions here agree with the unit tier.
CARD = {
    "condition": "Near mint",
    "grader": "PSA",
    "grade": 9,
    "language": "English",
    "first_edition": False,
    "set_name": "Champion's Path",
    "ships_from": "USA",
}


class TestPgTrgmParity:
    async def test_python_and_postgres_agree_on_similarity(self, database: Database) -> None:
        """The blocking key is computed in SQL and re-scored in Python.

        If these two ever disagree, candidates are dropped silently rather than
        loudly, so this is the single most important integration assertion in
        the suite.
        """
        from whmatch.matching.similarity import trigram_similarity

        pairs = [
            ("charizard vmax", "charizard vmax alt art"),
            ("dragon scimitar", "dragon scim"),
            ("black lotus", "lotus petal"),
            ("logo design", "logo designer"),
            ("blue eyes white dragon", "red eyes black dragon"),
            ("", "charizard"),
        ]
        async with database.session() as session:
            for a, b in pairs:
                result = await session.execute(text("SELECT similarity(:a, :b)"), {"a": a, "b": b})
                # similarity() returns real (float4), so compare with tolerance.
                postgres = float(result.scalar() or 0.0)
                python = trigram_similarity(a, b)
                assert python == pytest.approx(postgres, abs=1e-5), (
                    f"{a!r} vs {b!r}: python={python!r} postgres={postgres!r}"
                )

    async def test_show_trgm_matches_our_tokenisation(self, database: Database) -> None:
        from whmatch.matching.similarity import trigrams

        async with database.session() as session:
            result = await session.execute(
                text("SELECT show_trgm(:value)"), {"value": "charizard vmax"}
            )
            postgres = set(result.scalar() or [])
        assert trigrams("charizard vmax") == postgres


class TestBlocking:
    async def test_finds_the_opposite_side_only(
        self, database: Database, make_listing, collectibles_pack
    ) -> None:
        await make_listing(Side.HAVE, "Charizard VMAX", user_id=1, attributes=CARD)
        await make_listing(Side.HAVE, "Charizard VMAX", user_id=2, attributes=CARD)
        want = await make_listing(Side.WANT, "Charizard VMAX", user_id=3, attributes=CARD)

        async with database.session() as session:
            listing = await session.get(Listing, want.listing.id)
            assert listing is not None
            candidates = await find_candidates(session, listing=listing, threshold=0.3, limit=50)
        assert {c.side for c, _ in candidates} == {Side.HAVE}
        assert len(candidates) == 2

    async def test_excludes_the_poster_themselves(self, database: Database, make_listing) -> None:
        await make_listing(Side.HAVE, "Charizard VMAX", user_id=7, attributes=CARD)
        want = await make_listing(Side.WANT, "Charizard VMAX", user_id=7, attributes=CARD)
        async with database.session() as session:
            listing = await session.get(Listing, want.listing.id)
            candidates = await find_candidates(session, listing=listing, threshold=0.3, limit=50)
        assert candidates == []

    async def test_excludes_expired_listings(
        self, database: Database, make_listing, stale_listing
    ) -> None:
        await stale_listing(
            name_raw="Charizard VMAX",
            name_norm="charizard vmax",
            side=Side.HAVE,
            user_id=1,
            expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1),
        )
        want = await make_listing(Side.WANT, "Charizard VMAX", user_id=2, attributes=CARD)
        async with database.session() as session:
            listing = await session.get(Listing, want.listing.id)
            candidates = await find_candidates(session, listing=listing, threshold=0.3, limit=50)
        assert candidates == []

    async def test_excludes_cancelled_listings(
        self, database: Database, make_listing, stale_listing
    ) -> None:
        await stale_listing(
            name_raw="Charizard VMAX",
            name_norm="charizard vmax",
            side=Side.HAVE,
            user_id=1,
            status=ListingStatus.CANCELLED,
        )
        want = await make_listing(Side.WANT, "Charizard VMAX", user_id=2, attributes=CARD)
        async with database.session() as session:
            listing = await session.get(Listing, want.listing.id)
            candidates = await find_candidates(session, listing=listing, threshold=0.3, limit=50)
        assert candidates == []

    async def test_excludes_other_guilds(self, database: Database, make_listing) -> None:
        await make_listing(
            Side.HAVE, "Charizard VMAX", user_id=1, attributes=CARD, guild_id=GUILD + 1
        )
        want = await make_listing(Side.WANT, "Charizard VMAX", user_id=2, attributes=CARD)
        async with database.session() as session:
            listing = await session.get(Listing, want.listing.id)
            candidates = await find_candidates(session, listing=listing, threshold=0.3, limit=50)
        assert candidates == []

    async def test_the_threshold_filters(self, database: Database, make_listing) -> None:
        await make_listing(Side.HAVE, "Completely Different", user_id=1, attributes=CARD)
        want = await make_listing(Side.WANT, "Charizard VMAX", user_id=2, attributes=CARD)
        async with database.session() as session:
            listing = await session.get(Listing, want.listing.id)
            strict = await find_candidates(session, listing=listing, threshold=0.9, limit=50)
            loose = await find_candidates(session, listing=listing, threshold=0.01, limit=50)
        assert strict == []
        assert len(loose) >= 1

    async def test_the_threshold_does_not_leak_between_transactions(
        self, database: Database, make_listing
    ) -> None:
        """`set_config(..., is_local => true)` scopes the setting to the transaction.

        Without that, a pack with an unusual threshold would poison the next
        query to borrow the same pooled connection.
        """
        want = await make_listing(Side.WANT, "Charizard VMAX", user_id=2, attributes=CARD)
        async with database.session() as session:
            listing = await session.get(Listing, want.listing.id)
            await find_candidates(session, listing=listing, threshold=0.99, limit=50)
        async with database.session() as session:
            result = await session.execute(
                text("SELECT current_setting('pg_trgm.similarity_threshold', true)")
            )
            value = result.scalar()
        assert value in (None, "", "0.3")

    async def test_the_trigram_index_exists_and_is_usable(
        self, database: Database, make_listing
    ) -> None:
        """Without the GIN index, blocking degrades to a sequential scan.

        That failure is silent -- matching still works, it just gets slower
        with every listing ever posted -- so it is worth asserting rather than
        assuming.
        """
        async with database.session() as session:
            definition = (
                await session.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE tablename = 'listings' AND indexname = :name"
                    ),
                    {"name": "ix_gin_listings_name_norm_trgm"},
                )
            ).scalar()
        assert definition, "the pg_trgm GIN index is missing"
        assert "gin_trgm_ops" in definition

        # Enough rows, and fresh statistics, that the planner has a reason to
        # prefer the index over a scan of a nearly-empty table.
        for i in range(60):
            await make_listing(
                Side.HAVE, f"Charizard VMAX variant {i}", user_id=1000 + i, attributes=CARD
            )
        async with database.session() as session:
            await session.execute(text("ANALYZE listings"))
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join(
                (
                    await session.execute(
                        # Single `%`: SQLAlchemy does not unescape `%%` inside a
                        # text() construct for this driver. Production code uses
                        # the Core operator instead, which handles it.
                        text("EXPLAIN SELECT id FROM listings WHERE name_norm % :q"),
                        {"q": "charizard vmax variant 7"},
                    )
                )
                .scalars()
                .all()
            )
        assert "ix_gin_listings_name_norm_trgm" in plan, plan


class TestEndToEndMatching:
    async def test_a_matching_pair_stages_two_notifications(
        self, database: Database, make_listing
    ) -> None:
        await make_listing(
            Side.HAVE, "Charizard VMAX Alt Art", user_id=1, price=240.0, attributes=CARD
        )
        result = await make_listing(
            Side.WANT, "Charizard VMAX Alt Art", user_id=2, price=250.0, attributes=CARD
        )

        assert len(result.outcome.matches) == 1
        assert result.outcome.notifications_enqueued == 2

        async with database.session() as session:
            rows = (await session.execute(select(OutboxMessage))).scalars().all()
        assert {row.recipient_user_id for row in rows} == {1, 2}
        assert {row.kind for row in rows} == {"match_found"}

    async def test_every_evaluation_is_recorded_including_non_matches(
        self, database: Database, make_listing
    ) -> None:
        # Threshold tuning needs the near-misses, not just the hits.
        await make_listing(Side.HAVE, "Charizard VMAX", user_id=1, price=240.0, attributes=CARD)
        await make_listing(Side.WANT, "Charizard VSTAR", user_id=2, price=250.0, attributes=CARD)
        async with database.session() as session:
            events = (await session.execute(select(MatchEvent))).scalars().all()
        assert len(events) == 1
        assert events[0].decision is MatchDecision.NON_MATCH
        assert events[0].field_scores["fields"]

    async def test_rerunning_a_pair_does_not_renotify(
        self, database: Database, make_listing, listing_service, registry
    ) -> None:
        have = await make_listing(
            Side.HAVE, "Charizard VMAX Alt Art", user_id=1, price=240.0, attributes=CARD
        )
        await make_listing(
            Side.WANT, "Charizard VMAX Alt Art", user_id=2, price=250.0, attributes=CARD
        )

        from whmatch.matching.engine import MatchEngine

        engine = MatchEngine(listing_service._settings)
        async with database.transaction() as session:
            listing = await session.get(Listing, have.listing.id)
            outcome = await engine.run_for_listing(
                session, listing=listing, pack=registry.get("collectibles-graded")
            )
        assert outcome.duplicates_suppressed == 1
        assert outcome.notifications_enqueued == 0

        async with database.session() as session:
            count = (
                await session.execute(select(func.count()).select_from(OutboxMessage))
            ).scalar()
        assert count == 2

    async def test_a_borderline_pair_asks_the_new_poster_only(
        self, database: Database, make_listing
    ) -> None:
        await make_listing(
            Side.HAVE,
            "Charizard VMAX Alt Art",
            user_id=1,
            price=240.0,
            attributes={**CARD, "grader": "CGC", "grade": 7},
        )
        result = await make_listing(
            Side.WANT,
            "Charizard VMAX Alt Art",
            user_id=2,
            price=250.0,
            attributes={**CARD, "grade": 10},
        )
        assert len(result.outcome.possibles) == 1

        async with database.session() as session:
            rows = (await session.execute(select(OutboxMessage))).scalars().all()
        assert len(rows) == 1
        assert rows[0].recipient_user_id == 2
        assert rows[0].kind == "match_confirm"

    async def test_the_listing_and_its_notifications_commit_together(
        self, database: Database, make_listing
    ) -> None:
        await make_listing(
            Side.HAVE, "Charizard VMAX Alt Art", user_id=1, price=240.0, attributes=CARD
        )
        await make_listing(
            Side.WANT, "Charizard VMAX Alt Art", user_id=2, price=250.0, attributes=CARD
        )
        async with database.session() as session:
            listings = (await session.execute(select(func.count()).select_from(Listing))).scalar()
            events = (await session.execute(select(func.count()).select_from(MatchEvent))).scalar()
            outbox = (
                await session.execute(select(func.count()).select_from(OutboxMessage))
            ).scalar()
        assert (listings, events, outbox) == (2, 1, 2)

    async def test_jsonb_attributes_round_trip(self, database: Database, make_listing) -> None:
        await make_listing(
            Side.HAVE,
            "Charizard VMAX",
            user_id=1,
            attributes={**CARD, "first_edition": True},
        )
        async with database.session() as session:
            listing = (await session.execute(select(Listing))).scalar_one()
        assert listing.attributes["first_edition"] is True
        assert listing.attributes["grade"] == 9

    async def test_attributes_are_queryable_by_containment(
        self, database: Database, make_listing
    ) -> None:
        # This is what the GIN index on `attributes` exists for.
        await make_listing(Side.HAVE, "Card A", user_id=1, attributes={**CARD, "grade": 9})
        await make_listing(Side.HAVE, "Card B", user_id=2, attributes={**CARD, "grade": 10})
        async with database.session() as session:
            rows = (
                (
                    await session.execute(
                        # CAST(...) rather than `::jsonb`: SQLAlchemy's bind
                        # parser reads the second colon as another parameter.
                        text(
                            "SELECT name_raw FROM listings "
                            "WHERE attributes @> CAST(:probe AS jsonb)"
                        ),
                        {"probe": '{"grade": 10}'},
                    )
                )
                .scalars()
                .all()
            )
        assert rows == ["Card B"]
