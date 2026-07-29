"""Acting on a match: confirming a borderline one, or reporting the other party.

The interesting method here is :meth:`MatchInteractionService.accept_possible`.
Fellegi-Sunter's middle band is the pairs the model is genuinely unsure about,
and every answer a human gives about one is a labelled example -- stored on
``match_events.human_verdict``. Over time that turns threshold tuning from
guesswork into arithmetic, which is why the band exists rather than being
collapsed into a single cutoff.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import Database
from ..enums import MatchDecision, ReportReason
from ..errors import NotPermittedError, ValidationError
from ..logging_config import get_logger
from ..models import AbuseReport, Listing, MatchEvent
from ..outbox.repository import OutboxKind, enqueue
from ..packs.registry import PackRegistry

log = get_logger(__name__)


@dataclass(slots=True)
class VerdictCounts:
    """Human verdicts bucketed by score band -- the threshold-tuning view."""

    band: str
    confirmed: int
    rejected: int

    @property
    def precision(self) -> float:
        total = self.confirmed + self.rejected
        return self.confirmed / total if total else 0.0


class MatchInteractionService:
    def __init__(self, *, database: Database, packs: PackRegistry) -> None:
        self._db = database
        self._packs = packs

    async def _load(
        self, session: AsyncSession, match_event_id: int, user_id: int
    ) -> tuple[MatchEvent, Listing, Listing, int]:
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
                "a listing in that match has been removed",
                user_message="One of those listings has since been removed.",
            )
        participants = {have.user_id, want.user_id}
        if user_id not in participants:
            raise NotPermittedError(
                f"user {user_id} not part of match {match_event_id}",
                user_message="You weren't part of that match.",
            )
        return event, have, want, (participants - {user_id}).pop()

    async def accept_possible(
        self, *, match_event_id: int, user_id: int, now: dt.datetime | None = None
    ) -> int:
        """Promote a borderline pair to a real introduction. Returns rows staged."""
        now = now or dt.datetime.now(dt.UTC)
        async with self._db.transaction() as session:
            event, have, want, _ = await self._load(session, match_event_id, user_id)
            if event.human_verdict is True:
                return 0

            event.human_verdict = True
            pack = self._packs.try_get(event.category)

            staged = 0
            for own, other in ((have, want), (want, have)):
                payload = {
                    "guild_id": event.guild_id,
                    "category": event.category,
                    "category_display": pack.display_name if pack else event.category,
                    "match_event_id": event.id,
                    "score": round(event.score, 4),
                    "decision": MatchDecision.MATCH.value,
                    "your_listing": _summary(own, pack),
                    "their_listing": _summary(other, pack),
                    "counterparty_user_id": other.user_id,
                    "scam_warning": pack.safety.scam_warning if pack else "",
                    "discourage_real_money": (pack.safety.discourage_real_money if pack else False),
                    "confirmed_by_human": True,
                }
                if await enqueue(
                    session,
                    guild_id=event.guild_id,
                    recipient_user_id=own.user_id,
                    kind=OutboxKind.MATCH_FOUND,
                    payload=payload,
                    match_event_id=event.id,
                ):
                    staged += 1

        log.info(
            "match.possible_accepted",
            match_event_id=match_event_id,
            by=user_id,
            staged=staged,
        )
        return staged

    async def reject_possible(self, *, match_event_id: int, user_id: int) -> None:
        """Record that a human says this pair is not a match."""
        async with self._db.transaction() as session:
            event, _have, _want, _ = await self._load(session, match_event_id, user_id)
            event.human_verdict = False
        log.info("match.possible_rejected", match_event_id=match_event_id, by=user_id)

    async def report_counterparty(
        self,
        *,
        match_event_id: int,
        reporter_user_id: int,
        reason: ReportReason,
        details: str | None = None,
        now: dt.datetime | None = None,
    ) -> AbuseReport:
        """File a report against the other party in a match."""
        now = now or dt.datetime.now(dt.UTC)
        async with self._db.transaction() as session:
            event, have, want, counterparty = await self._load(
                session, match_event_id, reporter_user_id
            )
            listing_id = have.id if have.user_id == counterparty else want.id

            recent = int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(AbuseReport)
                        .where(
                            AbuseReport.guild_id == event.guild_id,
                            AbuseReport.reporter_user_id == reporter_user_id,
                            AbuseReport.reported_user_id == counterparty,
                            AbuseReport.created_at >= now - dt.timedelta(hours=24),
                        )
                    )
                ).scalar()
                or 0
            )
            if recent >= 3:
                raise ValidationError(
                    "report flood",
                    user_message=(
                        "You've already reported this user recently — moderators "
                        "have the earlier reports."
                    ),
                )

            report = AbuseReport(
                guild_id=event.guild_id,
                reporter_user_id=reporter_user_id,
                reported_user_id=counterparty,
                listing_id=listing_id,
                reason=reason,
                details=(details or "").strip()[:1000] or None,
                created_at=now,
            )
            session.add(report)
            await session.flush()

        log.warning(
            "match.counterparty_reported",
            report_id=report.id,
            match_event_id=match_event_id,
            reason=reason.value,
        )
        return report

    async def verdict_breakdown(
        self, session: AsyncSession, *, guild_id: int, days: int = 90
    ) -> list[VerdictCounts]:
        """Confirmed vs rejected human verdicts by score band.

        Read this as a precision curve: if the 0.6-0.75 band is mostly
        confirmed, the auto-notify threshold is set too high and real matches
        are being demoted to prompts.
        """
        from sqlalchemy import case

        since = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
        band = case(
            (MatchEvent.score >= 0.9, "0.90-1.00"),
            (MatchEvent.score >= 0.8, "0.80-0.90"),
            (MatchEvent.score >= 0.7, "0.70-0.80"),
            (MatchEvent.score >= 0.6, "0.60-0.70"),
            else_="below 0.60",
        ).label("band")
        rows = (
            await session.execute(
                select(
                    band,
                    func.count().filter(MatchEvent.human_verdict.is_(True)),
                    func.count().filter(MatchEvent.human_verdict.is_(False)),
                )
                .where(
                    MatchEvent.guild_id == guild_id,
                    MatchEvent.human_verdict.is_not(None),
                    MatchEvent.created_at >= since,
                )
                .group_by(band)
                .order_by(band.desc())
            )
        ).all()
        return [VerdictCounts(str(b), int(c or 0), int(r or 0)) for b, c, r in rows]


def _summary(listing: Listing, pack: object) -> dict[str, object]:
    from ..matching.engine import listing_summary
    from ..packs.schema import PackConfig

    if isinstance(pack, PackConfig):
        return listing_summary(listing, pack)
    return {
        "listing_id": listing.id,
        "user_id": listing.user_id,
        "side": listing.side.value,
        "name": listing.name_raw,
        "price": float(listing.price) if listing.price is not None else None,
        "quantity": listing.quantity,
        "notes": listing.notes,
        "attributes": {},
    }
