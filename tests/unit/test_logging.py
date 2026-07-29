"""Logging configuration.

These tests exist because ``configure_logging`` was, for a while, only ever
called by the real entry points -- so a processor/factory mismatch that crashed
on the *first log line* got all the way to a manual run before anything noticed.
Emitting an actual record is the whole point here.
"""

from __future__ import annotations

import json

import pytest
import structlog

from whmatch.logging_config import (
    configure_logging,
    correlation_scope,
    get_logger,
)


@pytest.fixture(autouse=True)
def _restore_structlog():
    yield
    structlog.reset_defaults()


class TestConfigureLogging:
    def test_json_output_emits_one_parseable_object(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        configure_logging(level="INFO", json_output=True)
        get_logger("whmatch.test").info("thing.happened", listing_id=7)

        line = capsys.readouterr().out.strip()
        record = json.loads(line)
        assert record["event"] == "thing.happened"
        assert record["listing_id"] == 7
        assert record["level"] == "info"
        assert record["logger"] == "whmatch.test"
        assert "timestamp" in record

    def test_console_output_does_not_raise(self, capsys: pytest.CaptureFixture[str]) -> None:
        # The console renderer takes a different path through the processor
        # chain; it broke independently of the JSON one.
        configure_logging(level="INFO", json_output=False)
        get_logger("whmatch.test").info("thing.happened", listing_id=7)
        assert "thing.happened" in capsys.readouterr().out

    def test_a_logger_without_a_name_still_works(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="INFO", json_output=True)
        get_logger().info("anonymous.event")
        assert json.loads(capsys.readouterr().out.strip())["event"] == "anonymous.event"

    def test_is_idempotent(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="INFO", json_output=True)
        configure_logging(level="INFO", json_output=True)
        get_logger("whmatch.test").info("still.works")
        assert capsys.readouterr().out.count("still.works") == 1

    def test_level_filtering_applies(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="WARNING", json_output=True)
        log = get_logger("whmatch.test")
        log.info("suppressed")
        log.warning("emitted")
        out = capsys.readouterr().out
        assert "suppressed" not in out
        assert "emitted" in out

    def test_an_unknown_level_is_rejected(self) -> None:
        with pytest.raises(KeyError):
            configure_logging(level="CHATTY", json_output=True)

    def test_exceptions_are_rendered(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="INFO", json_output=True)
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            get_logger("whmatch.test").exception("it.failed")
        record = json.loads(capsys.readouterr().out.strip())
        assert "boom" in record["exception"]


class TestRedaction:
    @pytest.mark.parametrize(
        "key", ["token", "discord_token", "database_url", "dsn", "api_key", "password"]
    )
    def test_secrets_never_reach_the_stream(
        self, capsys: pytest.CaptureFixture[str], key: str
    ) -> None:
        configure_logging(level="INFO", json_output=True)
        get_logger("whmatch.test").info("startup", **{key: "super-secret-value"})

        out = capsys.readouterr().out
        assert "super-secret-value" not in out
        assert json.loads(out.strip())[key] == "<redacted>"

    def test_redaction_is_case_insensitive(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="INFO", json_output=True)
        get_logger("whmatch.test").info("startup", DISCORD_TOKEN="super-secret-value")
        assert "super-secret-value" not in capsys.readouterr().out

    def test_ordinary_fields_are_untouched(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="INFO", json_output=True)
        get_logger("whmatch.test").info("startup", guild_id=123, category="cards")
        record = json.loads(capsys.readouterr().out.strip())
        assert record["guild_id"] == 123
        assert record["category"] == "cards"


class TestCorrelationId:
    def test_is_stamped_on_every_line_in_scope(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="INFO", json_output=True)
        with correlation_scope("trace-abc"):
            get_logger("whmatch.test").info("first")
            get_logger("whmatch.other").info("second")

        records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [r["correlation_id"] for r in records] == ["trace-abc", "trace-abc"]

    def test_is_absent_outside_a_scope(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging(level="INFO", json_output=True)
        get_logger("whmatch.test").info("unscoped")
        assert "correlation_id" not in json.loads(capsys.readouterr().out.strip())
