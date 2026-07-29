"""Background loops: retention sweeping and the metrics/health endpoint."""

from __future__ import annotations

import asyncio
import contextlib

from aiohttp import web

from .config import Settings
from .db import Database
from .logging_config import get_logger
from .metrics import REGISTRY
from .services.listings import ListingService
from .services.privacy import PrivacyService

log = get_logger(__name__)


class PeriodicTask:
    """A cancellable loop that survives its own failures."""

    def __init__(self, name: str, interval: float, coro_factory: object) -> None:
        self.name = name
        self.interval = interval
        self._factory = coro_factory
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> asyncio.Task[None]:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"whmatch-{self.name}")
        return self._task

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        log.info("task.started", task=self.name, interval=self.interval)
        while not self._stop.is_set():
            try:
                await self._factory()  # type: ignore[operator]
            except asyncio.CancelledError:  # pragma: no cover - shutdown path
                raise
            except Exception as exc:
                log.exception("task.iteration_failed", task=self.name, error=str(exc))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
        log.info("task.stopped", task=self.name)


def build_retention_task(
    *, privacy: PrivacyService, listings: ListingService, settings: Settings
) -> PeriodicTask:
    """Expire due listings, hard-delete past the retention window, refresh gauges."""

    async def sweep() -> None:
        await privacy.sweep()
        await listings.refresh_active_gauge()

    return PeriodicTask("retention-sweep", settings.expiry_sweep_seconds, sweep)


class MetricsServer:
    """Exposes ``/metrics``, ``/healthz`` and ``/readyz``.

    ``/healthz`` answers "is the process alive"; ``/readyz`` additionally
    checks the database, so an orchestrator can stop routing to an instance
    that has lost its DB without killing it outright.
    """

    def __init__(self, *, settings: Settings, database: Database) -> None:
        self._settings = settings
        self._db = database
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        if not self._settings.metrics_enabled:
            return
        app = web.Application()
        app.add_routes(
            [
                web.get("/metrics", self._metrics),
                web.get("/healthz", self._healthz),
                web.get("/readyz", self._readyz),
            ]
        )
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._settings.metrics_host, self._settings.metrics_port)
        await site.start()
        log.info(
            "metrics.listening",
            host=self._settings.metrics_host,
            port=self._settings.metrics_port,
        )

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _metrics(self, _request: web.Request) -> web.Response:
        return web.Response(
            text=REGISTRY.render(),
            content_type="text/plain",
            charset="utf-8",
        )

    async def _healthz(self, _request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def _readyz(self, _request: web.Request) -> web.Response:
        healthy = await self._db.healthcheck()
        return web.json_response(
            {"status": "ok" if healthy else "degraded", "database": healthy},
            status=200 if healthy else 503,
        )
