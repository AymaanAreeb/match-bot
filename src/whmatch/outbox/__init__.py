"""The transactional outbox: reliable notifications without a message broker.

Writing a match and sending its DM touch two systems that cannot commit
together -- the classic dual-write problem. Instead the *intent* to notify is
written to the ``outbox`` table inside the match's own transaction, and a
separate relay delivers it. If the transaction rolls back, no phantom DM was
sent; if the process dies mid-delivery, the row is still pending and gets
retried.

That gives at-least-once delivery, which means duplicates are possible, which
means every consumer must be idempotent. Hence the unique
``outbox.idempotency_key``: re-enqueueing the same logical notification is a
no-op, not a second DM.
"""

from __future__ import annotations

from .repository import (
    OutboxKind,
    compute_backoff,
    enqueue,
    make_idempotency_key,
)

__all__ = [
    "OutboxKind",
    "compute_backoff",
    "enqueue",
    "make_idempotency_key",
]
