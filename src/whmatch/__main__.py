"""Entry point: ``python -m whmatch`` (or the ``whmatch`` console script)."""

from __future__ import annotations

import asyncio
import contextlib
import signal
import sys

from sqlalchemy.exc import SQLAlchemyError

import discord

from .bot.client import build_bot
from .config import Settings, get_settings
from .db import Database, ensure_compatible_event_loop_policy
from .logging_config import configure_logging, get_logger

log = get_logger(__name__)


#: Exit codes, so a supervisor can tell "wrong config" from "bad day".
EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_AUTH = 3
EXIT_DATABASE = 4
EXIT_INTENTS = 5


async def run(settings: Settings) -> int:
    database = Database(settings)

    # Check the database *before* dialling Discord. Doing it the other way
    # round means logging in, starting a gateway session, and only then
    # discovering the schema is missing -- with a stack trace instead of an
    # answer.
    if not await database.healthcheck():
        _fail(
            "cannot reach the database",
            f"DATABASE_URL points at: {_safe_dsn(settings)}",
            "Is PostgreSQL running, and is the database created?",
        )
        await database.dispose()
        return EXIT_DATABASE

    bot = build_bot(settings, database)

    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()

    def _request_stop(signame: str) -> None:
        log.info("shutdown.signal", signal=signame)
        stopping.set()

    # SIGTERM is how a container orchestrator asks for a clean exit; without
    # this the relay would be killed mid-delivery and its rows would only be
    # released when the connection dropped.
    for signame in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, signame, None)
        if sig is None:
            continue
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop, signame)

    async def _watch() -> None:
        await stopping.wait()
        await bot.close()

    watcher = asyncio.create_task(_watch(), name="whmatch-shutdown-watch")
    status = EXIT_OK
    try:
        await bot.start(settings.discord_token.get_secret_value())
    except asyncio.CancelledError:  # pragma: no cover - shutdown path
        pass
    except discord.LoginFailure:
        # By far the most likely first-run failure, so it gets a real answer
        # rather than a traceback.
        _fail(
            "Discord rejected the bot token",
            "Check DISCORD_TOKEN in your .env. Common causes:",
            "  - the token was reset in the Developer Portal (each reset "
            "invalidates the previous one)",
            "  - the client/application ID was pasted instead of the token",
            "  - a stray quote, space or line break in the value",
            "Get a fresh one: Developer Portal -> your app -> Bot -> Reset Token.",
        )
        status = EXIT_AUTH
    except discord.PrivilegedIntentsRequired:  # pragma: no cover - not requested
        _fail(
            "Discord requires a privileged intent this bot did not expect to need",
            "whmatch requests none of them, so this usually means the intents "
            "were changed in code. Turn them all off in the Developer Portal.",
        )
        status = EXIT_INTENTS
    except (RuntimeError, SQLAlchemyError) as exc:
        # setup_hook runs inside start(); a missing pg_trgm or an unmigrated
        # schema surfaces here.
        _fail(
            "the bot could not finish starting up",
            str(exc),
            "If this mentions pg_trgm or a missing table, run: alembic upgrade head",
        )
        status = EXIT_DATABASE
    finally:
        stopping.set()
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        if not bot.is_closed():
            await bot.close()
    return status


def _fail(headline: str, *details: str) -> None:
    print(f"\n{headline}\n", file=sys.stderr)
    for line in details:
        print(f"  {line}", file=sys.stderr)
    print("", file=sys.stderr)


def _safe_dsn(settings: Settings) -> str:
    """The DSN with any password removed, for an error message."""
    dsn = settings.dsn
    if "@" not in dsn:
        return dsn
    scheme, _, rest = dsn.partition("://")
    credentials, _, host = rest.rpartition("@")
    user = credentials.split(":", 1)[0]
    return f"{scheme}://{user}@{host}" if user else f"{scheme}://{host}"


def main() -> int:
    try:
        settings = get_settings()
    except Exception as exc:  # noqa: BLE001 - config errors must be readable
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    configure_logging(level=settings.log_level, json_output=settings.log_json)
    # Must happen before asyncio.run creates a loop: psycopg cannot connect on
    # Windows' default ProactorEventLoop.
    ensure_compatible_event_loop_policy()
    log.info(
        "bot.starting",
        environment=settings.environment,
        llm_normalization=settings.llm_normalization_enabled,
        premium=settings.premium_enabled,
    )
    try:
        return asyncio.run(run(settings))
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
