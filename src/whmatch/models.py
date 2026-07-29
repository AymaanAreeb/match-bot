"""SQLAlchemy 2.x ORM models -- the hybrid typed-columns + JSONB schema.

The shape follows the settled answer to EAV-vs-JSONB for dynamic per-category
attributes: strongly-typed columns for the fields *every* listing has and that
we filter on (guild, side, category, price, status, expiry), and a single
``attributes`` JSONB column for whatever a niche pack defines. Querying JSONB
with a GIN index and the containment operator avoids EAV's multi-self-join
"monster queries" entirely, and -- the point of the whole design -- adding the
tenth niche pack requires no ``ALTER TABLE``.

Index plan:
    B-tree  (guild_id, category, side, status, expires_at)  -- the blocking gate
    GIN     name_norm gin_trgm_ops                          -- fuzzy candidate search
    GIN     attributes                                      -- pack attribute filters
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    true,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from .enums import (
    DeliveryChannel,
    ListingStatus,
    MatchDecision,
    OutboxStatus,
    ReportReason,
    Side,
)

#: JSONB on Postgres, plain JSON elsewhere so the metadata can still be created
#: against SQLite for quick schema smoke tests. Real queries need Postgres.
JSONBType = JSONB().with_variant(JSON(), "sqlite")

#: Discord snowflakes are unsigned 64-bit but always < 2**63, so they fit a
#: signed BIGINT without truncation.
Snowflake = BigInteger().with_variant(Integer(), "sqlite")


def _pg_enum(enum_cls: type, name: str) -> SAEnum:
    """A native PG ENUM that stores the member *values* (lowercase), not names."""
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=True,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


def utcnow_column() -> Mapped[dt.datetime]:
    return mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=False
    )


class Base(DeclarativeBase):
    """Declarative base with a shared type map."""

    type_annotation_map = {  # noqa: RUF012
        dict[str, Any]: JSONBType,
        Decimal: Numeric(14, 2),
        dt.datetime: DateTime(timezone=True),
    }


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
class NichePack(Base):
    """A category's behaviour, stored as configuration rather than code.

    ``schema`` is validated by :class:`whmatch.packs.schema.PackConfig` on load.
    Shipping a new category is an INSERT here -- no migration, no engine change.
    """

    __tablename__ = "niche_packs"

    category: Mapped[str] = mapped_column(String(64), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    schema: Mapped[dict[str, Any]] = mapped_column(JSONBType, nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    created_at: Mapped[dt.datetime] = utcnow_column()
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class GuildConfig(Base):
    """Per-server overrides. Absent columns fall back to pack, then to env."""

    __tablename__ = "guild_configs"

    guild_id: Mapped[int] = mapped_column(Snowflake, primary_key=True)
    enabled_categories: Mapped[list[str]] = mapped_column(
        JSONBType, nullable=False, default=list, server_default="[]"
    )
    default_category: Mapped[str | None] = mapped_column(String(64), nullable=True)

    auto_notify_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    possible_match_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    blocking_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    expiry_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: Where a notification goes when the recipient's DMs are closed (403).
    notify_fallback: Mapped[DeliveryChannel] = mapped_column(
        _pg_enum(DeliveryChannel, "delivery_channel"),
        nullable=False,
        default=DeliveryChannel.THREAD,
        server_default=DeliveryChannel.THREAD.value,
    )
    fallback_channel_id: Mapped[int | None] = mapped_column(Snowflake, nullable=True)

    max_active_listings_per_user: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_account_age_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    moderator_role_id: Mapped[int | None] = mapped_column(Snowflake, nullable=True)
    premium: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    created_at: Mapped[dt.datetime] = utcnow_column()
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "auto_notify_threshold IS NULL OR "
            "(auto_notify_threshold >= 0 AND auto_notify_threshold <= 1)",
            name="ck_guild_configs_auto_notify_range",
        ),
        CheckConstraint(
            "possible_match_threshold IS NULL OR "
            "(possible_match_threshold >= 0 AND possible_match_threshold <= 1)",
            name="ck_guild_configs_possible_range",
        ),
        CheckConstraint(
            "blocking_threshold IS NULL OR (blocking_threshold >= 0 AND blocking_threshold <= 1)",
            name="ck_guild_configs_blocking_range",
        ),
    )


# ---------------------------------------------------------------------------
# Listings
# ---------------------------------------------------------------------------
class Listing(Base):
    """One side of a potential trade: a "have" offer or a "want" request."""

    __tablename__ = "listings"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    channel_id: Mapped[int | None] = mapped_column(Snowflake, nullable=True)
    user_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    side: Mapped[Side] = mapped_column(_pg_enum(Side, "listing_side"), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)

    #: Exactly what the user typed, shown back to them verbatim.
    name_raw: Mapped[str] = mapped_column(String(200), nullable=False)
    #: Canonicalised form the matcher actually compares. pg_trgm indexes this.
    name_norm: Mapped[str] = mapped_column(String(200), nullable=False)

    #: For a HAVE this is the asking price; for a WANT it is the ceiling.
    price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)

    status: Mapped[ListingStatus] = mapped_column(
        _pg_enum(ListingStatus, "listing_status"),
        nullable=False,
        default=ListingStatus.ACTIVE,
        server_default=ListingStatus.ACTIVE.value,
    )
    attributes: Mapped[dict[str, Any]] = mapped_column(
        JSONBType, nullable=False, default=dict, server_default="{}"
    )

    created_at: Mapped[dt.datetime] = utcnow_column()
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        # The blocking gate: every candidate query filters on this prefix
        # before pg_trgm ever runs.
        Index(
            "ix_listings_blocking",
            "guild_id",
            "category",
            "side",
            "status",
            "expires_at",
        ),
        Index("ix_listings_user", "guild_id", "user_id", "status"),
        Index("ix_listings_expiry_sweep", "status", "expires_at"),
        # GIN + gin_trgm_ops and GIN on attributes are created in the Alembic
        # revision: they need operator classes SQLAlchemy's Index() would have
        # to spell dialect-specifically, and pg_trgm must exist first.
        CheckConstraint("quantity >= 1", name="ck_listings_quantity_positive"),
        CheckConstraint("price IS NULL OR price >= 0", name="ck_listings_price_non_negative"),
        CheckConstraint("char_length(name_norm) > 0", name="ck_listings_name_norm_nonempty"),
    )


class MatchEvent(Base):
    """Every scored pair, whatever the decision.

    Non-matches are recorded too: tuning Fellegi-Sunter weights and thresholds
    means looking at the near-misses, not just the hits.
    """

    __tablename__ = "match_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    have_id: Mapped[int] = mapped_column(
        ForeignKey("listings.id", ondelete="CASCADE"), nullable=False
    )
    want_id: Mapped[int] = mapped_column(
        ForeignKey("listings.id", ondelete="CASCADE"), nullable=False
    )

    #: Posterior P(match) in [0, 1] -- what the thresholds compare against.
    score: Mapped[float] = mapped_column(Float, nullable=False)
    #: Total Fellegi-Sunter log2 likelihood ratio, in bits, before the prior.
    weight_bits: Mapped[float] = mapped_column(Float, nullable=False)
    decision: Mapped[MatchDecision] = mapped_column(
        _pg_enum(MatchDecision, "match_decision"), nullable=False
    )
    auto_notify_threshold: Mapped[float] = mapped_column(Float, nullable=False)
    possible_match_threshold: Mapped[float] = mapped_column(Float, nullable=False)
    #: Per-field contributions, kept for the admin report and weight tuning.
    field_scores: Mapped[dict[str, Any]] = mapped_column(
        JSONBType, nullable=False, default=dict, server_default="{}"
    )

    notified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    #: What a human said when asked "is this actually a match?". None until
    #: someone is asked. This is the only ground truth the system ever gets,
    #: and it is what makes the logged scores tunable rather than merely
    #: observable -- see `/report thresholds`.
    human_verdict: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[dt.datetime] = utcnow_column()

    have: Mapped[Listing] = relationship(foreign_keys=[have_id], lazy="raise")
    want: Mapped[Listing] = relationship(foreign_keys=[want_id], lazy="raise")

    __table_args__ = (
        # Re-running the matcher over the same pair must not create a second
        # event (and therefore must not re-notify).
        UniqueConstraint("have_id", "want_id", name="uq_match_events_pair"),
        Index("ix_match_events_guild_created", "guild_id", "created_at"),
        Index("ix_match_events_category_decision", "guild_id", "category", "decision"),
        CheckConstraint("score >= 0 AND score <= 1", name="ck_match_events_score_range"),
        CheckConstraint("have_id <> want_id", name="ck_match_events_distinct_listings"),
    )


# ---------------------------------------------------------------------------
# Notifications -- the transactional outbox
# ---------------------------------------------------------------------------
class OutboxMessage(Base):
    """A notification staged in the same transaction that wrote the match.

    The dual-write problem: "insert the match" and "send the DM" hit two
    systems that cannot commit atomically together. Writing the intent to this
    table inside the match's own transaction, and letting a separate relay
    deliver it, converts that into at-least-once delivery.

    At-least-once means duplicates are possible, so the relay is idempotent:
    ``idempotency_key`` is unique, and re-inserting the same key is a no-op
    rather than a second DM.
    """

    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)

    guild_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    listing_id: Mapped[int | None] = mapped_column(
        ForeignKey("listings.id", ondelete="CASCADE"), nullable=True
    )
    match_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("match_events.id", ondelete="CASCADE"), nullable=True
    )
    recipient_user_id: Mapped[int] = mapped_column(Snowflake, nullable=False)

    kind: Mapped[str] = mapped_column(String(48), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONBType, nullable=False, default=dict, server_default="{}"
    )

    status: Mapped[OutboxStatus] = mapped_column(
        _pg_enum(OutboxStatus, "outbox_status"),
        nullable=False,
        default=OutboxStatus.PENDING,
        server_default=OutboxStatus.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    next_attempt_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    delivered_via: Mapped[DeliveryChannel] = mapped_column(
        _pg_enum(DeliveryChannel, "delivery_channel"),
        nullable=False,
        default=DeliveryChannel.NONE,
        server_default=DeliveryChannel.NONE.value,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = utcnow_column()
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # The relay's claim query: WHERE status='pending' AND next_attempt_at<=now()
        # ORDER BY next_attempt_at ... FOR UPDATE SKIP LOCKED.
        Index("ix_outbox_due", "status", "next_attempt_at"),
        Index("ix_outbox_recipient", "recipient_user_id"),
        CheckConstraint("attempts >= 0", name="ck_outbox_attempts_non_negative"),
    )


# ---------------------------------------------------------------------------
# Trust & safety
# ---------------------------------------------------------------------------
class Reputation(Base):
    """A deliberately thin counter.

    Resnick & Zeckhauser found eBay feedback was left over half the time and was
    "almost always positive" (negatives from ~0.5% of sellers, ~1.2% of buyers),
    with buyer/seller scores highly correlated -- reciprocation and retaliation.
    So this stores a count of *mutually confirmed* trades rather than free-text
    ratings: there is nothing to retaliate against.
    """

    __tablename__ = "reputation"

    user_id: Mapped[int] = mapped_column(Snowflake, primary_key=True)
    guild_id: Mapped[int] = mapped_column(Snowflake, primary_key=True)
    completed_trades: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    disputed_trades: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    first_seen_at: Mapped[dt.datetime] = utcnow_column()
    last_trade_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint("completed_trades >= 0", name="ck_reputation_trades_non_negative"),
    )


class TradeConfirmation(Base):
    """One party's private verdict on a match.

    Double-blind: neither side's answer is revealed until both have submitted
    (or the window lapses), so nobody can mirror a negative out of spite.
    """

    __tablename__ = "trade_confirmations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    match_event_id: Mapped[int] = mapped_column(
        ForeignKey("match_events.id", ondelete="CASCADE"), nullable=False
    )
    guild_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    user_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    counterparty_user_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    completed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[dt.datetime] = utcnow_column()
    revealed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("match_event_id", "user_id", name="uq_trade_confirmation_once"),
        Index("ix_trade_confirmations_user", "guild_id", "user_id"),
    )


class AbuseReport(Base):
    """The in-app reporting mechanism the Discord Developer Policy requires."""

    __tablename__ = "abuse_reports"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    reporter_user_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    reported_user_id: Mapped[int] = mapped_column(Snowflake, nullable=False)
    listing_id: Mapped[int | None] = mapped_column(
        ForeignKey("listings.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[ReportReason] = mapped_column(
        _pg_enum(ReportReason, "report_reason"), nullable=False
    )
    details: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    handled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    handled_by: Mapped[int | None] = mapped_column(Snowflake, nullable=True)
    created_at: Mapped[dt.datetime] = utcnow_column()

    __table_args__ = (Index("ix_abuse_reports_open", "guild_id", "handled", "created_at"),)


class BotBan(Base):
    """A per-guild block. Moderation stays scoped to the server that issued it."""

    __tablename__ = "bot_bans"

    guild_id: Mapped[int] = mapped_column(Snowflake, primary_key=True)
    user_id: Mapped[int] = mapped_column(Snowflake, primary_key=True)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    banned_by: Mapped[int] = mapped_column(Snowflake, nullable=False)
    created_at: Mapped[dt.datetime] = utcnow_column()


# ---------------------------------------------------------------------------
# Analytics & caches
# ---------------------------------------------------------------------------
class DailyStat(Base):
    """User-free rollup so ``/report`` survives ``/forget-me``.

    Personal rows are hard-deleted on request; these aggregates carry no user
    identifiers, so retention here does not conflict with erasure.
    """

    __tablename__ = "daily_stats"

    guild_id: Mapped[int] = mapped_column(Snowflake, primary_key=True)
    day: Mapped[dt.date] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(String(64), primary_key=True)

    listings_created: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    pairs_scored: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    matches_auto: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    matches_possible: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    notifications_sent: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    notifications_failed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    trades_confirmed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )


class NormalizationCache(Base):
    """Cache of LLM-canonicalised names.

    The LLM4EM literature flags per-call cost and latency as the binding
    constraint, so the model is never in the per-candidate-pair path -- it runs
    at most once per distinct raw string, on cache miss.
    """

    __tablename__ = "normalization_cache"

    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    raw: Mapped[str] = mapped_column(String(200), nullable=False)
    name_norm: Mapped[str] = mapped_column(String(200), nullable=False)
    attributes: Mapped[dict[str, Any]] = mapped_column(
        JSONBType, nullable=False, default=dict, server_default="{}"
    )
    confidence: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default="0"
    )
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[dt.datetime] = utcnow_column()
