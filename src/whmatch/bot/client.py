"""The bot: intents, dependency wiring, command sync, lifecycle.

Intents are ``none()`` plus ``guilds``. ``MESSAGE_CONTENT``, ``GUILD_MEMBERS``
and ``GUILD_PRESENCES`` are privileged and none of them are needed: slash
commands hand over typed options directly, which is both the recommended
pattern and far less data to be trusted with.
"""

from __future__ import annotations

from discord.ext import commands

import discord

from ..config import Settings
from ..db import Database
from ..errors import WhMatchError
from ..logging_config import bind_correlation_id, get_logger
from ..matching.engine import MatchEngine
from ..matching.llm import LLMNormalizer
from ..matching.normalize import Normalizer, RuleNormalizer
from ..metrics import ERRORS, INTERACTION_LATENCY, INTERACTIONS
from ..outbox.relay import OutboxRelay
from ..packs.registry import PackRegistry
from ..premium import PremiumGate
from ..services.analytics import AnalyticsService
from ..services.guilds import GuildConfigService
from ..services.listings import ListingService
from ..services.matches import MatchInteractionService
from ..services.moderation import ModerationService
from ..services.normalization_cache import DatabaseNormalizationCache
from ..services.privacy import PrivacyService
from ..services.ratelimit import AbuseGuard
from ..services.reputation import ReputationService
from ..tasks import MetricsServer, build_retention_task
from .delivery import DiscordDeliverer
from .views import MatchConfirmButton, ReportButton, TradeVerdictButton

log = get_logger(__name__)

COGS = (
    "whmatch.bot.cogs.listings",
    "whmatch.bot.cogs.trade",
    "whmatch.bot.cogs.admin",
    "whmatch.bot.cogs.privacy",
)


def _build_normalizer(settings: Settings, database: Database) -> Normalizer:
    rules = RuleNormalizer()
    if not settings.llm_normalization_enabled:
        return rules
    return LLMNormalizer(
        settings,
        rules=rules,
        cache=DatabaseNormalizationCache(database, settings.llm_model),
    )


class WhMatchBot(commands.Bot):
    """Holds the service graph and drives the lifecycle."""

    def __init__(self, *, settings: Settings, database: Database) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False),
            max_messages=None,
        )

        self.settings = settings
        self.database = database
        self.packs = PackRegistry()
        self.premium = PremiumGate(settings)

        self.guilds_config = GuildConfigService()
        self.analytics = AnalyticsService()
        self.guard = AbuseGuard(settings)
        self.reputation = ReputationService(database=database, analytics=self.analytics)
        self.moderation = ModerationService(database=database)
        self.privacy = PrivacyService(database=database, settings=settings)
        self.matches = MatchInteractionService(database=database, packs=self.packs)
        self.listings = ListingService(
            database=database,
            settings=settings,
            engine=MatchEngine(settings),
            guard=self.guard,
            guilds=self.guilds_config,
            analytics=self.analytics,
            normalizer=_build_normalizer(settings, database),
        )

        self.relay = OutboxRelay(
            database=database,
            settings=settings,
            deliverer=DiscordDeliverer(bot=self, settings=settings, reputation=self.reputation),
        )
        self.metrics_server = MetricsServer(settings=settings, database=database)
        self.retention_task = build_retention_task(
            privacy=self.privacy, listings=self.listings, settings=settings
        )

    # --- lifecycle --------------------------------------------------------
    async def setup_hook(self) -> None:
        await self.database.verify_extensions()

        async with self.database.transaction() as session:
            await self.packs.sync_builtin(session)
        async with self.database.session() as session:
            await self.packs.refresh(session)
        if not self.packs:
            log.warning(
                "packs.none_loaded",
                hint="run `alembic upgrade head` and `python -m whmatch.seed --packs`",
            )

        # Persistent components: match DMs outlive any in-memory view registry.
        for item in (TradeVerdictButton, MatchConfirmButton, ReportButton):
            self.add_dynamic_items(item)

        for cog in COGS:
            await self.load_extension(cog)

        await self._sync_commands()

        self.tree.on_error = self._on_app_command_error  # type: ignore[method-assign]
        await self.metrics_server.start()
        self.relay.start()
        self.retention_task.start()

    async def _sync_commands(self) -> None:
        """Sync the command tree.

        Global commands can take up to an hour to propagate, so development
        targets a single guild where the sync is immediate.
        """
        if self.settings.dev_guild_id:
            guild = discord.Object(id=self.settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info(
                "commands.synced",
                scope="guild",
                guild_id=self.settings.dev_guild_id,
                count=len(synced),
            )
            return
        synced = await self.tree.sync()
        log.info(
            "commands.synced",
            scope="global",
            count=len(synced),
            note="global commands can take up to an hour to appear",
        )

    async def on_ready(self) -> None:
        log.info(
            "bot.ready",
            user=str(self.user),
            guilds=len(self.guilds),
            packs=self.packs.categories(),
        )
        await self.change_presence(
            activity=discord.Activity(type=discord.ActivityType.listening, name="/have and /want")
        )

    async def close(self) -> None:
        log.info("bot.shutting_down")
        await self.relay.stop()
        await self.retention_task.stop()
        await self.metrics_server.stop()
        await super().close()
        await self.database.dispose()

    # --- interaction plumbing --------------------------------------------
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        # One correlation id per interaction, so the handler, the matcher and
        # the outbox rows it stages all share a trace key in the logs.
        bind_correlation_id()
        INTERACTIONS.inc(command=_command_name(interaction), outcome="received")

    async def _on_app_command_error(
        self, interaction: discord.Interaction, error: Exception
    ) -> None:
        original = getattr(error, "original", error)
        name = _command_name(interaction)

        if isinstance(original, WhMatchError):
            INTERACTIONS.inc(command=name, outcome="rejected")
            log.info(
                "command.rejected",
                command=name,
                error_type=type(original).__name__,
                detail=str(original),
            )
            await _respond(interaction, original.user_message)
            return

        INTERACTIONS.inc(command=name, outcome="error")
        ERRORS.inc(component="command", type=type(original).__name__)
        log.exception("command.failed", command=name, error=str(original))
        await _respond(
            interaction,
            "Something went wrong on my side. It's been logged — please try again.",
        )

    def observe_latency(self, command: str, seconds: float) -> None:
        INTERACTION_LATENCY.observe(seconds, command=command)


def _command_name(interaction: discord.Interaction) -> str:
    command = interaction.command
    return getattr(command, "qualified_name", None) or "unknown"


async def _respond(interaction: discord.Interaction, message: str) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:  # pragma: no cover - the interaction expired
        log.warning("command.response_failed", command=_command_name(interaction))


def build_bot(settings: Settings, database: Database | None = None) -> WhMatchBot:
    return WhMatchBot(settings=settings, database=database or Database(settings))
