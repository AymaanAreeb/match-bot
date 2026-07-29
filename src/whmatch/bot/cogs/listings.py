"""`/have`, `/want`, `/mylistings`, `/cancel`.

Command options are declared once and globally, but a niche pack's attributes
are per-category configuration. Rather than regenerating the command tree per
guild (and burning the app's ~100-command budget), attributes arrive one of two
ways: the free-text ``details:`` option, or a modal opened when ``details`` is
omitted. Both funnel into the same validation.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from discord.ext import commands

import discord
from discord import app_commands

from ...enums import ListingStatus, Side
from ...errors import PackNotFoundError, WhMatchError
from ...logging_config import get_logger
from ...packs.schema import PackConfig
from .. import embeds
from ..parsing import describe_details_syntax, parse_details
from ..views import AttributeModal

if TYPE_CHECKING:  # pragma: no cover
    from ..client import WhMatchBot

log = get_logger(__name__)

ItemName = app_commands.Range[str, 2, 120]
Price = app_commands.Range[float, 0.0, 1_000_000_000.0]
Quantity = app_commands.Range[int, 1, 9999]
Notes = app_commands.Range[str, 1, 280]
Details = app_commands.Range[str, 1, 400]


# Autocomplete callbacks are module-level so they can be attached with the
# decorator at class-definition time; they reach the service graph through
# `interaction.client`, which is always the bot.
async def category_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    bot: WhMatchBot = interaction.client  # type: ignore[assignment]
    enabled: list[str] = []
    if interaction.guild_id is not None:
        async with bot.database.session() as session:
            config = await bot.guilds_config.get(session, interaction.guild_id)
        enabled = list(config.enabled_categories) if config else []
    categories = enabled or bot.packs.categories()

    needle = current.casefold()
    choices: list[app_commands.Choice[str]] = []
    for category in categories:
        pack = bot.packs.try_get(category)
        label = pack.display_name if pack else category
        if needle in category.casefold() or needle in label.casefold():
            choices.append(app_commands.Choice(name=label[:100], value=category))
        if len(choices) >= 25:
            break
    return choices


async def listing_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[int]]:
    bot: WhMatchBot = interaction.client  # type: ignore[assignment]
    if interaction.guild_id is None:
        return []
    listings = await bot.listings.list_for_user(
        guild_id=interaction.guild_id, user_id=interaction.user.id, limit=25
    )
    needle = current.casefold()
    return [
        app_commands.Choice(
            name=f"[{Side(listing.side).value}] {listing.name_raw}"[:100],
            value=listing.id,
        )
        for listing in listings
        if needle in listing.name_raw.casefold()
    ][:25]


class ListingsCog(commands.Cog):
    def __init__(self, bot: WhMatchBot) -> None:
        self.bot = bot

    # --- helpers ----------------------------------------------------------
    async def _resolve_pack(
        self, interaction: discord.Interaction, category: str | None
    ) -> PackConfig:
        """Pick the pack for this command, honouring the guild's enabled set."""
        assert interaction.guild_id is not None
        async with self.bot.database.session() as session:
            config = await self.bot.guilds_config.get(session, interaction.guild_id)

        enabled = list(config.enabled_categories) if config else []
        if category:
            if enabled and category not in enabled:
                raise PackNotFoundError(
                    f"category {category} not enabled in guild {interaction.guild_id}",
                    user_message=(
                        f"`{category}` isn't enabled here. Enabled: "
                        f"{', '.join(enabled) or 'none yet'}."
                    ),
                )
            return self.bot.packs.get(category)

        chosen = (config.default_category if config else None) or (enabled[0] if enabled else None)
        if chosen is None:
            available = ", ".join(self.bot.packs.categories()) or "none installed"
            raise PackNotFoundError(
                f"no default category for guild {interaction.guild_id}",
                user_message=(
                    "No category is set up here yet. An admin can run "
                    f"`/config category` — available: {available}."
                ),
            )
        return self.bot.packs.get(chosen)

    async def _create(
        self,
        interaction: discord.Interaction,
        *,
        side: Side,
        pack: PackConfig,
        item: str,
        price: float | None,
        quantity: int,
        notes: str | None,
        attributes: dict[str, Any],
    ) -> None:
        started = time.perf_counter()
        assert interaction.guild_id is not None

        result = await self.bot.listings.create(
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            user_id=interaction.user.id,
            side=side,
            pack=pack,
            item=item,
            price=price,
            quantity=quantity,
            notes=notes,
            attributes=attributes,
            account_created_at=interaction.user.created_at,
        )
        self.bot.observe_latency(f"/{side.value}", time.perf_counter() - started)

        embed = embeds.listing_embed(
            result.listing,
            pack_display=pack.display_name,
            currency=pack.price.currency_label,
        )
        lines = [f"Posted your **{side.value}**."]
        if result.outcome.matches:
            lines.append(
                f"Found **{len(result.outcome.matches)}** match"
                f"{'es' if len(result.outcome.matches) != 1 else ''} — "
                "check your DMs."
            )
        if result.outcome.possibles:
            lines.append(
                f"Also found {len(result.outcome.possibles)} possible match"
                f"{'es' if len(result.outcome.possibles) != 1 else ''} to confirm."
            )
        if not result.outcome.matches and not result.outcome.possibles:
            lines.append("Nothing matches yet — I'll DM you the moment something does.")

        await interaction.followup.send("\n".join(lines), embed=embed, ephemeral=True)

    async def _post(
        self,
        interaction: discord.Interaction,
        *,
        side: Side,
        item: str,
        price: float | None,
        quantity: int,
        notes: str | None,
        category: str | None,
        details: str | None,
    ) -> None:
        pack = await self._resolve_pack(interaction, category)

        if details:
            attributes = parse_details(pack, side, details)
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self._create(
                interaction,
                side=side,
                pack=pack,
                item=item,
                price=price,
                quantity=quantity,
                notes=notes,
                attributes=attributes,
            )
            return

        # No details supplied: ask for the pack's attributes in a modal. A
        # modal has to be the *initial* response, so nothing may be deferred
        # before this point.
        async def finish(modal_interaction: discord.Interaction, values: dict[str, str]) -> None:
            await modal_interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await self._create(
                    modal_interaction,
                    side=side,
                    pack=pack,
                    item=item,
                    price=price,
                    quantity=quantity,
                    notes=notes,
                    attributes=values,
                )
            except WhMatchError as exc:
                await modal_interaction.followup.send(exc.user_message, ephemeral=True)

        modal = AttributeModal(
            pack=pack,
            side=side,
            title=f"{side.value.title()}: {item}"[:45],
            on_submit_callback=finish,
        )
        if modal.has_fields:
            await interaction.response.send_modal(modal)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._create(
            interaction,
            side=side,
            pack=pack,
            item=item,
            price=price,
            quantity=quantity,
            notes=notes,
            attributes={},
        )

    # --- commands ---------------------------------------------------------
    @app_commands.command(
        name="have", description="Offer something you have. I'll find people who want it."
    )
    @app_commands.guild_only()
    @app_commands.autocomplete(category=category_autocomplete)
    @app_commands.describe(
        item="What you're offering",
        price="Your asking price (optional)",
        quantity="How many you have",
        notes="Anything else worth knowing (optional)",
        category="Which category, if this server has more than one",
        details="Attributes as key=value; key=value — leave blank for a form",
    )
    async def have(
        self,
        interaction: discord.Interaction,
        item: ItemName,
        price: Price | None = None,
        quantity: Quantity = 1,
        notes: Notes | None = None,
        category: str | None = None,
        details: Details | None = None,
    ) -> None:
        await self._post(
            interaction,
            side=Side.HAVE,
            item=item,
            price=price,
            quantity=quantity,
            notes=notes,
            category=category,
            details=details,
        )

    @app_commands.command(
        name="want", description="Say what you're after. I'll find people who have it."
    )
    @app_commands.guild_only()
    @app_commands.autocomplete(category=category_autocomplete)
    @app_commands.describe(
        item="What you're looking for",
        price="The most you'll pay (optional)",
        quantity="How many you need",
        notes="Anything else worth knowing (optional)",
        category="Which category, if this server has more than one",
        details="Attributes as key=value; key=value — leave blank for a form",
    )
    async def want(
        self,
        interaction: discord.Interaction,
        item: ItemName,
        price: Price | None = None,
        quantity: Quantity = 1,
        notes: Notes | None = None,
        category: str | None = None,
        details: Details | None = None,
    ) -> None:
        await self._post(
            interaction,
            side=Side.WANT,
            item=item,
            price=price,
            quantity=quantity,
            notes=notes,
            category=category,
            details=details,
        )

    @app_commands.command(name="mylistings", description="Show your listings in this server.")
    @app_commands.guild_only()
    @app_commands.describe(show_inactive="Include expired and cancelled listings")
    async def mylistings(
        self, interaction: discord.Interaction, show_inactive: bool = False
    ) -> None:
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        listings = await self.bot.listings.list_for_user(
            guild_id=interaction.guild_id,
            user_id=interaction.user.id,
            include_inactive=show_inactive,
        )
        if not listings:
            await interaction.followup.send(
                "You have no listings here yet. Try `/have` or `/want`.", ephemeral=True
            )
            return

        embed = discord.Embed(title="Your listings", colour=embeds.INFO_COLOUR)
        for listing in listings[:25]:
            status = ListingStatus(listing.status)
            price = f" · {float(listing.price):,.2f}" if listing.price is not None else ""
            expiry = discord.utils.format_dt(listing.expires_at, style="R")
            marker = "" if status is ListingStatus.ACTIVE else f" · {status.value}"
            embed.add_field(
                name=f"#{listing.id} [{Side(listing.side).value}] {listing.name_raw}"[:256],
                value=f"{listing.category}{price} · expires {expiry}{marker}",
                inline=False,
            )
        embed.set_footer(text="Cancel one with /cancel")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="cancel", description="Cancel one of your listings.")
    @app_commands.guild_only()
    @app_commands.describe(listing="Which listing to cancel")
    @app_commands.autocomplete(listing=listing_autocomplete)
    async def cancel(self, interaction: discord.Interaction, listing: int) -> None:
        assert interaction.guild_id is not None
        await interaction.response.defer(ephemeral=True)
        cancelled = await self.bot.listings.cancel(
            guild_id=interaction.guild_id,
            user_id=interaction.user.id,
            listing_id=listing,
        )
        await interaction.followup.send(
            f"Cancelled **{cancelled.name_raw}**. It won't be matched again.",
            ephemeral=True,
        )

    @app_commands.command(
        name="details-help", description="How to fill in the details field for a category."
    )
    @app_commands.guild_only()
    @app_commands.autocomplete(category=category_autocomplete)
    @app_commands.describe(category="Which category")
    async def details_help(
        self, interaction: discord.Interaction, category: str | None = None
    ) -> None:
        pack = await self._resolve_pack(interaction, category)
        await interaction.response.defer(ephemeral=True)

        embed = discord.Embed(
            title=f"Details for {pack.display_name}",
            description=(
                "Pass attributes with `details:` as `key=value`, separated by "
                "semicolons. Leave `details` blank and I'll show a form instead.\n"
                f"Example: `{describe_details_syntax(pack, Side.HAVE)}`"
            ),
            colour=embeds.INFO_COLOUR,
        )
        for attr in pack.attributes:
            value = attr.description or "—"
            if attr.choices:
                value += f"\nOptions: {', '.join(attr.choices)}"
            if attr.required:
                value += "\n*Required.*"
            embed.add_field(name=f"`{attr.key}` — {attr.label}", value=value[:1024], inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ListingsCog(bot))  # type: ignore[arg-type]


__all__ = ["ListingsCog", "setup"]
