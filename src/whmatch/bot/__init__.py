"""The Discord-facing layer.

Slash commands only. The bot never requests the ``MESSAGE_CONTENT`` privileged
intent: application-command options hand us structured, typed values directly,
which is both the recommended pattern and a smaller privacy footprint than
reading everything anyone types.
"""

from __future__ import annotations

from .client import WhMatchBot, build_bot

__all__ = ["WhMatchBot", "build_bot"]
