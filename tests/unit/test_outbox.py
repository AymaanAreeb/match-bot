"""Outbox mechanics that need no database: keys, backoff, and the 403 budget."""

from __future__ import annotations

import random

import pytest

from whmatch.outbox.relay import InvalidRequestTracker
from whmatch.outbox.repository import OutboxKind, compute_backoff, make_idempotency_key


class TestIdempotencyKey:
    def test_is_stable_for_the_same_logical_notification(self) -> None:
        a = make_idempotency_key(OutboxKind.MATCH_FOUND, 42, match_event_id=7)
        b = make_idempotency_key(OutboxKind.MATCH_FOUND, 42, match_event_id=7)
        assert a == b

    def test_differs_per_recipient(self) -> None:
        a = make_idempotency_key(OutboxKind.MATCH_FOUND, 1, match_event_id=7)
        b = make_idempotency_key(OutboxKind.MATCH_FOUND, 2, match_event_id=7)
        assert a != b

    def test_differs_per_kind(self) -> None:
        a = make_idempotency_key(OutboxKind.MATCH_FOUND, 1, match_event_id=7)
        b = make_idempotency_key(OutboxKind.MATCH_CONFIRM, 1, match_event_id=7)
        assert a != b

    def test_differs_per_match(self) -> None:
        a = make_idempotency_key(OutboxKind.MATCH_FOUND, 1, match_event_id=7)
        b = make_idempotency_key(OutboxKind.MATCH_FOUND, 1, match_event_id=8)
        assert a != b

    def test_discriminator_separates_repeat_notifications(self) -> None:
        request = make_idempotency_key(
            OutboxKind.TRADE_CONFIRM_REQUEST, 1, match_event_id=7, discriminator="request"
        )
        result = make_idempotency_key(
            OutboxKind.TRADE_CONFIRM_RESULT, 1, match_event_id=7, discriminator="result"
        )
        assert request != result

    def test_a_listing_anchor_never_collides_with_a_match_anchor(self) -> None:
        by_match = make_idempotency_key(OutboxKind.MATCH_FOUND, 1, match_event_id=5)
        by_listing = make_idempotency_key(OutboxKind.MATCH_FOUND, 1, listing_id=5)
        assert by_match != by_listing

    def test_accepts_a_plain_string_kind(self) -> None:
        assert make_idempotency_key("custom", 1, listing_id=2).startswith("custom:")

    def test_fits_the_column(self) -> None:
        key = make_idempotency_key(
            OutboxKind.MATCH_FOUND, 10**19, match_event_id=10**18, discriminator="x" * 20
        )
        assert len(key) <= 128


class TestComputeBackoff:
    def test_grows_exponentially(self) -> None:
        delays = [
            compute_backoff(n, base_seconds=5, max_seconds=3600, jitter_ratio=0.0)
            for n in (1, 2, 3, 4)
        ]
        assert delays == [5.0, 10.0, 20.0, 40.0]

    def test_is_capped(self) -> None:
        delay = compute_backoff(20, base_seconds=5, max_seconds=60, jitter_ratio=0.0)
        assert delay == 60.0

    def test_huge_attempt_counts_do_not_overflow(self) -> None:
        delay = compute_backoff(10_000, base_seconds=5, max_seconds=3600, jitter_ratio=0.0)
        assert delay == 3600.0

    def test_jitter_stays_inside_the_ratio(self) -> None:
        rng = random.Random(1234)
        for _ in range(200):
            delay = compute_backoff(
                3, base_seconds=10, max_seconds=3600, jitter_ratio=0.25, rng=rng
            )
            assert 30.0 <= delay <= 50.0

    def test_jitter_actually_varies(self) -> None:
        rng = random.Random(7)
        values = {
            compute_backoff(3, base_seconds=10, max_seconds=3600, jitter_ratio=0.2, rng=rng)
            for _ in range(20)
        }
        assert len(values) > 1

    def test_never_returns_zero(self) -> None:
        assert compute_backoff(1, base_seconds=0.1, max_seconds=1, jitter_ratio=0.99) >= 0.1

    def test_first_attempt_uses_the_base_delay(self) -> None:
        assert compute_backoff(0, base_seconds=5, max_seconds=60, jitter_ratio=0.0) == 5.0


class TestInvalidRequestTracker:
    """Cloudflare bans an app at 10k invalid responses per 10 minutes."""

    def test_ignores_successful_statuses(self) -> None:
        tracker = InvalidRequestTracker(budget=10, window_seconds=600)
        for status in (200, 201, 204, 404, 500):
            tracker.record(status, now=100.0)
        assert tracker.count(now=100.0) == 0

    @pytest.mark.parametrize("status", [401, 403, 429])
    def test_counts_invalid_statuses(self, status: int) -> None:
        tracker = InvalidRequestTracker(budget=10, window_seconds=600)
        tracker.record(status, now=100.0)
        assert tracker.count(now=100.0) == 1

    def test_reports_exhaustion_at_the_budget(self) -> None:
        tracker = InvalidRequestTracker(budget=3, window_seconds=600)
        for _ in range(2):
            tracker.record(403, now=100.0)
        assert not tracker.exhausted(now=100.0)
        tracker.record(403, now=100.0)
        assert tracker.exhausted(now=100.0)

    def test_the_window_rolls_forward(self) -> None:
        tracker = InvalidRequestTracker(budget=2, window_seconds=600)
        tracker.record(403, now=0.0)
        tracker.record(403, now=1.0)
        assert tracker.exhausted(now=100.0)
        # Both events have aged out of the window.
        assert not tracker.exhausted(now=700.0)
        assert tracker.count(now=700.0) == 0

    def test_events_expire_individually(self) -> None:
        tracker = InvalidRequestTracker(budget=5, window_seconds=100)
        tracker.record(403, now=0.0)
        tracker.record(403, now=50.0)
        tracker.record(403, now=90.0)
        assert tracker.count(now=101.0) == 2
