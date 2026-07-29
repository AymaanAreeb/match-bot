"""Turning an outbox row into a message a human sees.

The fallback chain is DM -> private thread -> channel ping. A DM is the right
place for a match: it is private, it survives the channel scrolling away, and
it does not tell the rest of the server what you are buying. But a large share
of users have DMs from server members closed, and Discord answers that with
``403 Cannot send messages to this user`` -- which is also one of the responses
that counts against the Cloudflare invalid-request budget. So each 403 is
recorded and the next rung is tried.

The channel rung deliberately posts almost nothing: a mention and "you have a
match, open your DMs". Falling back must not turn a private notification into a
public one.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import discord

from ..config import Settings
from ..enums import DeliveryChannel
from ..logging_config import get_logger
from ..models import GuildConfig, OutboxMessage
from ..outbox.relay import PermanentDeliveryError, RetryableDeliveryError
from ..outbox.repository import OutboxKind
from ..services.reputation import ReputationService
from . import embeds, views

log = get_logger(__name__)

#: Discord's own wording for "this user does not accept DMs from you".
DM_CLOSED_CODE = 50007
#: Cannot start a private thread / missing access.
MISSING_ACCESS_CODES = frozenset({50001, 50013, 160002})


class DiscordDeliverer:
    """Renders and sends outbox messages, walking the fallback chain."""

    def __init__(
        self,
        *,
        bot: discord.Client,
        settings: Settings,
        reputation: ReputationService | None = None,
    ) -> None:
        self._bot = bot
        self._settings = settings
        self._reputation = reputation

    # --- rendering --------------------------------------------------------
    async def _render(self, message: OutboxMessage) -> tuple[discord.Embed, discord.ui.View | None]:
        payload: dict[str, Any] = dict(message.payload or {})
        kind = message.kind
        event_id = message.match_event_id

        if kind == OutboxKind.MATCH_FOUND.value:
            trades = 0
            if self._reputation is not None and payload.get("counterparty_user_id"):
                trades = await self._reputation.trade_count(
                    guild_id=message.guild_id,
                    user_id=int(payload["counterparty_user_id"]),
                )
            embed = embeds.match_embed(
                payload, self._settings, counterparty_trades=trades, possible=False
            )
            return embed, views.match_found_view(event_id) if event_id else None

        if kind == OutboxKind.MATCH_CONFIRM.value:
            embed = embeds.match_embed(payload, self._settings, possible=True)
            return embed, views.match_confirm_view(event_id) if event_id else None

        if kind == OutboxKind.TRADE_CONFIRM_REQUEST.value:
            return (
                embeds.trade_request_embed(payload),
                views.trade_verdict_view(event_id) if event_id else None,
            )

        if kind == OutboxKind.TRADE_CONFIRM_RESULT.value:
            return embeds.trade_result_embed(payload), None

        if kind == OutboxKind.MODERATION_NOTICE.value:
            return embeds.moderation_embed(payload), None

        return (
            discord.Embed(
                title="Notification",
                description=str(payload.get("message", "You have an update.")),
                colour=embeds.INFO_COLOUR,
                timestamp=dt.datetime.now(dt.UTC),
            ),
            None,
        )

    # --- delivery ---------------------------------------------------------
    async def deliver(
        self, message: OutboxMessage, guild_config: GuildConfig | None
    ) -> DeliveryChannel:
        embed, view = await self._render(message)
        user = await self._fetch_user(message.recipient_user_id)

        try:
            await user.send(embed=embed, view=view)
            return DeliveryChannel.DM
        except discord.Forbidden as exc:
            if exc.code not in (DM_CLOSED_CODE, 0) and exc.status != 403:
                raise PermanentDeliveryError(str(exc), status=exc.status) from exc
            log.info(
                "delivery.dm_blocked",
                outbox_id=message.id,
                recipient=message.recipient_user_id,
            )
        except discord.HTTPException as exc:
            raise self._http_to_delivery_error(exc) from exc

        fallback = guild_config.notify_fallback if guild_config else DeliveryChannel.THREAD
        if fallback is DeliveryChannel.NONE:
            raise PermanentDeliveryError(
                "recipient has DMs closed and this guild disabled fallbacks", status=403
            )

        guild = self._bot.get_guild(message.guild_id)
        if guild is None:
            raise PermanentDeliveryError(f"guild {message.guild_id} is unavailable")

        channel = self._resolve_fallback_channel(guild, guild_config)
        if channel is None:
            raise PermanentDeliveryError(
                "no usable fallback channel is configured for this guild", status=403
            )

        if fallback is DeliveryChannel.THREAD:
            try:
                return await self._deliver_via_thread(channel, user, embed, view)
            except (discord.Forbidden, discord.HTTPException) as exc:
                # A guild that cannot host private threads still gets the ping.
                log.info(
                    "delivery.thread_failed",
                    outbox_id=message.id,
                    error=str(exc),
                    code=getattr(exc, "code", None),
                )

        return await self._deliver_via_channel(channel, user)

    async def _fetch_user(self, user_id: int) -> discord.User:
        user = self._bot.get_user(user_id)
        if user is not None:
            return user
        try:
            return await self._bot.fetch_user(user_id)
        except discord.NotFound as exc:
            raise PermanentDeliveryError(f"user {user_id} no longer exists", status=404) from exc
        except discord.HTTPException as exc:
            raise self._http_to_delivery_error(exc) from exc

    @staticmethod
    def _can_send(channel: object, me: object) -> bool:
        """Can the bot post here?

        Asked as a capability question rather than ``isinstance(TextChannel)``:
        several channel types accept messages, and the permission check is the
        thing that actually decides. If permissions cannot be read, the send
        attempt itself is the answer -- and its failure is already handled.
        """
        if channel is None or not hasattr(channel, "send"):
            return False
        permissions_for = getattr(channel, "permissions_for", None)
        if permissions_for is None or me is None:
            return True
        try:
            return bool(permissions_for(me).send_messages)
        except Exception:  # noqa: BLE001 - an unreadable permission set is not fatal
            return True

    def _resolve_fallback_channel(
        self, guild: discord.Guild, guild_config: GuildConfig | None
    ) -> Any | None:
        me = getattr(guild, "me", None)

        if guild_config is not None and guild_config.fallback_channel_id:
            configured = guild.get_channel(guild_config.fallback_channel_id)
            if self._can_send(configured, me):
                return configured

        system = getattr(guild, "system_channel", None)
        if self._can_send(system, me):
            return system

        for channel in getattr(guild, "text_channels", ()):
            if self._can_send(channel, me):
                return channel
        return None

    async def _deliver_via_thread(
        self,
        channel: discord.TextChannel,
        user: discord.User,
        embed: discord.Embed,
        view: discord.ui.View | None,
    ) -> DeliveryChannel:
        thread = await channel.create_thread(
            name=f"match-{user.name}"[:100],
            type=discord.ChannelType.private_thread,
            invitable=False,
            auto_archive_duration=1440,
            reason="whmatch: recipient has DMs closed",
        )
        await thread.add_user(user)
        await thread.send(content=user.mention, embed=embed, view=view)
        return DeliveryChannel.THREAD

    async def _deliver_via_channel(
        self, channel: discord.TextChannel, user: discord.User
    ) -> DeliveryChannel:
        try:
            await channel.send(
                content=(
                    f"{user.mention} you have a match waiting, but I can't DM you. "
                    "Enable direct messages from server members and I'll resend it, "
                    "or check `/mylistings`."
                ),
                allowed_mentions=discord.AllowedMentions(users=[user], everyone=False, roles=False),
            )
        except discord.Forbidden as exc:
            raise PermanentDeliveryError(
                f"cannot post in fallback channel: {exc}", status=exc.status
            ) from exc
        except discord.HTTPException as exc:
            raise self._http_to_delivery_error(exc) from exc
        return DeliveryChannel.CHANNEL

    @staticmethod
    def _http_to_delivery_error(exc: discord.HTTPException) -> Exception:
        """Map a Discord HTTP failure onto the relay's retry semantics.

        429s carry ``retry_after``; discord.py normally sleeps through them
        itself, but when one reaches here it is authoritative and is passed
        straight to the relay rather than being overwritten by our own curve.
        """
        status = exc.status
        if status == 429:
            retry_after = getattr(exc, "retry_after", None)
            return RetryableDeliveryError(
                f"rate limited: {exc}", status=429, retry_after=retry_after
            )
        if status in (500, 502, 503, 504):
            return RetryableDeliveryError(f"discord server error: {exc}", status=status)
        if status == 404:
            return PermanentDeliveryError(f"target no longer exists: {exc}", status=404)
        if status == 403 and exc.code in MISSING_ACCESS_CODES:
            return PermanentDeliveryError(f"missing access: {exc}", status=403)
        return RetryableDeliveryError(f"http {status}: {exc}", status=status)
