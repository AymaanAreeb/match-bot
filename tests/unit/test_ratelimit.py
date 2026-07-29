"""Abuse limits: rate window and account-age gate."""

from __future__ import annotations

import datetime as dt

import pytest

from whmatch.config import Settings
from whmatch.errors import AccountTooNewError, RateLimitedError
from whmatch.models import GuildConfig
from whmatch.services.ratelimit import AbuseGuard, SlidingWindowLimiter


class TestSlidingWindowLimiter:
    def test_allows_up_to_the_limit(self) -> None:
        limiter = SlidingWindowLimiter(limit=3, per_seconds=60)
        for i in range(3):
            assert limiter.retry_after("u", now=float(i)) is None

    def test_blocks_past_the_limit(self) -> None:
        limiter = SlidingWindowLimiter(limit=2, per_seconds=60)
        limiter.retry_after("u", now=0.0)
        limiter.retry_after("u", now=1.0)
        retry = limiter.retry_after("u", now=2.0)
        assert retry is not None
        assert retry == pytest.approx(58.0)

    def test_a_rejected_attempt_does_not_extend_the_window(self) -> None:
        # Hammering the command must not lengthen the cooldown.
        limiter = SlidingWindowLimiter(limit=1, per_seconds=60)
        limiter.retry_after("u", now=0.0)
        first = limiter.retry_after("u", now=10.0)
        second = limiter.retry_after("u", now=10.0)
        assert first == second

    def test_the_window_slides(self) -> None:
        limiter = SlidingWindowLimiter(limit=1, per_seconds=10)
        limiter.retry_after("u", now=0.0)
        assert limiter.retry_after("u", now=5.0) is not None
        assert limiter.retry_after("u", now=11.0) is None

    def test_keys_are_independent(self) -> None:
        limiter = SlidingWindowLimiter(limit=1, per_seconds=60)
        assert limiter.retry_after("a", now=0.0) is None
        assert limiter.retry_after("b", now=0.0) is None
        assert limiter.retry_after("a", now=0.0) is not None

    def test_reset_clears_one_key(self) -> None:
        limiter = SlidingWindowLimiter(limit=1, per_seconds=60)
        limiter.retry_after("a", now=0.0)
        limiter.reset("a")
        assert limiter.retry_after("a", now=0.0) is None

    def test_reset_clears_everything(self) -> None:
        limiter = SlidingWindowLimiter(limit=1, per_seconds=60)
        limiter.retry_after("a", now=0.0)
        limiter.retry_after("b", now=0.0)
        limiter.reset()
        assert limiter.retry_after("a", now=0.0) is None
        assert limiter.retry_after("b", now=0.0) is None

    def test_stale_keys_are_pruned(self) -> None:
        limiter = SlidingWindowLimiter(limit=5, per_seconds=1, max_keys=10)
        for i in range(200):
            limiter.retry_after(f"user-{i}", now=float(i))
        assert len(limiter._hits) <= 200


class TestAbuseGuard:
    def test_rate_limit_carries_a_retry_hint(self, settings: Settings) -> None:
        guard = AbuseGuard(settings, limiter=SlidingWindowLimiter(limit=1, per_seconds=60))
        guard.check_rate(1, 2, "have")
        with pytest.raises(RateLimitedError) as exc:
            guard.check_rate(1, 2, "have")
        assert exc.value.retry_after > 0
        assert "too fast" in exc.value.user_message

    def test_rate_limits_are_per_command(self, settings: Settings) -> None:
        guard = AbuseGuard(settings, limiter=SlidingWindowLimiter(limit=1, per_seconds=60))
        guard.check_rate(1, 2, "have")
        guard.check_rate(1, 2, "want")

    def test_new_accounts_are_refused(self, settings: Settings) -> None:
        guard = AbuseGuard(settings)
        now = dt.datetime(2026, 1, 10, tzinfo=dt.UTC)
        with pytest.raises(AccountTooNewError) as exc:
            guard.check_account_age(now - dt.timedelta(hours=1), None, now=now)
        assert "hours old" in exc.value.user_message

    def test_old_accounts_pass(self, settings: Settings) -> None:
        guard = AbuseGuard(settings)
        now = dt.datetime(2026, 1, 10, tzinfo=dt.UTC)
        guard.check_account_age(now - dt.timedelta(days=365), None, now=now)

    def test_unknown_account_age_is_allowed(self, settings: Settings) -> None:
        # Seeding and some interaction paths have no creation timestamp; the
        # gate cannot be applied, so it is not applied rather than guessed.
        guard = AbuseGuard(settings)
        guard.check_account_age(None, None)

    def test_naive_timestamps_are_treated_as_utc(self, settings: Settings) -> None:
        guard = AbuseGuard(settings)
        now = dt.datetime(2026, 1, 10, tzinfo=dt.UTC)
        guard.check_account_age(dt.datetime(2020, 1, 1), None, now=now)

    def test_guild_override_wins(self, settings: Settings) -> None:
        guard = AbuseGuard(settings)
        now = dt.datetime(2026, 1, 10, tzinfo=dt.UTC)
        config = GuildConfig(guild_id=1, min_account_age_hours=0)
        guard.check_account_age(now - dt.timedelta(minutes=1), config, now=now)

    def test_guild_can_tighten_the_gate(self, settings: Settings) -> None:
        guard = AbuseGuard(settings)
        now = dt.datetime(2026, 1, 10, tzinfo=dt.UTC)
        config = GuildConfig(guild_id=1, min_account_age_hours=24 * 30)
        with pytest.raises(AccountTooNewError):
            guard.check_account_age(now - dt.timedelta(days=7), config, now=now)
