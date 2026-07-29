"""Candidate generation ("blocking").

Scoring every active listing against every other one is quadratic and pointless
-- almost all pairs are obviously unrelated. Blocking narrows the field first,
with a cheap, index-backed predicate, and only the survivors get the full
Fellegi-Sunter treatment.

The block is:

    same guild  AND  same category  AND  opposite side  AND  still active
    AND  not expired  AND  a different poster  AND  name_norm %% :query

That last operator is pg_trgm's similarity test, which a
``GIN (name_norm gin_trgm_ops)`` index can answer without touching the heap.
The threshold behind ``%%`` is session state, not a literal, so it is set per
transaction with ``set_config(..., is_local => true)``.

Every value is bound as a parameter. Nothing here concatenates user input into
SQL -- OWASP's Query Parameterization Cheat Sheet is the whole reason the
similarity threshold is passed through ``set_config`` rather than interpolated
into a ``SET`` statement, which takes no placeholders.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import Float, Select, and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..enums import ListingStatus, Side
from ..logging_config import get_logger
from ..models import Listing

log = get_logger(__name__)

#: Never pull back more than this many candidates in one pass, whatever the
#: caller asks for. Bounds the worst case when a very common name is posted
#: into a very busy guild.
HARD_CANDIDATE_CEILING = 1_000


async def set_similarity_threshold(session: AsyncSession, threshold: float) -> None:
    """Set ``pg_trgm.similarity_threshold`` for the current transaction.

    ``SET`` does not accept bind parameters, so the value goes through
    ``set_config``, which does. ``is_local => true`` scopes it to the
    transaction, so a pack with an unusual threshold can never leak its setting
    onto the next query that borrows the same pooled connection.
    """
    await session.execute(
        text("SELECT set_config('pg_trgm.similarity_threshold', :threshold, true)"),
        {"threshold": f"{max(0.0, min(threshold, 1.0)):.6f}"},
    )


def candidate_query(
    *,
    guild_id: int,
    category: str,
    opposite_side: Side,
    name_norm: str,
    exclude_user_id: int,
    now: dt.datetime,
    limit: int,
) -> Select[tuple[Listing, float]]:
    """Build the blocking SELECT. Pure -- no session, so it is unit-testable."""
    similarity = func.similarity(Listing.name_norm, name_norm).cast(Float)
    return (
        select(Listing, similarity.label("similarity"))
        .where(
            and_(
                Listing.guild_id == guild_id,
                Listing.category == category,
                Listing.side == opposite_side,
                Listing.status == ListingStatus.ACTIVE,
                Listing.expires_at > now,
                Listing.user_id != exclude_user_id,
                # The pg_trgm similarity operator, honouring the threshold set
                # by set_similarity_threshold() above.
                Listing.name_norm.op("%", is_comparison=True)(name_norm),
            )
        )
        .order_by(similarity.desc(), Listing.created_at.asc())
        .limit(min(limit, HARD_CANDIDATE_CEILING))
    )


async def find_candidates(
    session: AsyncSession,
    *,
    listing: Listing,
    threshold: float,
    limit: int,
    now: dt.datetime | None = None,
) -> list[tuple[Listing, float]]:
    """Return opposite-side candidates for ``listing``, best trigram match first.

    The returned similarity is Postgres' own ``similarity()``. It is not the
    score -- it is the blocking key, reported so that a too-tight or too-loose
    threshold is visible in the logs rather than inferred from missing matches.
    """
    now = now or dt.datetime.now(dt.UTC)
    side = Side(listing.side)

    await set_similarity_threshold(session, threshold)
    stmt = candidate_query(
        guild_id=listing.guild_id,
        category=listing.category,
        opposite_side=side.opposite,
        name_norm=listing.name_norm,
        exclude_user_id=listing.user_id,
        now=now,
        limit=limit,
    )
    rows = (await session.execute(stmt)).all()
    candidates = [(row[0], float(row[1])) for row in rows]

    log.debug(
        "blocking.candidates",
        listing_id=listing.id,
        category=listing.category,
        side=side.value,
        threshold=threshold,
        found=len(candidates),
        truncated=len(candidates) >= min(limit, HARD_CANDIDATE_CEILING),
    )
    return candidates


def expired_listing_filter(now: dt.datetime) -> object:
    """Predicate for listings the sweeper should retire."""
    return and_(Listing.status == ListingStatus.ACTIVE, Listing.expires_at <= now)


def deletable_listing_filter(cutoff: dt.datetime) -> object:
    """Predicate for rows past the retention window.

    GDPR Article 5(1)(e) storage limitation: data is kept "no longer than is
    necessary for the purposes". An expired or cancelled listing has served its
    purpose, so after the retention window it is *deleted*, not tombstoned.
    """
    return and_(
        Listing.status.in_([ListingStatus.EXPIRED, ListingStatus.CANCELLED, ListingStatus.MATCHED]),
        or_(Listing.updated_at <= cutoff, Listing.expires_at <= cutoff),
    )
