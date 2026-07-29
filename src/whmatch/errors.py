"""Domain errors.

Every error that is safe to show a user carries a ``user_message``; the Discord
layer surfaces that string and nothing else, so internal detail (SQL, IDs,
stack context) never leaks into a channel.
"""

from __future__ import annotations


class WhMatchError(Exception):
    """Base class for every error this application raises deliberately."""

    user_message = "Something went wrong. Please try again."

    def __init__(self, message: str, *, user_message: str | None = None) -> None:
        super().__init__(message)
        if user_message is not None:
            self.user_message = user_message


class ConfigError(WhMatchError):
    """Invalid application or niche-pack configuration."""

    user_message = "This server's configuration is invalid. Ask an admin to run `/config show`."


class PackNotFoundError(WhMatchError):
    user_message = "That category isn't enabled here. Ask an admin to run `/config category`."


class ValidationError(WhMatchError):
    """User input failed a niche-pack validation rule."""

    user_message = "That input isn't valid for this category."


class RateLimitedError(WhMatchError):
    user_message = "You're doing that too fast. Try again in a moment."

    def __init__(
        self, message: str, *, retry_after: float, user_message: str | None = None
    ) -> None:
        super().__init__(message, user_message=user_message)
        self.retry_after = retry_after


class AccountTooNewError(WhMatchError):
    user_message = "Your Discord account is too new to post here yet."


class ListingLimitError(WhMatchError):
    user_message = "You've hit this server's active-listing limit. Cancel one first."


class NotPermittedError(WhMatchError):
    user_message = "You don't have permission to do that."


class UserBannedError(WhMatchError):
    user_message = "You've been blocked from using this bot in this server."
