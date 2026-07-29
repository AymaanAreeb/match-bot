"""Admin commands: `/config`, `/report-activity`, moderation.

Grouped as subcommands so the app spends four command slots rather than a
dozen -- an application is capped at roughly 100 global commands, and a bot
that means to ship many niche packs should not spend that budget on admin
verbs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from discord.ext import commands

import discord
from discord import app_commands

from ...enums import DeliveryChannel
from ...logging_config import get_logger
from .. import embeds

if TYPE_CHECKING:  # pragma: no cover
    from ..client import WhMatchBot

log = get_logger(__name__)


async def _pack_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    bot: WhMatchBot = interaction.client  # type: ignore[assignment]
    needle = current.casefold()
    return [
        app_commands.Choice(name=(bot.packs.get(c).display_name)[:100], value=c)
        for c in bot.packs.categories()
        if needle in c.casefold()
    ][:25]


class ConfigGroup(app_commands.Group):
    """`/config ...` -- per-guild settings."""

    def __init__(self) -> None:
        super().__init__(
            name="config",
            description="Configure this server's matching behaviour.",
            default_permissions=discord.Permissions(manage_guild=True),
            guild_only=True,
        )

    @app_commands.command(name="show", description="Show this server's settings.")
    async def show(self, interaction: discord.Interaction) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)

        async with bot.database.transaction() as session:
            config = await bot.guilds_config.get_or_create(session, interaction.guild_id)

        tier = bot.premium.limits(interaction.entitlements, guild_premium_flag=config.premium)
        embed = discord.Embed(title="Server configuration", colour=embeds.INFO_COLOUR)
        embed.add_field(
            name="Categories",
            value=", ".join(config.enabled_categories or []) or "none enabled",
            inline=False,
        )
        embed.add_field(name="Default", value=config.default_category or "—", inline=True)
        embed.add_field(
            name="Auto-notify threshold",
            value=_fmt(config.auto_notify_threshold, "pack default"),
            inline=True,
        )
        embed.add_field(
            name="Possible-match threshold",
            value=_fmt(config.possible_match_threshold, "pack default"),
            inline=True,
        )
        embed.add_field(
            name="Blocking threshold",
            value=_fmt(config.blocking_threshold, "pack default"),
            inline=True,
        )
        embed.add_field(
            name="Listing expiry",
            value=f"{config.expiry_hours}h" if config.expiry_hours else "bot default",
            inline=True,
        )
        embed.add_field(
            name="If DMs are closed",
            value=DeliveryChannel(config.notify_fallback).value,
            inline=True,
        )
        embed.add_field(
            name="Fallback channel",
            value=f"<#{config.fallback_channel_id}>" if config.fallback_channel_id else "auto",
            inline=True,
        )
        min_age = (
            "default" if config.min_account_age_hours is None else str(config.min_account_age_hours)
        )
        embed.add_field(
            name="Listing cap / account age",
            value=(f"{config.max_active_listings_per_user or 'default'} listings · {min_age}h"),
            inline=True,
        )
        embed.set_footer(text=f"Tier: {tier.name}")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="category", description="Enable or disable a category.")
    @app_commands.describe(category="Which niche pack", enable="Enable or disable it")
    @app_commands.autocomplete(category=_pack_autocomplete)
    async def category(
        self, interaction: discord.Interaction, category: str, enable: bool = True
    ) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        bot.packs.get(category)  # raises PackNotFoundError with a user message

        async with bot.database.transaction() as session:
            config = await bot.guilds_config.get_or_create(session, interaction.guild_id)
            tier = bot.premium.limits(interaction.entitlements, guild_premium_flag=config.premium)
            if enable:
                already = set(config.enabled_categories or [])
                if category not in already and len(already) >= tier.max_categories:
                    await interaction.followup.send(
                        bot.premium.upsell("Multiple categories"), ephemeral=True
                    )
                    return
                await bot.guilds_config.enable_category(session, interaction.guild_id, category)
            else:
                await bot.guilds_config.disable_category(session, interaction.guild_id, category)

        await interaction.followup.send(
            f"{'Enabled' if enable else 'Disabled'} **{category}** here.", ephemeral=True
        )

    @app_commands.command(name="thresholds", description="Tune match sensitivity.")
    @app_commands.describe(
        auto_notify="Score at or above which I DM both sides (0-1)",
        possible_match="Score at or above which I ask before introducing (0-1)",
        blocking="pg_trgm name similarity floor for candidates (0-1)",
    )
    async def thresholds(
        self,
        interaction: discord.Interaction,
        auto_notify: app_commands.Range[float, 0.0, 1.0] | None = None,
        possible_match: app_commands.Range[float, 0.0, 1.0] | None = None,
        blocking: app_commands.Range[float, 0.0, 1.0] | None = None,
    ) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)

        changes = {
            key: value
            for key, value in (
                ("auto_notify_threshold", auto_notify),
                ("possible_match_threshold", possible_match),
                ("blocking_threshold", blocking),
            )
            if value is not None
        }
        if not changes:
            await interaction.followup.send(
                "Nothing to change. Pass at least one threshold, or run "
                "`/report thresholds` to see what your current ones are doing.",
                ephemeral=True,
            )
            return

        async with bot.database.transaction() as session:
            await bot.guilds_config.update(session, interaction.guild_id, **changes)
        await interaction.followup.send(
            "Updated: "
            + ", ".join(f"{k.replace('_', ' ')} = {v:.2f}" for k, v in changes.items())
            + ".\nRun `/report thresholds` in a week to see the effect.",
            ephemeral=True,
        )

    @app_commands.command(name="notifications", description="Set the DM fallback behaviour.")
    @app_commands.describe(
        fallback="What to do when a user's DMs are closed",
        channel="Channel to use for thread or channel fallback",
        expiry_hours="How long listings stay active",
    )
    @app_commands.choices(
        fallback=[
            app_commands.Choice(name="Private thread (recommended)", value="thread"),
            app_commands.Choice(name="Channel ping only", value="channel"),
            app_commands.Choice(name="Don't fall back", value="none"),
        ]
    )
    async def notifications(
        self,
        interaction: discord.Interaction,
        fallback: app_commands.Choice[str] | None = None,
        channel: discord.TextChannel | None = None,
        expiry_hours: app_commands.Range[int, 1, 8760] | None = None,
    ) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)

        changes: dict[str, object] = {}
        if fallback is not None:
            changes["notify_fallback"] = DeliveryChannel(fallback.value)
        if channel is not None:
            changes["fallback_channel_id"] = channel.id
        if expiry_hours is not None:
            changes["expiry_hours"] = expiry_hours
        if not changes:
            await interaction.followup.send("Nothing to change.", ephemeral=True)
            return

        async with bot.database.transaction() as session:
            await bot.guilds_config.update(session, interaction.guild_id, **changes)
        await interaction.followup.send("Updated notification settings.", ephemeral=True)

    @app_commands.command(name="limits", description="Set abuse limits for this server.")
    @app_commands.describe(
        max_listings="Active listings allowed per user",
        min_account_age_hours="How old an account must be to post",
        moderator_role="Role allowed to use moderation commands",
    )
    async def limits(
        self,
        interaction: discord.Interaction,
        max_listings: app_commands.Range[int, 1, 1000] | None = None,
        min_account_age_hours: app_commands.Range[int, 0, 8760] | None = None,
        moderator_role: discord.Role | None = None,
    ) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)

        changes: dict[str, object] = {}
        if max_listings is not None:
            changes["max_active_listings_per_user"] = max_listings
        if min_account_age_hours is not None:
            changes["min_account_age_hours"] = min_account_age_hours
        if moderator_role is not None:
            changes["moderator_role_id"] = moderator_role.id
        if not changes:
            await interaction.followup.send("Nothing to change.", ephemeral=True)
            return

        async with bot.database.transaction() as session:
            await bot.guilds_config.update(session, interaction.guild_id, **changes)
        await interaction.followup.send("Updated limits.", ephemeral=True)


class ReportGroup(app_commands.Group):
    """`/report-activity ...` -- what the market is doing."""

    def __init__(self) -> None:
        super().__init__(
            name="report-activity",
            description="Activity and match-rate reports.",
            default_permissions=discord.Permissions(manage_guild=True),
            guild_only=True,
        )

    @app_commands.command(name="summary", description="Activity and match rate.")
    @app_commands.describe(days="How many days to cover")
    async def summary(
        self, interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 30
    ) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)

        async with bot.database.session() as session:
            config = await bot.guilds_config.get(session, interaction.guild_id)
            tier = bot.premium.limits(
                interaction.entitlements,
                guild_premium_flag=bool(config and config.premium),
            )
            days = min(days, tier.analytics_days)
            report = await bot.analytics.report(session, guild_id=interaction.guild_id, days=days)

        embed = discord.Embed(title=f"Activity · last {days} days", colour=embeds.INFO_COLOUR)
        embed.add_field(name="Listings posted", value=str(report.listings_created), inline=True)
        embed.add_field(name="Pairs scored", value=str(report.pairs_scored), inline=True)
        embed.add_field(name="Automatic matches", value=str(report.matches_auto), inline=True)
        embed.add_field(name="Possible matches", value=str(report.matches_possible), inline=True)
        embed.add_field(name="Match rate", value=f"{report.match_rate:.1%}", inline=True)
        embed.add_field(name="Trades confirmed", value=str(report.trades_confirmed), inline=True)
        embed.add_field(
            name="Notifications",
            value=f"{report.notifications_sent} sent · {report.notifications_failed} failed",
            inline=True,
        )
        embed.add_field(
            name="Active now",
            value=(
                f"{report.active_by_side.get('have', 0)} have · "
                f"{report.active_by_side.get('want', 0)} want"
            ),
            inline=True,
        )
        embed.add_field(name="Delivery backlog", value=str(report.outbox_backlog), inline=True)
        if report.score_histogram:
            embed.add_field(
                name="Score distribution",
                value="\n".join(
                    f"`{band}` {count}"
                    for band, count in sorted(report.score_histogram.items(), reverse=True)
                ),
                inline=False,
            )
        embed.add_field(name="Read", value=report.liquidity_hint, inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="thresholds", description="Are your thresholds set right? (uses human verdicts)"
    )
    async def thresholds(self, interaction: discord.Interaction) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)

        async with bot.database.session() as session:
            config = await bot.guilds_config.get(session, interaction.guild_id)
            tier = bot.premium.limits(
                interaction.entitlements,
                guild_premium_flag=bool(config and config.premium),
            )
            if not tier.near_miss_analysis:
                await interaction.followup.send(
                    bot.premium.upsell("Threshold analysis"), ephemeral=True
                )
                return
            bands = await bot.matches.verdict_breakdown(session, guild_id=interaction.guild_id)
            near_misses = await bot.analytics.recent_near_misses(
                session, guild_id=interaction.guild_id
            )

        embed = discord.Embed(
            title="Threshold tuning",
            description=(
                "Every time someone answers a *possible match* prompt they label "
                "one pair for you. Bands where people mostly say **yes** are bands "
                "your auto-notify threshold is needlessly excluding."
            ),
            colour=embeds.INFO_COLOUR,
        )
        if bands:
            embed.add_field(
                name="Human verdicts by score",
                value="\n".join(
                    f"`{b.band}` {b.confirmed} yes / {b.rejected} no ({b.precision:.0%} correct)"
                    for b in bands
                ),
                inline=False,
            )
        else:
            embed.add_field(
                name="Human verdicts by score",
                value="No one has answered a possible-match prompt yet.",
                inline=False,
            )
        if near_misses:
            embed.add_field(
                name="Highest-scoring pairs that did not auto-notify",
                value="\n".join(
                    f"`{m['score']:.3f}` (threshold {m['threshold']:.2f}) · {m['category']}"
                    for m in near_misses[:5]
                ),
                inline=False,
            )
        embed.set_footer(text="Adjust with /config thresholds")
        await interaction.followup.send(embed=embed, ephemeral=True)


class ModerationGroup(app_commands.Group):
    """`/moderate ...` -- resolve reports and remove content."""

    def __init__(self) -> None:
        super().__init__(
            name="moderate",
            description="Moderate listings and users.",
            default_permissions=discord.Permissions(manage_messages=True),
            guild_only=True,
        )

    @app_commands.command(name="reports", description="Show open abuse reports.")
    async def reports(self, interaction: discord.Interaction) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        open_reports = await bot.moderation.open_reports(guild_id=interaction.guild_id)
        if not open_reports:
            await interaction.followup.send("No open reports. ", ephemeral=True)
            return

        embed = discord.Embed(title="Open reports", colour=embeds.WARN_COLOUR)
        for report in open_reports[:20]:
            embed.add_field(
                name=f"#{report.id} · {report.reason.value}",
                value=(
                    f"<@{report.reported_user_id}> reported by <@{report.reporter_user_id}>\n"
                    f"{(report.details or 'no details')[:300]}\n"
                    f"{discord.utils.format_dt(report.created_at, style='R')}"
                ),
                inline=False,
            )
        embed.set_footer(text="Close one with /moderate resolve")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="resolve", description="Mark a report as handled.")
    @app_commands.describe(report_id="The report number")
    async def resolve(self, interaction: discord.Interaction, report_id: int) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        ok = await bot.moderation.resolve_report(
            guild_id=interaction.guild_id,
            report_id=report_id,
            handled_by=interaction.user.id,
        )
        await interaction.followup.send(
            f"Report #{report_id} marked handled." if ok else "No open report with that id.",
            ephemeral=True,
        )

    @app_commands.command(name="remove-listing", description="Remove someone's listing.")
    @app_commands.describe(listing_id="The listing number", reason="Told to the poster")
    async def remove_listing(
        self,
        interaction: discord.Interaction,
        listing_id: int,
        reason: app_commands.Range[str, 1, 300] | None = None,
    ) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        listing = await bot.moderation.remove_listing(
            guild_id=interaction.guild_id,
            listing_id=listing_id,
            moderator_id=interaction.user.id,
            reason=reason,
        )
        await interaction.followup.send(
            f"Removed **{listing.name_raw}** and told the poster.", ephemeral=True
        )

    @app_commands.command(name="ban", description="Block a user from this bot here.")
    @app_commands.describe(
        user="Who to block", reason="Told to them", remove_listings="Also cancel their listings"
    )
    async def ban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        reason: app_commands.Range[str, 1, 300] | None = None,
        remove_listings: bool = True,
    ) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        removed = await bot.moderation.ban(
            guild_id=interaction.guild_id,
            user_id=user.id,
            banned_by=interaction.user.id,
            reason=reason,
            remove_listings=remove_listings,
        )
        await interaction.followup.send(
            f"Blocked {user.mention} from the bot in this server and removed {removed} listings.",
            ephemeral=True,
        )

    @app_commands.command(name="unban", description="Let a user back in.")
    @app_commands.describe(user="Who to unblock")
    async def unban(self, interaction: discord.Interaction, user: discord.User) -> None:
        bot: WhMatchBot = interaction.client  # type: ignore[assignment]
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        ok = await bot.moderation.unban(guild_id=interaction.guild_id, user_id=user.id)
        await interaction.followup.send(
            f"{user.mention} can use the bot here again." if ok else "They weren't blocked.",
            ephemeral=True,
        )


def _fmt(value: float | None, fallback: str) -> str:
    return f"{value:.2f}" if value is not None else fallback


async def setup(bot: commands.Bot) -> None:
    bot.tree.add_command(ConfigGroup())
    bot.tree.add_command(ReportGroup())
    bot.tree.add_command(ModerationGroup())


__all__ = ["ConfigGroup", "ModerationGroup", "ReportGroup", "setup"]
