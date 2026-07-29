"""Premium Apps monetisation stub -- disabled by default.

Discord's native Premium Apps lets an app charge inside Discord (recurring
monthly subscriptions and one-time purchases), gated by the SKU/Entitlement API.
The revenue split is 85/15 in the developer's favour up to $1M cumulative gross
sales, reverting to the standard 30% platform fee beyond that.

The pricing shape here follows two-sided-market logic: subsidise the side that
creates liquidity and charge the side that captures the value. Individual
traders post free forever -- they *are* the inventory, and charging them would
kill the thickness the whole thing depends on. Servers pay for multiple
categories, higher caps and analytics.

Everything is off unless ``WHMATCH_PREMIUM_ENABLED=true``. With it off,
:meth:`PremiumGate.limits` returns the unlimited tier, so the free build has no
artificial ceilings.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .config import Settings
from .logging_config import get_logger

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class TierLimits:
    """What a guild may do at its current tier."""

    name: str
    max_categories: int
    max_active_listings_per_user: int
    analytics_days: int
    near_miss_analysis: bool
    priority_notifications: bool

    @property
    def unlimited(self) -> bool:
        return self.max_categories >= 1_000


UNLIMITED = TierLimits(
    name="unlimited",
    max_categories=10_000,
    max_active_listings_per_user=10_000,
    analytics_days=365,
    near_miss_analysis=True,
    priority_notifications=False,
)

FREE = TierLimits(
    name="free",
    max_categories=1,
    max_active_listings_per_user=10,
    analytics_days=7,
    near_miss_analysis=False,
    priority_notifications=False,
)

PREMIUM = TierLimits(
    name="premium",
    max_categories=10,
    max_active_listings_per_user=50,
    analytics_days=180,
    near_miss_analysis=True,
    priority_notifications=True,
)


class _EntitlementLike(Protocol):
    sku_id: int

    def is_expired(self) -> bool: ...


class PremiumGate:
    """Reads entitlements and answers "what is this guild allowed to do?"."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def enabled(self) -> bool:
        return self._settings.premium_enabled and self._settings.premium_sku_id is not None

    def has_entitlement(self, entitlements: Any) -> bool:
        """True when an active entitlement for our SKU is present."""
        if not self.enabled:
            return False
        sku_id = self._settings.premium_sku_id
        for entitlement in entitlements or ():
            if getattr(entitlement, "sku_id", None) != sku_id:
                continue
            is_expired = getattr(entitlement, "is_expired", None)
            if callable(is_expired) and is_expired():
                continue
            return True
        return False

    def limits(self, entitlements: Any = None, *, guild_premium_flag: bool = False) -> TierLimits:
        """Resolve the effective tier.

        With monetisation off, every guild gets :data:`UNLIMITED`: a disabled
        paywall must not quietly become a degraded free tier.
        """
        if not self.enabled:
            return UNLIMITED
        if guild_premium_flag or self.has_entitlement(entitlements):
            return PREMIUM
        return FREE

    def upsell(self, feature: str) -> str:
        """The message shown when a free guild hits a paid feature."""
        return (
            f"**{feature}** is part of the paid tier for this server. "
            "An admin can upgrade from the bot's store page in the App Directory. "
            "Core matching stays free."
        )
