"""`/forget-me`, `/my-data` and `/about` -- the user-facing privacy surface."""

from __future__ import annotations

import io
import json
from typing import TYPE_CHECKING

from discord.ext import commands

import discord
from discord import app_commands

from ...logging_config import get_logger
from .. import embeds

if TYPE_CHECKING:  # pragma: no cover
    from ..client import WhMatchBot

log = get_logger(__name__)


class ConfirmErasure(discord.ui.View):
    """Erasure is irreversible, so it takes a second, explicit click."""

    def __init__(self, *, user_id: int, everywhere: bool) -> None:
        super().__init__(timeout=120)
        self.user_id = user_id
        self.everywhere = everywhere
        self.confirmed = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("That prompt isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Delete everything", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        self.confirmed = True
        await interaction.response.defer(ephemeral=True)
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        receipt = await bot.privacy.forget_user(
            guild_id=None if self.everywhere else interaction.guild_id,
            user_id=interaction.user.id,
        )
        scope = "everywhere" if self.everywhere else "in this server"
        await interaction.followup.send(
            f"Done — your data is deleted {scope}.\n"
            f"Removed {receipt.listings} listings, {receipt.match_events} match "
            f"records, {receipt.outbox_messages} pending notifications, "
            f"{receipt.trade_confirmations} trade confirmations and "
            f"{receipt.reputation_rows} reputation records.\n\n"
            "Anonymous daily totals used for server activity reports are kept — "
            "they never contained your user ID.",
            ephemeral=True,
        )
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            content="Cancelled — nothing was deleted.", view=None
        )
        self.stop()


class PrivacyCog(commands.Cog):
    def __init__(self, bot: WhMatchBot) -> None:
        self.bot = bot

    @app_commands.command(
        name="forget-me", description="Permanently delete everything I hold about you."
    )
    @app_commands.describe(
        everywhere="Delete in every server, not just this one",
    )
    async def forget_me(self, interaction: discord.Interaction, everywhere: bool = False) -> None:
        scope = "every server I'm in" if everywhere else "this server"
        view = ConfirmErasure(user_id=interaction.user.id, everywhere=everywhere)
        await interaction.response.send_message(
            f"This permanently deletes your listings, match history, pending "
            f"notifications and trade record in **{scope}**. It cannot be undone, "
            "and your confirmed-trade count goes back to zero.\n\n"
            "Still want to?",
            view=view,
            ephemeral=True,
        )

    @app_commands.command(name="my-data", description="Download everything I hold about you here.")
    @app_commands.guild_only()
    async def my_data(self, interaction: discord.Interaction) -> None:
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        async with self.bot.database.session() as session:
            export = await self.bot.privacy.export_user(
                session, guild_id=interaction.guild_id, user_id=interaction.user.id
            )
        payload = json.dumps(export, indent=2, default=str).encode("utf-8")
        await interaction.followup.send(
            "Here's everything I store about you in this server. `/forget-me` deletes all of it.",
            file=discord.File(io.BytesIO(payload), filename="my-whmatch-data.json"),
            ephemeral=True,
        )

    @app_commands.command(name="about", description="What this bot does with your data.")
    async def about(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            embed=embeds.about_embed(self.bot.settings), ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PrivacyCog(bot))  # type: ignore[arg-type]


__all__ = ["PrivacyCog", "setup"]
