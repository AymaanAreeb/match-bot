"""Embed rendering.

Two things appear on every outbound match message, and they are not decoration:

* **the no-escrow disclaimer** -- this bot introduces people, it never holds
  funds or items, and saying so plainly is what keeps expectations honest;
* **the scam-warning footer** -- taken from the pack, so a category with a
  known fraud pattern can sharpen the wording.

Match embeds also carry account age and confirmed-trade count. Those two
numbers are the cheapest signal a stranger has, and displaying them is the
reason the reputation counter exists at all.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import discord

from ..config import Settings
from ..enums import Side

MATCH_COLOUR = discord.Colour.from_rgb(88, 166, 111)
POSSIBLE_COLOUR = discord.Colour.from_rgb(214, 168, 74)
INFO_COLOUR = discord.Colour.from_rgb(88, 121, 166)
WARN_COLOUR = discord.Colour.from_rgb(196, 92, 92)

NO_ESCROW = (
    "This bot only introduces people. It never holds funds or items, offers no "
    "escrow, and cannot recover anything from a trade that goes wrong."
)


def _account_age(user_id: int, *, now: dt.datetime | None = None) -> str:
    created = discord.utils.snowflake_time(user_id)
    now = now or dt.datetime.now(dt.UTC)
    days = max((now - created).days, 0)
    if days >= 730:
        return f"{days // 365} years"
    if days >= 60:
        return f"{days // 30} months"
    return f"{days} days"


def _price_line(value: float | None, label: str, currency: str) -> str:
    if value is None:
        return f"{label}: not stated"
    suffix = f" {currency}" if currency else ""
    return f"{label}: **{value:,.2f}{suffix}**"


def _listing_block(summary: dict[str, Any], *, price_label: str, currency: str) -> str:
    lines = [f"**{summary.get('name', 'unknown item')}**"]
    lines.append(_price_line(summary.get("price"), price_label, currency))
    quantity = summary.get("quantity") or 1
    if quantity > 1:
        lines.append(f"Quantity: {quantity}")
    for key, value in (summary.get("attributes") or {}).items():
        lines.append(f"{key}: {value}")
    notes = summary.get("notes")
    if notes:
        lines.append(f"> {notes}")
    return "\n".join(lines)[:1024]


def match_embed(
    payload: dict[str, Any],
    settings: Settings,
    *,
    counterparty_trades: int = 0,
    possible: bool = False,
) -> discord.Embed:
    """The embed a matched party receives."""
    your = payload.get("your_listing") or {}
    theirs = payload.get("their_listing") or {}
    counterparty_id = int(payload.get("counterparty_user_id") or 0)
    score = float(payload.get("score") or 0.0)
    currency = str(payload.get("currency_label") or "")

    title = "Possible match — can you confirm?" if possible else "It's a match"
    description = (
        "I found a listing that *might* line up with yours. Confirm below and "
        "I'll introduce you both."
        if possible
        else "Someone in this server is looking for the other side of your listing."
    )

    embed = discord.Embed(
        title=title,
        description=description,
        colour=POSSIBLE_COLOUR if possible else MATCH_COLOUR,
        timestamp=dt.datetime.now(dt.UTC),
    )

    your_side = Side(your.get("side", "have"))
    their_side = Side(theirs.get("side", "want"))
    embed.add_field(
        name=f"Your listing ({your_side.value})",
        value=_listing_block(
            your,
            price_label="Your price" if your_side is Side.HAVE else "Your max",
            currency=currency,
        ),
        inline=False,
    )
    embed.add_field(
        name=f"Their listing ({their_side.value})",
        value=_listing_block(
            theirs,
            price_label="Their price" if their_side is Side.HAVE else "Their max",
            currency=currency,
        ),
        inline=False,
    )

    if counterparty_id and not possible:
        embed.add_field(
            name="About them",
            value=(
                f"<@{counterparty_id}>\n"
                f"Account age: {_account_age(counterparty_id)}\n"
                f"Confirmed trades here: **{counterparty_trades}**"
            ),
            inline=True,
        )
    embed.add_field(name="Confidence", value=f"{score:.0%}", inline=True)
    embed.add_field(name="No escrow", value=NO_ESCROW, inline=False)

    warning = str(payload.get("scam_warning") or "")
    if payload.get("discourage_real_money"):
        warning += (
            "\nThis category is item-for-item. Selling in-game items for real "
            "money usually breaks the game's own terms of service."
        )
    embed.set_footer(text=warning[:2048] or "Trade at your own risk.")
    return embed


def trade_request_embed(payload: dict[str, Any]) -> discord.Embed:
    """Asks one party whether the trade actually happened."""
    embed = discord.Embed(
        title="Did that trade happen?",
        description=(
            "Both of you get asked separately, and neither answer is shown "
            "until both have replied — so nobody can see yours first and mirror "
            "it. Your trade count only moves if you *both* say it happened."
        ),
        colour=INFO_COLOUR,
        timestamp=dt.datetime.now(dt.UTC),
    )
    embed.set_footer(text="You can ignore this if you'd rather not answer.")
    return embed


def trade_result_embed(payload: dict[str, Any], *, your_trades: int | None = None) -> discord.Embed:
    completed = bool(payload.get("completed"))
    embed = discord.Embed(
        title="Trade confirmed" if completed else "Trade not confirmed",
        description=(
            "You both said the trade went through. Your confirmed-trade count has gone up."
            if completed
            else "You didn't both confirm, so no trade counts were changed."
        ),
        colour=MATCH_COLOUR if completed else WARN_COLOUR,
        timestamp=dt.datetime.now(dt.UTC),
    )
    if completed and your_trades is not None:
        embed.add_field(name="Your confirmed trades", value=str(your_trades))
    return embed


def listing_embed(listing: Any, *, pack_display: str, currency: str = "") -> discord.Embed:
    """Confirmation shown to the poster after `/have` or `/want`."""
    side = Side(listing.side)
    embed = discord.Embed(
        title=f"{side.value.title()}: {listing.name_raw}",
        colour=INFO_COLOUR,
        timestamp=listing.created_at,
    )
    embed.add_field(name="Category", value=pack_display, inline=True)
    if listing.price is not None:
        label = "Asking" if side is Side.HAVE else "Max"
        embed.add_field(
            name=label, value=f"{float(listing.price):,.2f} {currency}".strip(), inline=True
        )
    if listing.quantity > 1:
        embed.add_field(name="Quantity", value=str(listing.quantity), inline=True)
    for key, value in (listing.attributes or {}).items():
        embed.add_field(name=key.replace("_", " ").title(), value=str(value), inline=True)
    if listing.notes:
        embed.add_field(name="Notes", value=listing.notes, inline=False)
    embed.add_field(
        name="Expires",
        value=discord.utils.format_dt(listing.expires_at, style="R"),
        inline=True,
    )
    embed.set_footer(text=f"Listing #{listing.id} · cancel with /cancel")
    return embed


def moderation_embed(payload: dict[str, Any]) -> discord.Embed:
    action = str(payload.get("action", "notice"))
    if action == "banned":
        return discord.Embed(
            title="You've been blocked from this bot",
            description=(
                f"A moderator has blocked you from using this bot in that server."
                f"{chr(10) + 'Reason: ' + str(payload['reason']) if payload.get('reason') else ''}"
                f"\n\n{payload.get('listings_removed', 0)} of your listings were removed."
            ),
            colour=WARN_COLOUR,
        )
    return discord.Embed(
        title="Your listing was removed",
        description=(
            f"A moderator removed **{payload.get('listing_name', 'your listing')}**."
            f"{chr(10) + 'Reason: ' + str(payload['reason']) if payload.get('reason') else ''}"
        ),
        colour=WARN_COLOUR,
    )


def about_embed(settings: Settings) -> discord.Embed:
    """Shown by `/about`. Carries the policy links the Developer Policy expects."""
    embed = discord.Embed(
        title="Want/Have Matching Bot",
        description=(
            "Post what you have and what you want. When two listings line up, "
            "I introduce both sides.\n\n" + NO_ESCROW
        ),
        colour=INFO_COLOUR,
    )
    embed.add_field(
        name="Your data",
        value=(
            "I store only your Discord user ID and the listing details needed "
            "to match you. Listings are deleted automatically once they expire. "
            "`/forget-me` erases everything immediately."
        ),
        inline=False,
    )
    embed.add_field(
        name="Reporting",
        value="Use `/report` to flag a scam, a bad actor or a prohibited listing.",
        inline=False,
    )
    embed.add_field(
        name="Links",
        value=(
            f"[Terms]({settings.terms_url}) · "
            f"[Privacy]({settings.privacy_url}) · "
            f"[Support]({settings.support_url})"
        ),
        inline=False,
    )
    return embed
