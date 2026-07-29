"""Trade confirmation and user reporting."""

from __future__ import annotations

from typing import TYPE_CHECKING

from discord.ext import commands

import discord
from discord import app_commands

from ...enums import ReportReason
from ...logging_config import get_logger
from .. import embeds

if TYPE_CHECKING:  # pragma: no cover
    from ..client import WhMatchBot

log = get_logger(__name__)

REASON_CHOICES = [
    app_commands.Choice(name="Scam or attempted scam", value=ReportReason.SCAM.value),
    app_commands.Choice(name="Harassment or abuse", value=ReportReason.HARASSMENT.value),
    app_commands.Choice(name="Spam", value=ReportReason.SPAM.value),
    app_commands.Choice(
        name="Prohibited item (accounts, credentials)",
        value=ReportReason.PROHIBITED_ITEM.value,
    ),
    app_commands.Choice(name="Something else", value=ReportReason.OTHER.value),
]


class TradeCog(commands.Cog):
    def __init__(self, bot: WhMatchBot) -> None:
        self.bot = bot

    @app_commands.command(
        name="confirm-trade",
        description="Confirm whether a match actually turned into a trade.",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        match_id="The match id from the DM I sent you",
        happened="Did the trade actually go through?",
    )
    async def confirm_trade(
        self, interaction: discord.Interaction, match_id: int, happened: bool
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        result = await self.bot.reputation.confirm(
            match_event_id=match_id, user_id=interaction.user.id, completed=happened
        )
        if not result.both_submitted:
            await interaction.followup.send(
                "Recorded. Neither of you sees the other's answer until you've "
                "both replied — then I'll DM you the outcome.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=embeds.trade_result_embed(
                {"completed": result.trade_completed}, your_trades=result.your_trades
            ),
            ephemeral=True,
        )

    @app_commands.command(name="report", description="Report a user for a scam or other abuse.")
    @app_commands.guild_only()
    @app_commands.describe(
        user="Who you're reporting",
        reason="What's the problem",
        details="What happened — include anything a moderator would need",
    )
    @app_commands.choices(reason=REASON_CHOICES)
    async def report(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        reason: app_commands.Choice[str],
        details: app_commands.Range[str, 1, 900] | None = None,
    ) -> None:
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        await self.bot.moderation.report(
            guild_id=interaction.guild_id,
            reporter_user_id=interaction.user.id,
            reported_user_id=user.id,
            reason=ReportReason(reason.value),
            details=details,
        )
        await interaction.followup.send(
            "Thanks — that's with this server's moderators now.\n\n"
            "If a trade is in progress and you think you're being scammed, stop it. "
            "Never share passwords, login links or 2FA codes, and don't send anything "
            "first on a promise of payment.",
            ephemeral=True,
        )

    @app_commands.command(
        name="reputation", description="Show someone's confirmed-trade count here."
    )
    @app_commands.guild_only()
    @app_commands.describe(user="Whose reputation to show (defaults to you)")
    async def reputation(
        self, interaction: discord.Interaction, user: discord.User | None = None
    ) -> None:
        assert interaction.guild_id is not None
        target = user or interaction.user
        await interaction.response.defer(ephemeral=True)
        trades = await self.bot.reputation.trade_count(
            guild_id=interaction.guild_id, user_id=target.id
        )
        embed = discord.Embed(
            title=f"{target.display_name} in this server",
            colour=embeds.INFO_COLOUR,
        )
        embed.add_field(name="Confirmed trades", value=str(trades), inline=True)
        embed.add_field(
            name="Account created",
            value=discord.utils.format_dt(target.created_at, style="R"),
            inline=True,
        )
        embed.set_footer(
            text=(
                "A trade only counts when both sides confirm it separately. "
                "A high count is not a guarantee — trade carefully."
            )
        )
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TradeCog(bot))  # type: ignore[arg-type]


__all__ = ["TradeCog", "setup"]
