"""The matcher: blocking, scoring, persistence and notification staging.

Event-driven, not polling. A new listing triggers a match pass synchronously in
application code, inside the same transaction that wrote the listing, and that
transaction also stages the outbox rows. Either all three land or none do.

At this scale a message queue would be premature. The outbox table *is* the
queue, and Postgres' ``FOR UPDATE SKIP LOCKED`` is the consumer group.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..enums import MatchDecision, Side
from ..logging_config import get_logger
from ..metrics import CANDIDATES_SCORED, MATCH_EVENTS, MATCH_LATENCY
from ..models import GuildConfig, Listing, MatchEvent
from ..outbox.repository import OutboxKind, enqueue
from ..packs.schema import PackConfig
from .blocking import find_candidates
from .scoring import GATED_WEIGHT_BITS, ListingView, PairScore, score_pair

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Thresholds:
    """Effective thresholds after layering guild overrides onto the pack."""

    auto_notify: float
    possible_match: float
    blocking: float
    prior: float
    candidate_limit: int


def resolve_thresholds(
    pack: PackConfig, guild_config: GuildConfig | None, settings: Settings
) -> Thresholds:
    """Layer configuration: env defaults < niche pack < per-guild ``/config``.

    A guild admin who has tuned nothing gets the pack's fitted values; one who
    has turned the dial gets their own.
    """
    auto = pack.thresholds.auto_notify
    possible = pack.thresholds.possible_match
    blocking = pack.name.blocking_threshold

    if guild_config is not None:
        if guild_config.auto_notify_threshold is not None:
            auto = guild_config.auto_notify_threshold
        if guild_config.possible_match_threshold is not None:
            possible = guild_config.possible_match_threshold
        if guild_config.blocking_threshold is not None:
            blocking = guild_config.blocking_threshold

    # An inverted pair would make every match "possible" and none automatic.
    possible = min(possible, auto)
    return Thresholds(
        auto_notify=auto,
        possible_match=possible,
        blocking=blocking,
        prior=pack.thresholds.prior_match_probability,
        candidate_limit=settings.blocking_candidate_limit,
    )


@dataclass(slots=True)
class MatchOutcome:
    """What one match pass did."""

    listing_id: int
    candidates_considered: int = 0
    matches: list[PairScore] = field(default_factory=list)
    possibles: list[PairScore] = field(default_factory=list)
    rejected: int = 0
    notifications_enqueued: int = 0
    duplicates_suppressed: int = 0

    @property
    def scored(self) -> int:
        return len(self.matches) + len(self.possibles) + self.rejected


def listing_summary(listing: Listing, pack: PackConfig) -> dict[str, Any]:
    """The slice of a listing a notification needs, and nothing more.

    The payload is a copy, so it is kept deliberately thin (GDPR 5(1)(c) data
    minimisation) and purged with the rest of the settled outbox. Public
    because the "confirm this match" flow re-renders the same shape.
    """
    price = listing.price
    labelled: dict[str, Any] = {}
    for attr in pack.attributes:
        value = listing.attributes.get(attr.key) if listing.attributes else None
        if value is not None and value != "":
            labelled[attr.label] = value
    return {
        "listing_id": listing.id,
        "user_id": listing.user_id,
        "side": Side(listing.side).value,
        "name": listing.name_raw,
        "price": float(price) if isinstance(price, Decimal | int | float) else None,
        "quantity": listing.quantity,
        "notes": listing.notes,
        "attributes": labelled,
        "created_at": listing.created_at.isoformat() if listing.created_at else None,
    }


class MatchEngine:
    """Runs a match pass for a newly created or edited listing."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def run_for_listing(
        self,
        session: AsyncSession,
        *,
        listing: Listing,
        pack: PackConfig,
        guild_config: GuildConfig | None = None,
        now: dt.datetime | None = None,
    ) -> MatchOutcome:
        """Block, score, persist and stage notifications for ``listing``.

        Call inside an open transaction. Nothing is committed here: the caller
        owns the unit of work so the listing, its match events and their outbox
        rows commit as one.
        """
        now = now or dt.datetime.now(dt.UTC)
        thresholds = resolve_thresholds(pack, guild_config, self._settings)
        outcome = MatchOutcome(listing_id=listing.id)

        with MATCH_LATENCY.time(category=listing.category):
            candidates = await find_candidates(
                session,
                listing=listing,
                threshold=thresholds.blocking,
                limit=thresholds.candidate_limit,
                now=now,
            )
            outcome.candidates_considered = len(candidates)
            CANDIDATES_SCORED.observe(len(candidates))

            subject = ListingView.from_model(listing)
            for candidate, _similarity in candidates:
                other = ListingView.from_model(candidate)
                have, want = (subject, other) if subject.side is Side.HAVE else (other, subject)
                pair = score_pair(
                    have,
                    want,
                    pack,
                    auto_notify_threshold=thresholds.auto_notify,
                    possible_match_threshold=thresholds.possible_match,
                    prior=thresholds.prior,
                )
                MATCH_EVENTS.inc(category=listing.category, decision=pair.decision.value)

                event_id = await self._record_event(session, listing=listing, pair=pair, now=now)
                if event_id is None:
                    # This pair was already scored and, if it qualified,
                    # already notified. Re-notifying would be the duplicate the
                    # unique constraint exists to prevent.
                    outcome.duplicates_suppressed += 1
                    continue

                if pair.decision is MatchDecision.MATCH:
                    outcome.matches.append(pair)
                    outcome.notifications_enqueued += await self._notify_match(
                        session,
                        event_id=event_id,
                        pair=pair,
                        listing=listing,
                        counterpart=candidate,
                        pack=pack,
                    )
                elif pair.decision is MatchDecision.POSSIBLE:
                    outcome.possibles.append(pair)
                    outcome.notifications_enqueued += await self._notify_possible(
                        session,
                        event_id=event_id,
                        pair=pair,
                        listing=listing,
                        counterpart=candidate,
                        pack=pack,
                    )
                else:
                    outcome.rejected += 1

        log.info(
            "match.pass_complete",
            listing_id=listing.id,
            guild_id=listing.guild_id,
            category=listing.category,
            candidates=outcome.candidates_considered,
            matches=len(outcome.matches),
            possibles=len(outcome.possibles),
            rejected=outcome.rejected,
            notifications=outcome.notifications_enqueued,
            duplicates=outcome.duplicates_suppressed,
        )
        return outcome

    async def _record_event(
        self,
        session: AsyncSession,
        *,
        listing: Listing,
        pair: PairScore,
        now: dt.datetime,
    ) -> int | None:
        """Insert the match event. Returns None if this pair was already scored.

        Every evaluation is recorded, including non-matches: tuning the weights
        later means studying the near-misses, and a threshold you cannot
        measure is a threshold you cannot move.
        """
        stmt = (
            pg_insert(MatchEvent)
            .values(
                guild_id=listing.guild_id,
                category=listing.category,
                have_id=pair.have_id,
                want_id=pair.want_id,
                score=pair.score,
                weight_bits=(
                    pair.weight_bits if math.isfinite(pair.weight_bits) else GATED_WEIGHT_BITS
                ),
                decision=pair.decision,
                auto_notify_threshold=pair.auto_notify_threshold,
                possible_match_threshold=pair.possible_match_threshold,
                field_scores=pair.field_scores_json(),
                notified=pair.decision is not MatchDecision.NON_MATCH,
                created_at=now,
            )
            .on_conflict_do_nothing(index_elements=["have_id", "want_id"])
            .returning(MatchEvent.id)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def _notify_match(
        self,
        session: AsyncSession,
        *,
        event_id: int,
        pair: PairScore,
        listing: Listing,
        counterpart: Listing,
        pack: PackConfig,
    ) -> int:
        """Tell both sides. Each gets their own row, so one blocked DM does not
        cost the other party their notification."""
        staged = 0
        for recipient, own, other in (
            (listing.user_id, listing, counterpart),
            (counterpart.user_id, counterpart, listing),
        ):
            payload = {
                "guild_id": listing.guild_id,
                "category": listing.category,
                "category_display": pack.display_name,
                "match_event_id": event_id,
                "score": round(pair.score, 4),
                "decision": pair.decision.value,
                "your_listing": listing_summary(own, pack),
                "their_listing": listing_summary(other, pack),
                "counterparty_user_id": other.user_id,
                "scam_warning": pack.safety.scam_warning,
                "discourage_real_money": pack.safety.discourage_real_money,
                "explanation": pair.explain(),
            }
            if await enqueue(
                session,
                guild_id=listing.guild_id,
                recipient_user_id=recipient,
                kind=OutboxKind.MATCH_FOUND,
                payload=payload,
                match_event_id=event_id,
            ):
                staged += 1
        return staged

    async def _notify_possible(
        self,
        session: AsyncSession,
        *,
        event_id: int,
        pair: PairScore,
        listing: Listing,
        counterpart: Listing,
        pack: PackConfig,
    ) -> int:
        """Ask only the *new* listing's owner to confirm.

        Fellegi-Sunter's middle band means "we are not sure". Broadcasting an
        unsure match to both parties would spend the older poster's attention
        on our uncertainty; asking the person who just posted costs one click
        and reveals the other side only if they say yes.
        """
        payload = {
            "guild_id": listing.guild_id,
            "category": listing.category,
            "category_display": pack.display_name,
            "match_event_id": event_id,
            "score": round(pair.score, 4),
            "decision": pair.decision.value,
            "your_listing": listing_summary(listing, pack),
            "their_listing": listing_summary(counterpart, pack),
            "counterparty_user_id": counterpart.user_id,
            "scam_warning": pack.safety.scam_warning,
            "discourage_real_money": pack.safety.discourage_real_money,
            "explanation": pair.explain(),
        }
        created = await enqueue(
            session,
            guild_id=listing.guild_id,
            recipient_user_id=listing.user_id,
            kind=OutboxKind.MATCH_CONFIRM,
            payload=payload,
            match_event_id=event_id,
        )
        return int(created)
