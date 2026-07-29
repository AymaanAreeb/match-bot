"""Enumerations shared by the persistence layer and the pure matching core.

These are plain ``str`` enums so they serialise cleanly into JSONB payloads and
compare equal to the raw strings that come back from Postgres.
"""

from __future__ import annotations

import enum


class Side(enum.StrEnum):
    """Which side of the market a listing sits on."""

    HAVE = "have"
    WANT = "want"

    @property
    def opposite(self) -> Side:
        return Side.WANT if self is Side.HAVE else Side.HAVE


class ListingStatus(enum.StrEnum):
    ACTIVE = "active"
    MATCHED = "matched"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class OutboxStatus(enum.StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class DeliveryChannel(enum.StrEnum):
    """How an outbox row was ultimately delivered.

    The fallback chain is DM -> private thread -> channel ping; a row records
    which rung it landed on so the admin report can show DM-block rates.
    """

    DM = "dm"
    THREAD = "thread"
    CHANNEL = "channel"
    NONE = "none"


class MatchDecision(enum.StrEnum):
    """Fellegi-Sunter's three-way outcome.

    Fellegi & Sunter (1969) deliberately reserve a middle band rather than
    forcing every pair into match/non-match; borderline pairs are surfaced for
    human confirmation instead of being silently dropped or wrongly fired.
    """

    MATCH = "match"
    POSSIBLE = "possible"
    NON_MATCH = "non_match"


class AttributeMatchMode(enum.StrEnum):
    """How a niche-pack attribute contributes to the pair score."""

    EXACT = "exact"
    ORDINAL = "ordinal"
    NUMERIC = "numeric"
    SET_OVERLAP = "set_overlap"
    FUZZY = "fuzzy"


class Comparison(enum.StrEnum):
    """Directionality of an ordinal or numeric comparison.

    ``SYMMETRIC``   both sides must land near each other.
    ``WANT_AT_LEAST`` the want side states a floor (condition >= "near mint").
    ``WANT_AT_MOST``  the want side states a ceiling (level <= 40).
    """

    SYMMETRIC = "symmetric"
    WANT_AT_LEAST = "want_at_least"
    WANT_AT_MOST = "want_at_most"


class ReportReason(enum.StrEnum):
    SCAM = "scam"
    HARASSMENT = "harassment"
    SPAM = "spam"
    PROHIBITED_ITEM = "prohibited_item"
    OTHER = "other"
