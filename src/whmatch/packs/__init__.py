"""Niche packs: category behaviour expressed as configuration.

A pack is a JSON document that declares which attributes a category has, which
of them must agree exactly, which tolerate a band, how much evidence each one
carries, and what the abbreviation dictionary is. Adding a category is an
INSERT into ``niche_packs`` -- no migration, no engine change.
"""

from __future__ import annotations

from .registry import PackRegistry
from .schema import (
    AttributeConfig,
    NameConfig,
    PackConfig,
    PriceConfig,
    ThresholdConfig,
    ValidationConfig,
)

__all__ = [
    "AttributeConfig",
    "NameConfig",
    "PackConfig",
    "PackRegistry",
    "PriceConfig",
    "ThresholdConfig",
    "ValidationConfig",
]
