"""Loading, validating and caching niche packs.

Packs live in the ``niche_packs`` table. The JSON files under ``builtin/`` are
seeds, not the source of truth: ``sync_builtin()`` inserts them once, after
which an operator can edit the row without redeploying.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..errors import ConfigError, PackNotFoundError
from ..logging_config import get_logger
from ..models import NichePack
from .schema import PackConfig

log = get_logger(__name__)

BUILTIN_DIR = Path(__file__).parent / "builtin"


def load_pack_file(path: Path) -> PackConfig:
    """Parse and validate one pack JSON file.

    Raises :class:`ConfigError` with the offending file named, because "which
    pack is broken" is the only thing you want to know at 3am.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read niche pack {path.name}: {exc}") from exc
    try:
        return PackConfig.from_json(raw)
    except PydanticValidationError as exc:
        raise ConfigError(f"invalid niche pack {path.name}: {exc}") from exc


def load_builtin_packs(directory: Path | None = None) -> list[PackConfig]:
    """Load every bundled pack, sorted by category for deterministic ordering."""
    directory = directory or BUILTIN_DIR
    if not directory.is_dir():
        return []
    packs = [load_pack_file(p) for p in sorted(directory.glob("*.json"))]
    seen: set[str] = set()
    for pack in packs:
        if pack.category in seen:
            raise ConfigError(f"duplicate builtin pack category: {pack.category}")
        seen.add(pack.category)
    return packs


class PackRegistry:
    """In-memory cache of validated packs.

    Packs change about as often as a deploy, and every listing touches one, so
    they are read into memory and refreshed explicitly rather than fetched per
    interaction.
    """

    def __init__(self) -> None:
        self._packs: dict[str, PackConfig] = {}

    # --- reads ------------------------------------------------------------
    def get(self, category: str) -> PackConfig:
        try:
            return self._packs[category]
        except KeyError:
            raise PackNotFoundError(f"no enabled niche pack for category {category!r}") from None

    def try_get(self, category: str) -> PackConfig | None:
        return self._packs.get(category)

    def categories(self) -> list[str]:
        return sorted(self._packs)

    def all(self) -> list[PackConfig]:
        return [self._packs[c] for c in self.categories()]

    def __contains__(self, category: object) -> bool:
        return category in self._packs

    def __len__(self) -> int:
        return len(self._packs)

    # --- writes -----------------------------------------------------------
    def put(self, pack: PackConfig) -> None:
        """Install a pack into the cache. Used by tests and by ``refresh()``."""
        self._packs[pack.category] = pack

    def put_many(self, packs: Iterable[PackConfig]) -> None:
        for pack in packs:
            self.put(pack)

    def clear(self) -> None:
        self._packs.clear()

    # --- database -------------------------------------------------------
    async def refresh(self, session: AsyncSession) -> int:
        """Reload every enabled pack from the database.

        A pack that no longer parses is skipped with a loud log rather than
        taking the process down: one broken category must not stop the other
        nine from matching.
        """
        rows = (
            (await session.execute(select(NichePack).where(NichePack.enabled.is_(True))))
            .scalars()
            .all()
        )

        loaded: dict[str, PackConfig] = {}
        for row in rows:
            try:
                loaded[row.category] = PackConfig.from_json(row.schema)
            except PydanticValidationError as exc:
                log.error(
                    "packs.invalid_pack_skipped",
                    category=row.category,
                    version=row.version,
                    error=str(exc),
                )
        self._packs = loaded
        log.info("packs.refreshed", count=len(loaded), categories=sorted(loaded))
        return len(loaded)

    async def sync_builtin(
        self, session: AsyncSession, *, directory: Path | None = None, overwrite: bool = False
    ) -> list[str]:
        """Seed bundled packs into the database.

        Idempotent. Without ``overwrite`` an existing row is left alone, so an
        operator's hand-tuned weights survive the next deploy.
        """
        packs = load_builtin_packs(directory)
        if not packs:
            return []

        written: list[str] = []
        for pack in packs:
            values = {
                "category": pack.category,
                "display_name": pack.display_name,
                "version": pack.version,
                "schema": pack.to_json(),
                "enabled": True,
            }
            stmt = pg_insert(NichePack).values(**values)
            if overwrite:
                stmt = stmt.on_conflict_do_update(
                    index_elements=[NichePack.category],
                    set_={
                        "display_name": stmt.excluded.display_name,
                        "version": stmt.excluded.version,
                        "schema": stmt.excluded.schema,
                    },
                )
            else:
                stmt = stmt.on_conflict_do_nothing(index_elements=[NichePack.category])
            # RETURNING rather than rowcount -- see the note in
            # whmatch.outbox.repository.enqueue.
            result = await session.execute(stmt.returning(NichePack.category))
            if result.scalar_one_or_none() is not None:
                written.append(pack.category)

        log.info("packs.builtin_synced", written=written, overwrite=overwrite)
        return written

    async def upsert(self, session: AsyncSession, pack: PackConfig) -> None:
        """Install or replace a single pack. Validation already happened."""
        stmt = (
            pg_insert(NichePack)
            .values(
                category=pack.category,
                display_name=pack.display_name,
                version=pack.version,
                schema=pack.to_json(),
                enabled=True,
            )
            .on_conflict_do_update(
                index_elements=[NichePack.category],
                set_={
                    "display_name": pack.display_name,
                    "version": pack.version,
                    "schema": pack.to_json(),
                    "enabled": True,
                },
            )
        )
        await session.execute(stmt)
        self.put(pack)
