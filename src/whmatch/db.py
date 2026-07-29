"""Async engine and session plumbing.

Two rules this module exists to enforce:

* **Parameterised queries only.** Every statement here and downstream binds
  values through SQLAlchemy/psycopg placeholders. Per the OWASP SQL Injection
  Prevention Cheat Sheet, "SQL Injection is best prevented through the use of
  parameterized queries" -- there is no string concatenation of user input
  anywhere in this codebase, including in the pg_trgm blocking query.
* **Bounded work.** A per-session ``statement_timeout`` keeps a pathological
  trigram scan from pinning a connection forever.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import Pool

from .config import Settings
from .logging_config import get_logger
from .metrics import DB_POOL_IN_USE

log = get_logger(__name__)


def ensure_compatible_event_loop_policy() -> None:
    """Select an event loop psycopg's async driver can actually use.

    Python on Windows defaults to ``ProactorEventLoop``, and psycopg refuses to
    run in async mode on it -- every connection attempt raises
    ``InterfaceError`` before a single query is sent. The failure is at connect
    time, so it takes out the whole process rather than one code path.

    Call once, before any event loop is created. A no-op everywhere but Windows.
    """
    if sys.platform != "win32":
        return
    policy = asyncio.get_event_loop_policy()
    if isinstance(policy, asyncio.WindowsSelectorEventLoopPolicy):
        return
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    log.debug("asyncio.policy_set", policy="WindowsSelectorEventLoopPolicy")


def create_engine(settings: Settings) -> AsyncEngine:
    """Build the async engine.

    ``pool_pre_ping`` matters more than usual here: the bot holds idle
    connections across long quiet periods, and a managed Postgres will have
    reaped them by the time the next listing lands.
    """
    engine = create_async_engine(
        settings.dsn,
        echo=settings.db_echo,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args={
            "options": f"-c statement_timeout={settings.db_statement_timeout_ms}",
        }
        if settings.dsn.startswith("postgresql")
        else {},
    )
    _instrument_pool(engine)
    return engine


def _instrument_pool(engine: AsyncEngine) -> None:
    """Track checked-out connections -- the saturation golden signal."""
    pool: Pool = engine.sync_engine.pool

    @event.listens_for(pool, "checkout")
    def _on_checkout(*_: Any) -> None:
        DB_POOL_IN_USE.inc()

    @event.listens_for(pool, "checkin")
    def _on_checkin(*_: Any) -> None:
        DB_POOL_IN_USE.dec()


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


class Database:
    """Owns the engine and hands out sessions."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.engine: AsyncEngine = create_engine(settings)
        self.session_factory = create_session_factory(self.engine)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """A session with no implicit transaction management.

        Use for reads, or when the caller drives its own ``begin()``.
        """
        async with self.session_factory() as session:
            yield session

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        """A session wrapped in one transaction: commit on success, rollback on error.

        This is the unit the transactional outbox depends on. A match row and
        its notification rows are written inside a single ``transaction()``
        block, so they commit together or not at all.
        """
        async with self.session_factory() as session, session.begin():
            yield session

    async def healthcheck(self) -> bool:
        try:
            async with self.session() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception as exc:  # noqa: BLE001 - health probes must not raise
            log.warning("db.healthcheck_failed", error=str(exc))
            return False

    async def verify_extensions(self) -> None:
        """Fail fast if pg_trgm is missing -- blocking silently degrades without it."""
        async with self.session() as session:
            result = await session.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = :name"), {"name": "pg_trgm"}
            )
            if result.scalar() is None:
                raise RuntimeError(
                    "the pg_trgm extension is not installed; run `alembic upgrade head`"
                )

    async def dispose(self) -> None:
        await self.engine.dispose()
