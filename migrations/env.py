"""Alembic environment.

The DSN comes from the environment, never from ``alembic.ini``. ``--autogenerate``
diffs against :class:`whmatch.models.Base`, and its output is always reviewed by
hand before it is committed -- autogenerate misses server defaults, index
operator classes (``gin_trgm_ops``) and data migrations, all three of which this
schema relies on.
"""

from __future__ import annotations

import asyncio
import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:  # pragma: no cover - path bootstrap
    sys.path.insert(0, str(SRC))

from whmatch.db import ensure_compatible_event_loop_policy  # noqa: E402
from whmatch.models import Base  # noqa: E402

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    url = (
        os.getenv("WHMATCH_DATABASE_URL")
        or os.getenv("DATABASE_URL")
        or config.get_main_option("sqlalchemy.url")
    )
    if not url:
        raise RuntimeError("set DATABASE_URL (or WHMATCH_DATABASE_URL) before running alembic")
    return url


def include_object(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Keep autogenerate away from things it cannot express correctly.

    The pg_trgm and JSONB GIN indexes carry operator classes that autogenerate
    would otherwise propose dropping on every run -- and `alembic check` would
    then fail CI for a schema that is in fact correct.
    """
    return not (type_ == "index" and name and name.startswith("ix_gin_"))


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _database_url()
    connectable = async_engine_from_config(
        configuration, prefix="sqlalchemy.", poolclass=pool.NullPool
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    # psycopg's async driver cannot connect on Windows' default
    # ProactorEventLoop, so `alembic upgrade head` fails there without this.
    ensure_compatible_event_loop_policy()
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
