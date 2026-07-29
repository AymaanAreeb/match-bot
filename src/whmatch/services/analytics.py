"""Admin analytics.

Counters live in ``daily_stats``, which holds no user identifiers at all. That
is deliberate: a server's activity report has to keep working after someone
runs ``/forget-me``, and it can only do that if the aggregate was never
personal data in the first place.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..enums import ListingStatus, MatchDecision, OutboxStatus, Side
from ..models import DailyStat, Listing, MatchEvent, OutboxMessage

_COUNTER_COLUMNS = (
    "listings_created",
    "pairs_scored",
    "matches_auto",
    "matches_possible",
    "notifications_sent",
    "notifications_failed",
    "trades_confirmed",
)


@dataclass(slots=True)
class MatchRateReport:
    """What ``/report`` shows an admin."""

    guild_id: int
    since: dt.date
    until: dt.date
    listings_created: int = 0
    pairs_scored: int = 0
    matches_auto: int = 0
    matches_possible: int = 0
    notifications_sent: int = 0
    notifications_failed: int = 0
    trades_confirmed: int = 0
    active_by_side: dict[str, int] = field(default_factory=dict)
    active_by_category: dict[str, int] = field(default_factory=dict)
    outbox_backlog: int = 0
    score_histogram: dict[str, int] = field(default_factory=dict)

    @property
    def match_rate(self) -> float:
        """Share of scored pairs that cleared the auto-notify threshold."""
        return self.matches_auto / self.pairs_scored if self.pairs_scored else 0.0

    @property
    def fill_rate(self) -> float:
        """Share of listings that produced at least one automatic match."""
        return min(self.matches_auto / self.listings_created, 1.0) if self.listings_created else 0.0

    @property
    def confirmation_rate(self) -> float:
        return self.trades_confirmed / self.matches_auto if self.matches_auto else 0.0

    @property
    def liquidity_hint(self) -> str:
        """The Stage-0 -> Stage-1 signal: is this community self-sustaining?"""
        if self.listings_created == 0:
            return "No activity yet -- seed one side of the market before promoting the bot."
        if self.matches_auto == 0:
            return (
                "Listings are arriving but nothing is matching. Check that both sides "
                "are posting, and consider lowering the thresholds with `/config`."
            )
        if self.fill_rate < 0.2:
            return "Thin but working. More listings on the scarcer side would help most."
        return "Healthy: matches are firing regularly without manual seeding."


class AnalyticsService:
    """Increments the rollup and answers the admin report."""

    async def _bump(
        self, session: AsyncSession, *, guild_id: int, category: str, day: dt.date, **deltas: int
    ) -> None:
        deltas = {k: v for k, v in deltas.items() if k in _COUNTER_COLUMNS and v}
        if not deltas:
            return
        stmt = pg_insert(DailyStat).values(guild_id=guild_id, day=day, category=category, **deltas)
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[DailyStat.guild_id, DailyStat.day, DailyStat.category],
                set_={
                    column: getattr(DailyStat, column) + value for column, value in deltas.items()
                },
            )
        )

    async def record_listing(
        self,
        session: AsyncSession,
        *,
        guild_id: int,
        category: str,
        day: dt.date,
        pairs_scored: int = 0,
        matches_auto: int = 0,
        matches_possible: int = 0,
    ) -> None:
        await self._bump(
            session,
            guild_id=guild_id,
            category=category,
            day=day,
            listings_created=1,
            pairs_scored=pairs_scored,
            matches_auto=matches_auto,
            matches_possible=matches_possible,
        )

    async def record_notification(
        self,
        session: AsyncSession,
        *,
        guild_id: int,
        category: str,
        day: dt.date,
        sent: int = 0,
        failed: int = 0,
    ) -> None:
        await self._bump(
            session,
            guild_id=guild_id,
            category=category,
            day=day,
            notifications_sent=sent,
            notifications_failed=failed,
        )

    async def record_trade(
        self, session: AsyncSession, *, guild_id: int, category: str, day: dt.date
    ) -> None:
        await self._bump(session, guild_id=guild_id, category=category, day=day, trades_confirmed=1)

    async def report(
        self,
        session: AsyncSession,
        *,
        guild_id: int,
        days: int = 30,
        now: dt.datetime | None = None,
    ) -> MatchRateReport:
        now = now or dt.datetime.now(dt.UTC)
        until = now.date()
        since = until - dt.timedelta(days=max(days - 1, 0))
        report = MatchRateReport(guild_id=guild_id, since=since, until=until)

        totals = (
            await session.execute(
                select(
                    *(
                        func.coalesce(func.sum(getattr(DailyStat, column)), 0)
                        for column in _COUNTER_COLUMNS
                    )
                ).where(
                    DailyStat.guild_id == guild_id,
                    DailyStat.day >= since,
                    DailyStat.day <= until,
                )
            )
        ).one()
        for column, value in zip(_COUNTER_COLUMNS, totals, strict=True):
            setattr(report, column, int(value or 0))

        active = (
            await session.execute(
                select(Listing.side, Listing.category, func.count())
                .where(
                    Listing.guild_id == guild_id,
                    Listing.status == ListingStatus.ACTIVE,
                    Listing.expires_at > now,
                )
                .group_by(Listing.side, Listing.category)
            )
        ).all()
        for side, category, count in active:
            key = Side(side).value
            report.active_by_side[key] = report.active_by_side.get(key, 0) + int(count)
            report.active_by_category[category] = report.active_by_category.get(category, 0) + int(
                count
            )

        report.outbox_backlog = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(OutboxMessage)
                    .where(
                        OutboxMessage.guild_id == guild_id,
                        OutboxMessage.status == OutboxStatus.PENDING,
                    )
                )
            ).scalar()
            or 0
        )

        # Score distribution over recent evaluations. This is the raw material
        # for threshold tuning: a cliff just under the auto-notify line means
        # the threshold is costing real matches.
        buckets = case(
            (MatchEvent.score >= 0.9, "0.9-1.0"),
            (MatchEvent.score >= 0.75, "0.75-0.9"),
            (MatchEvent.score >= 0.6, "0.6-0.75"),
            (MatchEvent.score >= 0.4, "0.4-0.6"),
            else_="0.0-0.4",
        ).label("bucket")
        histogram = (
            await session.execute(
                select(buckets, func.count())
                .where(
                    MatchEvent.guild_id == guild_id,
                    MatchEvent.created_at >= now - dt.timedelta(days=days),
                )
                .group_by(buckets)
            )
        ).all()
        report.score_histogram = {str(bucket): int(count) for bucket, count in histogram}
        return report

    async def recent_near_misses(
        self,
        session: AsyncSession,
        *,
        guild_id: int,
        limit: int = 10,
        now: dt.datetime | None = None,
        days: int = 14,
    ) -> list[dict[str, Any]]:
        """The highest-scoring pairs that still fell short of auto-notify.

        Fellegi & Sunter's whole point is that thresholds are a judgement call.
        These rows are how an admin sees what their current one is rejecting.
        """
        now = now or dt.datetime.now(dt.UTC)
        rows = (
            (
                await session.execute(
                    select(MatchEvent)
                    .where(
                        MatchEvent.guild_id == guild_id,
                        MatchEvent.decision != MatchDecision.MATCH,
                        MatchEvent.created_at >= now - dt.timedelta(days=days),
                    )
                    .order_by(MatchEvent.score.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "score": round(row.score, 3),
                "threshold": round(row.auto_notify_threshold, 3),
                "decision": row.decision.value,
                "category": row.category,
                "field_scores": row.field_scores,
                "created_at": row.created_at,
            }
            for row in rows
        ]
