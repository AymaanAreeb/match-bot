"""The DM -> private thread -> channel ping fallback chain.

Discord objects are faked rather than mocked wholesale, because the behaviour
under test *is* the exception handling: which `discord` error means "try the
next rung", which means "give up", and which means "retry later".
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

import discord
from whmatch.bot.delivery import DM_CLOSED_CODE, DiscordDeliverer
from whmatch.config import Settings
from whmatch.enums import DeliveryChannel
from whmatch.models import GuildConfig, OutboxMessage
from whmatch.outbox.relay import PermanentDeliveryError, RetryableDeliveryError

pytestmark = pytest.mark.discord


def http_error(status: int, code: int = 0) -> discord.HTTPException:
    response = type("Response", (), {"status": status, "reason": "test"})()
    return discord.HTTPException(response, {"code": code, "message": "test"})


def forbidden(code: int = DM_CLOSED_CODE) -> discord.Forbidden:
    response = type("Response", (), {"status": 403, "reason": "Forbidden"})()
    return discord.Forbidden(response, {"code": code, "message": "test"})


class FakeUser:
    def __init__(self, user_id: int = 1, *, dm_error: Exception | None = None) -> None:
        self.id = user_id
        self.name = "tester"
        self.mention = f"<@{user_id}>"
        self._dm_error = dm_error
        self.dms: list[dict[str, Any]] = []

    async def send(self, **kwargs: Any) -> None:
        if self._dm_error is not None:
            raise self._dm_error
        self.dms.append(kwargs)


class FakeThread:
    def __init__(self) -> None:
        self.added: list[FakeUser] = []
        self.messages: list[dict[str, Any]] = []

    async def add_user(self, user: FakeUser) -> None:
        self.added.append(user)

    async def send(self, **kwargs: Any) -> None:
        self.messages.append(kwargs)


class FakePermissions:
    def __init__(self, send_messages: bool = True) -> None:
        self.send_messages = send_messages


class FakeChannel:
    def __init__(
        self,
        *,
        thread_error: Exception | None = None,
        send_error: Exception | None = None,
        can_send: bool = True,
    ) -> None:
        self.id = 555
        self.thread_error = thread_error
        self.send_error = send_error
        self.can_send = can_send
        self.thread: FakeThread | None = None
        self.messages: list[dict[str, Any]] = []

    def permissions_for(self, _member: object) -> FakePermissions:
        return FakePermissions(self.can_send)

    async def create_thread(self, **_kwargs: Any) -> FakeThread:
        if self.thread_error is not None:
            raise self.thread_error
        self.thread = FakeThread()
        return self.thread

    async def send(self, **kwargs: Any) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.messages.append(kwargs)


class FakeGuild:
    def __init__(self, channel: FakeChannel | None) -> None:
        self.id = 42
        self._channel = channel
        self.me = object()
        self.system_channel = None
        self.text_channels: list[FakeChannel] = [channel] if channel else []

    def get_channel(self, _channel_id: int) -> FakeChannel | None:
        return self._channel


class FakeBot:
    def __init__(self, user: FakeUser, guild: FakeGuild | None) -> None:
        self._user = user
        self._guild = guild

    def get_user(self, _user_id: int) -> FakeUser:
        return self._user

    async def fetch_user(self, _user_id: int) -> FakeUser:
        return self._user

    def get_guild(self, _guild_id: int) -> FakeGuild | None:
        return self._guild


def message(kind: str = "match_found") -> OutboxMessage:
    return OutboxMessage(
        id=1,
        idempotency_key="k",
        guild_id=42,
        recipient_user_id=1,
        match_event_id=7,
        kind=kind,
        payload={
            "your_listing": {"name": "Charizard VMAX", "side": "have", "price": 240.0},
            "their_listing": {"name": "Charizard VMAX", "side": "want", "price": 250.0},
            "counterparty_user_id": 2,
            "score": 0.97,
            "scam_warning": "Never share your password.",
        },
        created_at=dt.datetime.now(dt.UTC),
    )


def deliverer(bot: FakeBot, settings: Settings) -> DiscordDeliverer:
    return DiscordDeliverer(bot=bot, settings=settings)  # type: ignore[arg-type]


class TestFallbackChain:
    async def test_a_dm_is_the_first_choice(self, settings: Settings) -> None:
        user = FakeUser()
        bot = FakeBot(user, FakeGuild(FakeChannel()))
        assert await deliverer(bot, settings).deliver(message(), None) is DeliveryChannel.DM
        assert len(user.dms) == 1
        assert user.dms[0]["embed"].title == "It's a match"

    async def test_closed_dms_fall_back_to_a_private_thread(self, settings: Settings) -> None:
        user = FakeUser(dm_error=forbidden())
        channel = FakeChannel()
        bot = FakeBot(user, FakeGuild(channel))
        config = GuildConfig(
            guild_id=42, notify_fallback=DeliveryChannel.THREAD, fallback_channel_id=555
        )

        result = await deliverer(bot, settings).deliver(message(), config)
        assert result is DeliveryChannel.THREAD
        assert channel.thread is not None
        assert channel.thread.added == [user]
        assert channel.thread.messages

    async def test_a_failed_thread_falls_back_to_a_channel_ping(self, settings: Settings) -> None:
        user = FakeUser(dm_error=forbidden())
        channel = FakeChannel(thread_error=forbidden(code=50013))
        bot = FakeBot(user, FakeGuild(channel))
        config = GuildConfig(
            guild_id=42, notify_fallback=DeliveryChannel.THREAD, fallback_channel_id=555
        )

        result = await deliverer(bot, settings).deliver(message(), config)
        assert result is DeliveryChannel.CHANNEL
        assert channel.messages

    async def test_the_channel_rung_does_not_leak_the_listing(self, settings: Settings) -> None:
        """Falling back must not turn a private notification into a public one."""
        user = FakeUser(dm_error=forbidden())
        channel = FakeChannel()
        bot = FakeBot(user, FakeGuild(channel))
        config = GuildConfig(
            guild_id=42, notify_fallback=DeliveryChannel.CHANNEL, fallback_channel_id=555
        )

        await deliverer(bot, settings).deliver(message(), config)
        posted = channel.messages[0]
        # No embed, no item name, no price -- only a nudge and how to fix it.
        assert "embed" not in posted
        assert "Charizard" not in posted["content"]
        assert "240" not in posted["content"]
        assert "Enable direct messages" in posted["content"]

    async def test_the_channel_ping_only_mentions_the_recipient(self, settings: Settings) -> None:
        user = FakeUser(dm_error=forbidden())
        channel = FakeChannel()
        bot = FakeBot(user, FakeGuild(channel))
        config = GuildConfig(
            guild_id=42, notify_fallback=DeliveryChannel.CHANNEL, fallback_channel_id=555
        )

        await deliverer(bot, settings).deliver(message(), config)
        mentions = channel.messages[0]["allowed_mentions"]
        assert mentions.everyone is False
        assert mentions.roles is False

    async def test_a_guild_can_disable_fallbacks_entirely(self, settings: Settings) -> None:
        user = FakeUser(dm_error=forbidden())
        bot = FakeBot(user, FakeGuild(FakeChannel()))
        config = GuildConfig(guild_id=42, notify_fallback=DeliveryChannel.NONE)

        with pytest.raises(PermanentDeliveryError, match="disabled fallbacks"):
            await deliverer(bot, settings).deliver(message(), config)

    async def test_no_usable_channel_is_permanent(self, settings: Settings) -> None:
        user = FakeUser(dm_error=forbidden())
        bot = FakeBot(user, FakeGuild(None))
        config = GuildConfig(
            guild_id=42, notify_fallback=DeliveryChannel.THREAD, fallback_channel_id=None
        )

        with pytest.raises(PermanentDeliveryError):
            await deliverer(bot, settings).deliver(message(), config)

    async def test_a_channel_we_cannot_post_in_is_skipped(self, settings: Settings) -> None:
        user = FakeUser(dm_error=forbidden())
        forbidden_channel = FakeChannel(can_send=False)
        bot = FakeBot(user, FakeGuild(forbidden_channel))
        config = GuildConfig(
            guild_id=42, notify_fallback=DeliveryChannel.CHANNEL, fallback_channel_id=555
        )

        with pytest.raises(PermanentDeliveryError, match="no usable fallback"):
            await deliverer(bot, settings).deliver(message(), config)
        assert forbidden_channel.messages == []

    async def test_an_unavailable_guild_is_permanent(self, settings: Settings) -> None:
        user = FakeUser(dm_error=forbidden())
        bot = FakeBot(user, None)
        with pytest.raises(PermanentDeliveryError, match="unavailable"):
            await deliverer(bot, settings).deliver(message(), None)


class TestErrorMapping:
    async def test_rate_limits_are_retryable_and_carry_retry_after(
        self, settings: Settings
    ) -> None:
        error = http_error(429)
        error.retry_after = 12.5  # type: ignore[attr-defined]
        bot = FakeBot(FakeUser(dm_error=error), FakeGuild(FakeChannel()))

        with pytest.raises(RetryableDeliveryError) as exc:
            await deliverer(bot, settings).deliver(message(), None)
        assert exc.value.status == 429
        assert exc.value.retry_after == 12.5

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    async def test_server_errors_are_retryable(self, settings: Settings, status: int) -> None:
        bot = FakeBot(FakeUser(dm_error=http_error(status)), FakeGuild(FakeChannel()))
        with pytest.raises(RetryableDeliveryError):
            await deliverer(bot, settings).deliver(message(), None)

    async def test_a_missing_user_is_permanent(self, settings: Settings) -> None:
        bot = FakeBot(FakeUser(dm_error=http_error(404)), FakeGuild(FakeChannel()))
        with pytest.raises(PermanentDeliveryError):
            await deliverer(bot, settings).deliver(message(), None)


class TestRendering:
    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            ("match_found", "It's a match"),
            ("match_confirm", "Possible match — can you confirm?"),
            ("trade_confirm_request", "Did that trade happen?"),
        ],
    )
    async def test_each_kind_renders_its_own_embed(
        self, settings: Settings, kind: str, expected: str
    ) -> None:
        user = FakeUser()
        bot = FakeBot(user, FakeGuild(FakeChannel()))
        await deliverer(bot, settings).deliver(message(kind), None)
        assert user.dms[0]["embed"].title == expected

    async def test_the_no_escrow_disclaimer_is_always_present(self, settings: Settings) -> None:
        user = FakeUser()
        bot = FakeBot(user, FakeGuild(FakeChannel()))
        await deliverer(bot, settings).deliver(message(), None)
        embed = user.dms[0]["embed"]
        assert any("No escrow" in (field.name or "") for field in embed.fields)

    async def test_the_pack_scam_warning_reaches_the_footer(self, settings: Settings) -> None:
        user = FakeUser()
        bot = FakeBot(user, FakeGuild(FakeChannel()))
        await deliverer(bot, settings).deliver(message(), None)
        assert "password" in (user.dms[0]["embed"].footer.text or "")

    async def test_a_match_carries_actionable_buttons(self, settings: Settings) -> None:
        user = FakeUser()
        bot = FakeBot(user, FakeGuild(FakeChannel()))
        await deliverer(bot, settings).deliver(message(), None)
        view = user.dms[0]["view"]
        assert view is not None
        custom_ids = [item.custom_id for item in view.children]
        assert any(cid.startswith("whm:trade:") for cid in custom_ids)
        assert any(cid.startswith("whm:report:") for cid in custom_ids)

    async def test_buttons_encode_the_match_so_they_survive_a_restart(
        self, settings: Settings
    ) -> None:
        # Persistent components have no in-memory state to fall back on.
        user = FakeUser()
        bot = FakeBot(user, FakeGuild(FakeChannel()))
        await deliverer(bot, settings).deliver(message(), None)
        view = user.dms[0]["view"]
        assert all(str(7) in item.custom_id for item in view.children)
