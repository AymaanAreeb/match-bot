"""Seeding: install niche packs, and load rights-cleared historical listings.

Cold start is the thing that actually kills a marketplace, and the standard
answer is to do things that don't scale: seed the scarce side by hand until one
community reaches self-sustaining density, then expand. This script is the
mechanical half of that.

**On provenance.** The listing seeder only loads a file the operator supplies.
It deliberately has no scraper. Post-*hiQ* the CFAA is a weaker barrier to
scraping public pages than it once was, but the case turned on breach of
contract -- a site's terms of use can create liability even where the CFAA does
not reach -- so "publicly visible" is not "cleared to use". Every seed record
must carry a ``source`` and the operator must have permission for it.

Usage::

    python -m whmatch.seed --packs
    python -m whmatch.seed --listings seed/my-community.json --guild 123 --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings, get_settings
from .db import Database, ensure_compatible_event_loop_policy
from .enums import Side
from .errors import ConfigError
from .logging_config import configure_logging, get_logger
from .matching.engine import MatchEngine
from .matching.normalize import RuleNormalizer
from .packs.registry import PackRegistry, load_builtin_packs
from .packs.validation import validate_listing
from .services.analytics import AnalyticsService
from .services.guilds import GuildConfigService
from .services.listings import ListingService
from .services.ratelimit import AbuseGuard, SlidingWindowLimiter

log = get_logger(__name__)


@dataclass(slots=True)
class SeedReport:
    accepted: int = 0
    rejected: int = 0
    matches: int = 0
    errors: list[str] | None = None

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []


REQUIRED_KEYS = frozenset({"side", "item", "user_id", "source"})


def load_seed_file(path: Path) -> list[dict[str, Any]]:
    """Read and shape-check a seed file.

    ``source`` is mandatory on every record. It is the operator's own record of
    where the listing came from and that they were entitled to use it; a file
    without it is rejected rather than quietly imported.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        if "listings" not in data:
            # Not defaulting to []: a typo'd key would otherwise seed nothing
            # and report success, which is the worst possible outcome for an
            # operator who thinks they have just populated their market.
            raise ValueError(
                "seed file is an object but has no 'listings' key "
                f"(found: {sorted(k for k in data if not k.startswith('_'))})"
            )
        data = data["listings"]
    if not isinstance(data, list):
        raise ValueError("seed file must be a JSON array, or an object with a 'listings' array")
    if not data:
        raise ValueError("seed file contains no listings")

    for index, record in enumerate(data):
        if not isinstance(record, dict):
            raise ValueError(f"record {index} is not an object")
        missing = REQUIRED_KEYS - set(record)
        if missing:
            raise ValueError(
                f"record {index} is missing {sorted(missing)}. Every seed record needs a "
                "`source` documenting where it came from and that you may use it."
            )
    return data


async def seed_packs(settings: Settings, *, overwrite: bool = False) -> list[str]:
    database = Database(settings)
    try:
        registry = PackRegistry()
        async with database.transaction() as session:
            written = await registry.sync_builtin(session, overwrite=overwrite)
        return written
    finally:
        await database.dispose()


def validate_seed_file(path: Path, *, category: str | None = None) -> SeedReport:
    """Check a seed file without touching the database.

    Deliberately offline: the point of ``--dry-run`` is to tell an operator
    whether their file is usable *before* they stand anything up.
    """
    records = load_seed_file(path)
    report = SeedReport()
    packs = {pack.category: pack for pack in load_builtin_packs()}

    for index, record in enumerate(records):
        pack = packs.get(record.get("category") or category or "")
        if pack is None:
            report.rejected += 1
            report.errors.append(
                f"record {index}: unknown category {record.get('category') or category!r}"
            )
            continue
        try:
            side = Side(str(record["side"]).lower())
            validate_listing(
                pack,
                side=side,
                name=str(record["item"]),
                price=record.get("price"),
                quantity=int(record.get("quantity", 1)),
                notes=record.get("notes"),
                attributes=record.get("attributes"),
            )
            report.accepted += 1
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            report.rejected += 1
            report.errors.append(f"record {index}: {exc}")
    return report


async def seed_listings(
    settings: Settings,
    *,
    path: Path,
    guild_id: int,
    category: str | None = None,
    dry_run: bool = False,
) -> SeedReport:
    if dry_run:
        return validate_seed_file(path, category=category)

    records = load_seed_file(path)
    report = SeedReport()
    database = Database(settings)

    try:
        registry = PackRegistry()
        async with database.transaction() as session:
            await registry.sync_builtin(session)
        async with database.session() as session:
            await registry.refresh(session)

        # Seeding is a bulk operation by the operator, not user traffic: the
        # per-user command rate and account-age gates would reject it, so this
        # path uses a guard with those limits opened up.
        guard = AbuseGuard(
            settings.model_copy(update={"min_account_age_hours": 0}),
            limiter=SlidingWindowLimiter(limit=1_000_000, per_seconds=1.0),
        )
        service = ListingService(
            database=database,
            settings=settings.model_copy(update={"max_active_listings_per_user": 100_000}),
            engine=MatchEngine(settings),
            guard=guard,
            guilds=GuildConfigService(),
            analytics=AnalyticsService(),
            normalizer=RuleNormalizer(),
        )

        for index, record in enumerate(records):
            pack_name = record.get("category") or category
            pack = registry.try_get(pack_name) if pack_name else None
            if pack is None:
                report.rejected += 1
                report.errors.append(f"record {index}: unknown category {pack_name!r}")
                continue

            try:
                side = Side(str(record["side"]).lower())
            except ValueError:
                report.rejected += 1
                report.errors.append(f"record {index}: side must be 'have' or 'want'")
                continue

            try:
                result = await service.create(
                    guild_id=guild_id,
                    channel_id=None,
                    user_id=int(record["user_id"]),
                    side=side,
                    pack=pack,
                    item=str(record["item"]),
                    price=record.get("price"),
                    quantity=int(record.get("quantity", 1)),
                    notes=record.get("notes"),
                    attributes=record.get("attributes"),
                    account_created_at=None,
                    expiry_hours=record.get("expiry_hours"),
                    now=dt.datetime.now(dt.UTC),
                )
                report.accepted += 1
                report.matches += len(result.outcome.matches)
            except Exception as exc:  # noqa: BLE001 - reported, not raised
                report.rejected += 1
                report.errors.append(f"record {index}: {exc}")
    finally:
        await database.dispose()

    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m whmatch.seed",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--packs", action="store_true", help="install the bundled niche packs")
    parser.add_argument(
        "--overwrite-packs",
        action="store_true",
        help="replace existing packs (discards hand-tuned weights)",
    )
    parser.add_argument("--listings", type=Path, help="path to a rights-cleared seed file")
    parser.add_argument("--guild", type=int, help="guild id to seed listings into")
    parser.add_argument("--category", help="category to use when a record omits one")
    parser.add_argument(
        "--dry-run", action="store_true", help="validate the file without writing anything"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    configure_logging(level=settings.log_level, json_output=False)
    ensure_compatible_event_loop_policy()

    if not args.packs and not args.listings:
        build_parser().print_help()
        return 1

    if args.packs or args.overwrite_packs:
        written = asyncio.run(seed_packs(settings, overwrite=args.overwrite_packs))
        print(f"packs installed: {written or 'none (already present)'}")

    if args.listings:
        if args.guild is None:
            print("--listings requires --guild")
            return 2
        try:
            report = asyncio.run(
                seed_listings(
                    settings,
                    path=args.listings,
                    guild_id=args.guild,
                    category=args.category,
                    dry_run=args.dry_run,
                )
            )
        except (ValueError, ConfigError, OSError) as exc:
            # A malformed seed file is operator error, not a crash. Say what is
            # wrong with it rather than printing a stack trace at someone.
            print(f"could not read {args.listings}: {exc}", file=sys.stderr)
            return 2
        mode = "validated" if args.dry_run else "seeded"
        print(
            f"{mode}: {report.accepted} accepted, {report.rejected} rejected, "
            f"{report.matches} matches fired"
        )
        for error in (report.errors or [])[:20]:
            print(f"  - {error}")
        if report.rejected:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
