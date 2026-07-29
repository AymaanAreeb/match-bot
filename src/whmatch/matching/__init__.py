"""The matching pipeline.

    normalise -> block (pg_trgm) -> score (Fellegi-Sunter) -> threshold -> notify

Everything in :mod:`~whmatch.matching.normalize`, :mod:`~whmatch.matching.similarity`
and :mod:`~whmatch.matching.scoring` is pure and Discord-agnostic: no database,
no network, no ``discord`` import. That is what makes the bulk of the test
pyramid cheap unit tests rather than end-to-end runs.
"""

from __future__ import annotations

from .normalize import NormalizedText, Normalizer, RuleNormalizer, normalize_token, parse_set
from .scoring import FieldScore, ListingView, PairScore, score_pair
from .similarity import (
    blended_similarity,
    jaro,
    jaro_winkler,
    trigram_similarity,
    trigrams,
)

__all__ = [
    "FieldScore",
    "ListingView",
    "NormalizedText",
    "Normalizer",
    "PairScore",
    "RuleNormalizer",
    "blended_similarity",
    "jaro",
    "jaro_winkler",
    "normalize_token",
    "parse_set",
    "score_pair",
    "trigram_similarity",
    "trigrams",
]
