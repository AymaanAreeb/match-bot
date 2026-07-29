"""whmatch -- the Universal Want/Have Matching Bot.

A category-agnostic Discord bot that matches structured "want" and "have"
listings inside a server.

The matcher is deliberately *not* a stable-matching (Gale-Shapley) engine:
listings carry predicates, not ordinal preference lists over counterparties.
It is a threshold-based entity-resolution / record-linkage pipeline:

    normalise -> block (pg_trgm) -> score (Fellegi-Sunter) -> threshold -> notify

Everything category-specific lives in a "niche pack" JSON config document, so
adding the tenth pack costs no migration and no engine code.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
