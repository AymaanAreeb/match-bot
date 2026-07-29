"""Interactive components.

Every button here is **persistent**: match notifications live in a DM for days,
and the bot restarts. Persistent components need a stable ``custom_id``, and
these ids carry data (which match, which verdict), so they are built with
:class:`discord.ui.DynamicItem` and re-hydrated from a regex template rather
than from an in-memory view registry that would not survive a deploy.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import discord

from ..enums import ReportReason
from ..errors import WhMatchError
from ..logging_config import get_logger

if TYPE_CHECKING:  # pragma: no cover - import cycle only matters to type checkers
    from .client import WhMatchBot

log = get_logger(__name__)


def _bot(interaction: discord.Interaction) -> WhMatchBot:
    return interaction.client  # type: ignore[return-value]


async def _fail(interaction: discord.Interaction, exc: Exception) -> None:
    message = exc.user_message if isinstance(exc, WhMatchError) else "Something went wrong."
    if not isinstance(exc, WhMatchError):
        log.exception("view.callback_failed", error=str(exc))
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


# ---------------------------------------------------------------------------
# Trade confirmation (double-blind)
# ---------------------------------------------------------------------------
class TradeVerdictButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"whm:trade:(?P<verdict>yes|no):(?P<event>\d+)",
):
    """ "Did this trade happen?" -- one button per answer."""

    def __init__(self, event_id: int, *, completed: bool) -> None:
        self.event_id = event_id
        self.completed = completed
        super().__init__(
            discord.ui.Button(
                label="It happened" if completed else "It didn't happen",
                style=discord.ButtonStyle.success if completed else discord.ButtonStyle.secondary,
                custom_id=f"whm:trade:{'yes' if completed else 'no'}:{event_id}",
                emoji="\N{WHITE HEAVY CHECK MARK}" if completed else "\N{CROSS MARK}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> TradeVerdictButton:
        return cls(int(match["event"]), completed=match["verdict"] == "yes")

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            result = await _bot(interaction).reputation.confirm(
                match_event_id=self.event_id,
                user_id=interaction.user.id,
                completed=self.completed,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced to the user below
            await _fail(interaction, exc)
            return

        if not result.both_submitted:
            await interaction.followup.send(
                "Recorded. I'll let you both know once the other side answers — "
                "neither of you can see the other's answer until then.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            "Both of you answered — check your DMs for the outcome.", ephemeral=True
        )


def trade_verdict_view(event_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(TradeVerdictButton(event_id, completed=True))
    view.add_item(TradeVerdictButton(event_id, completed=False))
    view.add_item(ReportButton(event_id))
    return view


# ---------------------------------------------------------------------------
# Possible-match confirmation
# ---------------------------------------------------------------------------
class MatchConfirmButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"whm:confirm:(?P<answer>yes|no):(?P<event>\d+)",
):
    """The Fellegi-Sunter middle band, made actionable.

    A pair scoring between the two thresholds is not dropped and not fired --
    the person who just posted is asked, and only a "yes" introduces the two
    parties.
    """

    def __init__(self, event_id: int, *, accept: bool) -> None:
        self.event_id = event_id
        self.accept = accept
        super().__init__(
            discord.ui.Button(
                label="Yes, introduce us" if accept else "Not a match",
                style=discord.ButtonStyle.primary if accept else discord.ButtonStyle.secondary,
                custom_id=f"whm:confirm:{'yes' if accept else 'no'}:{event_id}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> MatchConfirmButton:
        return cls(int(match["event"]), accept=match["answer"] == "yes")

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        bot = _bot(interaction)
        try:
            if not self.accept:
                await bot.matches.reject_possible(
                    match_event_id=self.event_id, user_id=interaction.user.id
                )
                await interaction.followup.send(
                    "Noted — I won't introduce you, and I'll use this to tune "
                    "future matches in this server.",
                    ephemeral=True,
                )
                return

            staged = await bot.matches.accept_possible(
                match_event_id=self.event_id, user_id=interaction.user.id
            )
        except Exception as exc:  # noqa: BLE001 - surfaced to the user below
            await _fail(interaction, exc)
            return

        await interaction.followup.send(
            "Introducing you both now — check your DMs."
            if staged
            else "You've already confirmed this one.",
            ephemeral=True,
        )


def match_confirm_view(event_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(MatchConfirmButton(event_id, accept=True))
    view.add_item(MatchConfirmButton(event_id, accept=False))
    view.add_item(ReportButton(event_id))
    return view


def match_found_view(event_id: int) -> discord.ui.View:
    """Attached to a confirmed match: mark it done, or report the other party."""
    view = discord.ui.View(timeout=None)
    view.add_item(TradeVerdictButton(event_id, completed=True))
    view.add_item(ReportButton(event_id))
    return view


# ---------------------------------------------------------------------------
# Reporting -- required by the Discord Developer Policy
# ---------------------------------------------------------------------------
class ReportModal(discord.ui.Modal, title="Report this user"):
    details: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="What happened?",
        style=discord.TextStyle.paragraph,
        placeholder="Describe what happened. Include anything a moderator would need.",
        required=True,
        max_length=1000,
    )

    def __init__(self, event_id: int, reason: ReportReason) -> None:
        super().__init__(timeout=600)
        self.event_id = event_id
        self.reason = reason

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            await _bot(interaction).matches.report_counterparty(
                match_event_id=self.event_id,
                reporter_user_id=interaction.user.id,
                reason=self.reason,
                details=str(self.details.value),
            )
        except Exception as exc:  # noqa: BLE001 - surfaced to the user below
            await _fail(interaction, exc)
            return
        await interaction.followup.send(
            "Thanks — that's been sent to the server's moderators. If you're in "
            "immediate danger of losing money or account access, stop the trade now.",
            ephemeral=True,
        )


class ReportReasonSelect(discord.ui.Select[Any]):
    def __init__(self, event_id: int) -> None:
        self.event_id = event_id
        super().__init__(
            placeholder="What's the problem?",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="Scam or attempted scam", value=ReportReason.SCAM.value),
                discord.SelectOption(
                    label="Harassment or abuse", value=ReportReason.HARASSMENT.value
                ),
                discord.SelectOption(label="Spam", value=ReportReason.SPAM.value),
                discord.SelectOption(
                    label="Prohibited item (accounts, credentials)",
                    value=ReportReason.PROHIBITED_ITEM.value,
                ),
                discord.SelectOption(label="Something else", value=ReportReason.OTHER.value),
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            ReportModal(self.event_id, ReportReason(self.values[0]))
        )


class ReportButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"whm:report:(?P<event>\d+)",
):
    def __init__(self, event_id: int) -> None:
        self.event_id = event_id
        super().__init__(
            discord.ui.Button(
                label="Report",
                style=discord.ButtonStyle.danger,
                custom_id=f"whm:report:{event_id}",
                emoji="\N{WARNING SIGN}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> ReportButton:
        return cls(int(match["event"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        view = discord.ui.View(timeout=600)
        view.add_item(ReportReasonSelect(self.event_id))
        await interaction.response.send_message(
            "Pick the closest reason and I'll ask for details.", view=view, ephemeral=True
        )


# ---------------------------------------------------------------------------
# Attribute capture
# ---------------------------------------------------------------------------
#: Discord caps a modal at five inputs.
MAX_MODAL_INPUTS = 5


class AttributeModal(discord.ui.Modal):
    """Collects a pack's attributes when `details:` was not supplied.

    Required attributes come first, then the rest, up to Discord's five-input
    limit. A pack with more prompted attributes than that is still fully usable
    via the `details:` option, which has no such cap.
    """

    def __init__(
        self,
        *,
        pack: Any,
        side: Any,
        title: str,
        on_submit_callback: Any,
    ) -> None:
        super().__init__(title=title[:45], timeout=600)
        self._pack = pack
        self._side = side
        self._callback = on_submit_callback
        self._inputs: dict[str, discord.ui.TextInput[Any]] = {}

        candidates = [a for a in pack.attributes_for(side.value) if a.prompt_on_command]
        candidates.sort(key=lambda a: (not a.required, a.key))
        for attr in candidates[:MAX_MODAL_INPUTS]:
            placeholder = ", ".join(attr.choices[:4]) if attr.choices else (attr.description or "")
            field: discord.ui.TextInput[Any] = discord.ui.TextInput(
                label=attr.label[:45],
                placeholder=placeholder[:100] or None,
                required=attr.required,
                max_length=min(attr.max_length, 400),
                style=(
                    discord.TextStyle.paragraph
                    if attr.mode.value == "set_overlap"
                    else discord.TextStyle.short
                ),
            )
            self._inputs[attr.key] = field
            self.add_item(field)

    @property
    def has_fields(self) -> bool:
        return bool(self._inputs)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        values = {
            key: str(field.value).strip()
            for key, field in self._inputs.items()
            if str(field.value).strip()
        }
        await self._callback(interaction, values)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, /
    ) -> None:  # pragma: no cover - Discord-side error path
        await _fail(interaction, error)
