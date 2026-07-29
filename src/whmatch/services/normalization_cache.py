"""Durable cache for LLM canonicalisations.

Backs :class:`whmatch.matching.llm.NormalizationCache`. Persisting the cache
means a redeploy does not re-buy every canonicalisation the process had already
paid for.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..db import Database
from ..logging_config import get_logger
from ..matching.normalize import NormalizedText
from ..models import NormalizationCache as NormalizationCacheRow

log = get_logger(__name__)


class DatabaseNormalizationCache:
    """Postgres-backed implementation of the cache protocol."""

    def __init__(self, database: Database, model: str) -> None:
        self._db = database
        self._model = model

    async def get(self, cache_key: str) -> NormalizedText | None:
        try:
            async with self._db.session() as session:
                row = (
                    await session.execute(
                        select(NormalizationCacheRow).where(
                            NormalizationCacheRow.cache_key == cache_key
                        )
                    )
                ).scalar_one_or_none()
        except Exception as exc:  # noqa: BLE001 - a cache miss is always survivable
            log.warning("normalization_cache.read_failed", error=str(exc))
            return None

        if row is None:
            return None
        return NormalizedText(
            raw=row.raw,
            norm=row.name_norm,
            tokens=tuple(row.name_norm.split()),
            inferred=dict(row.attributes or {}),
            confidence=row.confidence,
            source="llm-cache",
        )

    async def put(self, cache_key: str, category: str, raw: str, value: NormalizedText) -> None:
        stmt = (
            pg_insert(NormalizationCacheRow)
            .values(
                cache_key=cache_key,
                category=category,
                raw=raw[:200],
                name_norm=value.norm[:200],
                attributes=dict(value.inferred),
                confidence=value.confidence,
                model=self._model[:64],
            )
            .on_conflict_do_nothing(index_elements=[NormalizationCacheRow.cache_key])
        )
        async with self._db.transaction() as session:
            await session.execute(stmt)
