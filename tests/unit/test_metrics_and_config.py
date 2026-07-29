"""The metrics registry, threshold layering, logging redaction and premium tiers."""

from __future__ import annotations

import pytest

from whmatch.config import Settings
from whmatch.enums import DeliveryChannel
from whmatch.logging_config import correlation_scope, get_correlation_id
from whmatch.matching.engine import resolve_thresholds
from whmatch.metrics import Counter, Gauge, Histogram, Registry
from whmatch.models import GuildConfig
from whmatch.packs.schema import PackConfig
from whmatch.premium import FREE, PREMIUM, UNLIMITED, PremiumGate


class TestCounter:
    def test_counts_up(self) -> None:
        counter = Counter("c", "doc")
        counter.inc()
        counter.inc(2)
        assert counter.value() == 3

    def test_refuses_to_decrease(self) -> None:
        with pytest.raises(ValueError, match="may not decrease"):
            Counter("c", "doc").inc(-1)

    def test_labels_are_independent(self) -> None:
        counter = Counter("c", "doc", ["kind"])
        counter.inc(kind="a")
        counter.inc(2, kind="b")
        assert counter.value(kind="a") == 1
        assert counter.value(kind="b") == 2

    def test_wrong_labels_are_rejected(self) -> None:
        counter = Counter("c", "doc", ["kind"])
        with pytest.raises(ValueError, match="expects labels"):
            counter.inc(other="a")

    def test_renders_type_and_help(self) -> None:
        counter = Counter("whmatch_test_total", "A test counter.")
        counter.inc()
        rendered = "\n".join(counter.render())
        assert "# HELP whmatch_test_total A test counter." in rendered
        assert "# TYPE whmatch_test_total counter" in rendered


class TestGauge:
    def test_moves_both_ways(self) -> None:
        gauge = Gauge("g", "doc")
        gauge.set(5)
        gauge.inc(2)
        gauge.dec(3)
        assert gauge.value() == 4


class TestHistogram:
    def test_buckets_are_cumulative(self) -> None:
        histogram = Histogram("h", "doc", buckets=[1, 5, 10])
        for value in (0.5, 2, 7, 100):
            histogram.observe(value)
        lines = histogram.render()
        assert 'h_bucket{le="1.0"} 1' in lines
        assert 'h_bucket{le="5.0"} 2' in lines
        assert 'h_bucket{le="10.0"} 3' in lines
        assert 'h_bucket{le="+Inf"} 4' in lines

    def test_tracks_sum_and_count(self) -> None:
        histogram = Histogram("h", "doc", buckets=[1])
        histogram.observe(2)
        histogram.observe(3)
        assert histogram.count() == 2
        assert histogram.sum() == 5

    def test_timing_records_even_when_the_block_raises(self) -> None:
        histogram = Histogram("h", "doc", buckets=[100])
        with pytest.raises(RuntimeError), histogram.time():
            raise RuntimeError("boom")
        assert histogram.count() == 1

    def test_needs_at_least_one_finite_bucket(self) -> None:
        with pytest.raises(ValueError, match="finite bucket"):
            Histogram("h", "doc", buckets=[])


class TestRegistry:
    def test_rejects_duplicate_names(self) -> None:
        registry = Registry()
        registry.counter("dup", "doc")
        with pytest.raises(ValueError, match="already registered"):
            registry.counter("dup", "doc")

    def test_render_is_sorted_and_newline_terminated(self) -> None:
        registry = Registry()
        registry.counter("b_total", "second").inc()
        registry.counter("a_total", "first").inc()
        rendered = registry.render()
        assert rendered.endswith("\n")
        assert rendered.index("a_total") < rendered.index("b_total")

    def test_label_values_are_escaped(self) -> None:
        registry = Registry()
        counter = registry.counter("c_total", "doc", ["name"])
        counter.inc(name='we"ird\nvalue')
        rendered = registry.render()
        assert r"\"" in rendered
        assert r"\n" in rendered
        # The escaping must not introduce a raw newline inside the label.
        for line in rendered.splitlines():
            if line.startswith("c_total"):
                assert line.count("{") == 1


class TestThresholdLayering:
    def test_pack_values_are_the_default(
        self, settings: Settings, collectibles: PackConfig
    ) -> None:
        resolved = resolve_thresholds(collectibles, None, settings)
        assert resolved.auto_notify == collectibles.thresholds.auto_notify
        assert resolved.blocking == collectibles.name.blocking_threshold

    def test_guild_overrides_win(self, settings: Settings, collectibles: PackConfig) -> None:
        config = GuildConfig(
            guild_id=1,
            auto_notify_threshold=0.55,
            possible_match_threshold=0.25,
            blocking_threshold=0.5,
        )
        resolved = resolve_thresholds(collectibles, config, settings)
        assert resolved.auto_notify == 0.55
        assert resolved.possible_match == 0.25
        assert resolved.blocking == 0.5

    def test_partial_overrides_leave_the_rest_alone(
        self, settings: Settings, collectibles: PackConfig
    ) -> None:
        config = GuildConfig(guild_id=1, auto_notify_threshold=0.55)
        resolved = resolve_thresholds(collectibles, config, settings)
        assert resolved.auto_notify == 0.55
        assert resolved.blocking == collectibles.name.blocking_threshold

    def test_an_inverted_pair_is_repaired(
        self, settings: Settings, collectibles: PackConfig
    ) -> None:
        # Otherwise every match would be "possible" and none automatic.
        config = GuildConfig(guild_id=1, auto_notify_threshold=0.5, possible_match_threshold=0.9)
        resolved = resolve_thresholds(collectibles, config, settings)
        assert resolved.possible_match <= resolved.auto_notify


class TestSettings:
    def test_rejects_inverted_thresholds(self) -> None:
        with pytest.raises(ValueError, match="possible_match_threshold"):
            Settings(
                discord_token="t",  # type: ignore[arg-type]
                database_url="postgresql+psycopg://x/y",  # type: ignore[arg-type]
                auto_notify_threshold=0.5,
                possible_match_threshold=0.9,
            )

    def test_rejects_an_unknown_log_level(self) -> None:
        with pytest.raises(ValueError, match="log_level"):
            Settings(
                discord_token="t",  # type: ignore[arg-type]
                database_url="postgresql+psycopg://x/y",  # type: ignore[arg-type]
                log_level="CHATTY",
            )

    def test_rejects_inverted_backoff_bounds(self) -> None:
        with pytest.raises(ValueError, match="max_backoff"):
            Settings(
                discord_token="t",  # type: ignore[arg-type]
                database_url="postgresql+psycopg://x/y",  # type: ignore[arg-type]
                outbox_base_backoff_seconds=100.0,
                outbox_max_backoff_seconds=10.0,
            )

    def test_secrets_do_not_leak_through_repr(self, settings: Settings) -> None:
        text = repr(settings)
        assert "test-token-not-real" not in text
        assert "whmatch:whmatch" not in text


class TestStartupDiagnostics:
    """A first run fails for boring reasons; it should say which one."""

    def test_the_dsn_shown_in_errors_has_no_password(self) -> None:
        from whmatch.__main__ import _safe_dsn

        settings = Settings(
            discord_token="t",  # type: ignore[arg-type]
            database_url="postgresql+psycopg://bob:hunter2@db.example.com:5432/whmatch",  # type: ignore[arg-type]
        )
        shown = _safe_dsn(settings)
        assert "hunter2" not in shown
        assert "bob@db.example.com:5432/whmatch" in shown

    def test_a_passwordless_dsn_is_shown_intact(self) -> None:
        from whmatch.__main__ import _safe_dsn

        settings = Settings(
            discord_token="t",  # type: ignore[arg-type]
            database_url="postgresql+psycopg://postgres@127.0.0.1:5433/whmatch",  # type: ignore[arg-type]
        )
        assert _safe_dsn(settings) == "postgresql+psycopg://postgres@127.0.0.1:5433/whmatch"

    def test_exit_codes_are_distinct(self) -> None:
        # A supervisor should be able to tell "fix your config" from
        # "the database is down" without parsing stderr.
        from whmatch import __main__ as entry

        codes = [
            entry.EXIT_OK,
            entry.EXIT_CONFIG,
            entry.EXIT_AUTH,
            entry.EXIT_DATABASE,
            entry.EXIT_INTENTS,
        ]
        assert len(set(codes)) == len(codes)


class TestCorrelationScope:
    def test_binds_and_restores(self) -> None:
        assert get_correlation_id() is None
        with correlation_scope("abc123"):
            assert get_correlation_id() == "abc123"
            with correlation_scope("nested"):
                assert get_correlation_id() == "nested"
            assert get_correlation_id() == "abc123"
        assert get_correlation_id() is None

    def test_generates_an_id_when_none_is_given(self) -> None:
        with correlation_scope() as cid:
            assert cid
            assert get_correlation_id() == cid


class TestPremiumGate:
    def test_disabled_means_unlimited_not_degraded(self, settings: Settings) -> None:
        # A disabled paywall must not quietly become a free tier.
        gate = PremiumGate(settings)
        assert not gate.enabled
        assert gate.limits() is UNLIMITED

    def test_enabled_without_entitlement_is_the_free_tier(self, settings: Settings) -> None:
        gate = PremiumGate(
            settings.model_copy(update={"premium_enabled": True, "premium_sku_id": 42})
        )
        assert gate.enabled
        assert gate.limits([]) is FREE

    def test_a_matching_entitlement_unlocks_premium(self, settings: Settings) -> None:
        class Entitlement:
            sku_id = 42

            def is_expired(self) -> bool:
                return False

        gate = PremiumGate(
            settings.model_copy(update={"premium_enabled": True, "premium_sku_id": 42})
        )
        assert gate.limits([Entitlement()]) is PREMIUM

    def test_an_expired_entitlement_does_not_unlock(self, settings: Settings) -> None:
        class Expired:
            sku_id = 42

            def is_expired(self) -> bool:
                return True

        gate = PremiumGate(
            settings.model_copy(update={"premium_enabled": True, "premium_sku_id": 42})
        )
        assert gate.limits([Expired()]) is FREE

    def test_another_products_entitlement_does_not_unlock(self, settings: Settings) -> None:
        class Other:
            sku_id = 999

            def is_expired(self) -> bool:
                return False

        gate = PremiumGate(
            settings.model_copy(update={"premium_enabled": True, "premium_sku_id": 42})
        )
        assert gate.limits([Other()]) is FREE

    def test_a_guild_flag_can_grant_premium(self, settings: Settings) -> None:
        gate = PremiumGate(
            settings.model_copy(update={"premium_enabled": True, "premium_sku_id": 42})
        )
        assert gate.limits([], guild_premium_flag=True) is PREMIUM


class TestDeliveryChannelEnum:
    def test_values_are_stable(self) -> None:
        # These strings are persisted in a Postgres ENUM; renaming one is a
        # migration, not a refactor.
        assert [c.value for c in DeliveryChannel] == ["dm", "thread", "channel", "none"]
