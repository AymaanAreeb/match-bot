"""Structured logging.

Twelve-Factor XI: logs are an event stream written to stdout; the platform, not
the app, decides where they are routed or archived. Production emits one JSON
object per line so a log aggregator can index fields without regex.

Every log line inside an interaction carries a ``correlation_id`` bound to a
:class:`contextvars.ContextVar`, so the handler, the matcher and the outbox
relay all stamp the same id without threading it through every signature.
"""

from __future__ import annotations

import logging
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import structlog

_correlation_id: ContextVar[str | None] = ContextVar("whmatch_correlation_id", default=None)

#: Keys whose values must never reach the log stream, at any level. Discord
#: tokens and DSNs are obvious; ``name_raw`` is user free-text we have no reason
#: to persist in logs (GDPR 5(1)(c) data minimisation).
_REDACTED_KEYS = frozenset(
    {"token", "discord_token", "database_url", "dsn", "api_key", "anthropic_api_key", "password"}
)


def new_correlation_id() -> str:
    return uuid.uuid4().hex[:16]


def bind_correlation_id(value: str | None = None) -> str:
    """Bind a correlation id to the current context and return it."""
    cid = value or new_correlation_id()
    _correlation_id.set(cid)
    return cid


def get_correlation_id() -> str | None:
    return _correlation_id.get()


@contextmanager
def correlation_scope(value: str | None = None) -> Iterator[str]:
    """Bind a correlation id for the duration of the block, then restore."""
    cid = value or new_correlation_id()
    token = _correlation_id.set(cid)
    try:
        yield cid
    finally:
        _correlation_id.reset(token)


def _add_correlation_id(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    cid = _correlation_id.get()
    if cid is not None:
        event_dict.setdefault("correlation_id", cid)
    return event_dict


def _redact_secrets(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    for key in list(event_dict):
        if key.lower() in _REDACTED_KEYS:
            event_dict[key] = "<redacted>"
    return event_dict


def configure_logging(*, level: str = "INFO", json_output: bool = True) -> None:
    """Configure structlog and route the stdlib logging tree through it.

    Idempotent: calling twice (tests do) reconfigures rather than stacking
    handlers.
    """
    shared: list[structlog.typing.Processor] = [
        structlog.contextvars.merge_contextvars,
        _add_correlation_id,
        # structlog's own processors, not the `structlog.stdlib` ones: the
        # logger factory below is PrintLogger, and `stdlib.add_logger_name`
        # reads `logger.name`, which only a stdlib logger has. The module name
        # is bound in get_logger() instead.
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.UnicodeDecoder(),
        _redact_secrets,
    ]

    renderer: structlog.typing.Processor = (
        structlog.processors.JSONRenderer()
        if json_output
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )

    structlog.configure(
        processors=[
            *shared,
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[level.upper()]
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )

    # Tame the libraries: discord.py's gateway logger is chatty at DEBUG and
    # SQLAlchemy echoes full statements, which would defeat redaction.
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(logging.StreamHandler(sys.stdout))
    root.setLevel(level.upper())
    for noisy, noisy_level in (
        ("discord", logging.WARNING),
        ("discord.gateway", logging.WARNING),
        ("discord.client", logging.WARNING),
        ("sqlalchemy.engine", logging.WARNING),
        ("aiohttp.access", logging.WARNING),
    ):
        logging.getLogger(noisy).setLevel(noisy_level)


def get_logger(name: str | None = None) -> Any:
    """A logger that carries its module name, whatever the backing factory.

    Bound explicitly rather than derived from the logger object, so this works
    with structlog's PrintLogger as well as a stdlib one.
    """
    logger = structlog.get_logger()
    return logger.bind(logger=name) if name else logger
