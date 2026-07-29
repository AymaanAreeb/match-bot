"""The optional LLM normaliser -- gating, caching, budget and parsing.

No network. The client is a stub, which is the point: every path that could
spend money is reachable and assertable without spending any.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from whmatch.config import Settings
from whmatch.matching.llm import (
    LLMNormalizer,
    TokenBucket,
    build_output_schema,
    cache_key_for,
    needs_llm,
)
from whmatch.matching.normalize import NormalizedText, RuleNormalizer
from whmatch.packs.schema import PackConfig


class StubBlock:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class StubResponse:
    def __init__(self, payload: Any, stop_reason: str = "end_turn") -> None:
        body = payload if isinstance(payload, str) else json.dumps(payload)
        self.content = [StubBlock(body)]
        self.stop_reason = stop_reason


class StubMessages:
    def __init__(self, response: Any) -> None:
        self._response = response
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


class StubClient:
    def __init__(self, response: Any) -> None:
        self.messages = StubMessages(response)


def llm_settings(**overrides: Any) -> Settings:
    return Settings(
        discord_token="t",  # type: ignore[arg-type]
        database_url="postgresql+psycopg://x/y",  # type: ignore[arg-type]
        llm_normalization_enabled=True,
        anthropic_api_key="sk-test",  # type: ignore[arg-type]
        metrics_enabled=False,
        **overrides,
    )


MESSY = "WTS: charizard vmax (alt art) / NM / PSA 9 // 240 obo!!"


class TestNeedsLLM:
    def test_clean_input_does_not_need_the_model(self, minimal_pack: PackConfig) -> None:
        rules = RuleNormalizer()
        raw = "Charizard VMAX"
        assert not needs_llm(raw, rules.normalize_sync(raw, minimal_pack), minimal_pack)

    def test_heavy_punctuation_needs_the_model(self, minimal_pack: PackConfig) -> None:
        rules = RuleNormalizer()
        assert needs_llm(MESSY, rules.normalize_sync(MESSY, minimal_pack), minimal_pack)

    def test_packed_attributes_need_the_model(self, minimal_pack: PackConfig) -> None:
        rules = RuleNormalizer()
        raw = "charizard vmax, near mint, psa 9"
        assert needs_llm(raw, rules.normalize_sync(raw, minimal_pack), minimal_pack)

    def test_empty_input_never_needs_the_model(self, minimal_pack: PackConfig) -> None:
        rules = RuleNormalizer()
        assert not needs_llm("   ", rules.normalize_sync("   ", minimal_pack), minimal_pack)

    def test_a_name_the_rules_gutted_needs_the_model(self, minimal_pack: PackConfig) -> None:
        rules = RuleNormalizer()
        raw = "!!!???***&&&^^^ x"
        assert needs_llm(raw, rules.normalize_sync(raw, minimal_pack), minimal_pack)


class TestCacheKey:
    def test_is_stable_across_whitespace_and_case(self, minimal_pack: PackConfig) -> None:
        assert cache_key_for(minimal_pack, "Charizard  VMAX") == cache_key_for(
            minimal_pack, "charizard vmax"
        )

    def test_changes_with_the_pack_version(self, minimal_pack: PackConfig) -> None:
        bumped = minimal_pack.model_copy(update={"version": 2})
        assert cache_key_for(minimal_pack, "x") != cache_key_for(bumped, "x")

    def test_changes_with_the_category(self, minimal_pack: PackConfig) -> None:
        other = minimal_pack.model_copy(update={"category": "other-pack"})
        assert cache_key_for(minimal_pack, "x") != cache_key_for(other, "x")


class TestOutputSchema:
    def test_is_a_closed_object(self, minimal_pack: PackConfig) -> None:
        schema = build_output_schema(minimal_pack)
        assert schema["additionalProperties"] is False
        assert schema["properties"]["attributes"]["additionalProperties"] is False

    def test_choice_attributes_become_enums(self, collectibles: PackConfig) -> None:
        schema = build_output_schema(collectibles)
        condition = schema["properties"]["attributes"]["properties"]["condition"]
        options = condition["anyOf"]
        assert {"type": "null"} in options
        enum = next(o for o in options if "enum" in o)["enum"]
        assert "Near mint" in enum

    def test_every_attribute_is_nullable(self, collectibles: PackConfig) -> None:
        # The model must be able to say "the text didn't state this" rather
        # than being forced to invent a value.
        schema = build_output_schema(collectibles)
        for spec in schema["properties"]["attributes"]["properties"].values():
            assert {"type": "null"} in spec["anyOf"]

    def test_required_lists_every_attribute(self, collectibles: PackConfig) -> None:
        schema = build_output_schema(collectibles)
        attributes = schema["properties"]["attributes"]
        assert set(attributes["required"]) == set(attributes["properties"])


class TestTokenBucket:
    async def test_allows_up_to_capacity(self) -> None:
        bucket = TokenBucket(capacity=3, per_seconds=60)
        assert all([await bucket.try_acquire() for _ in range(3)])

    async def test_refuses_past_capacity(self) -> None:
        bucket = TokenBucket(capacity=1, per_seconds=60)
        assert await bucket.try_acquire()
        assert not await bucket.try_acquire()

    async def test_refills_over_time(self) -> None:
        bucket = TokenBucket(capacity=2, per_seconds=0.05)
        assert await bucket.try_acquire()
        assert await bucket.try_acquire()
        assert not await bucket.try_acquire()
        await asyncio.sleep(0.08)
        assert await bucket.try_acquire()


class TestLLMNormalizer:
    async def test_disabled_by_default_never_calls_the_model(
        self, minimal_pack: PackConfig
    ) -> None:
        settings = Settings(
            discord_token="t",  # type: ignore[arg-type]
            database_url="postgresql+psycopg://x/y",  # type: ignore[arg-type]
            metrics_enabled=False,
        )
        client = StubClient(StubResponse({"name": "x", "attributes": {}, "confidence": 1.0}))
        normalizer = LLMNormalizer(settings, client=client)
        result = await normalizer.normalize(MESSY, minimal_pack)
        assert result.source == "rule"
        assert client.messages.calls == []

    async def test_clean_input_never_calls_the_model(self, minimal_pack: PackConfig) -> None:
        client = StubClient(StubResponse({"name": "x", "attributes": {}, "confidence": 1.0}))
        normalizer = LLMNormalizer(llm_settings(), client=client)
        result = await normalizer.normalize("Charizard VMAX", minimal_pack)
        assert result.source == "rule"
        assert client.messages.calls == []

    async def test_messy_input_uses_the_model(self, minimal_pack: PackConfig) -> None:
        client = StubClient(
            StubResponse(
                {
                    "name": "Charizard VMAX Alt Art",
                    "attributes": {"condition": "Near mint", "grade": 9},
                    "confidence": 0.9,
                }
            )
        )
        normalizer = LLMNormalizer(llm_settings(), client=client)
        result = await normalizer.normalize(MESSY, minimal_pack)
        assert result.source == "llm"
        assert result.norm == "charizard vmax alt art"
        assert result.inferred == {"condition": "Near mint", "grade": 9}
        assert len(client.messages.calls) == 1

    async def test_the_model_name_is_canonicalised_by_the_rules(
        self, minimal_pack: PackConfig
    ) -> None:
        # Otherwise an LLM-touched listing would be indexed differently from a
        # rule-only one and silently fail to block against it.
        client = StubClient(
            StubResponse({"name": "  Charizard-VMAX!!  ", "attributes": {}, "confidence": 0.9})
        )
        normalizer = LLMNormalizer(llm_settings(), client=client)
        result = await normalizer.normalize(MESSY, minimal_pack)
        assert result.norm == "charizard vmax"

    async def test_the_second_call_is_served_from_cache(self, minimal_pack: PackConfig) -> None:
        client = StubClient(
            StubResponse({"name": "Charizard VMAX", "attributes": {}, "confidence": 0.9})
        )
        normalizer = LLMNormalizer(llm_settings(), client=client)
        await normalizer.normalize(MESSY, minimal_pack)
        await normalizer.normalize(MESSY, minimal_pack)
        assert len(client.messages.calls) == 1

    async def test_budget_exhaustion_degrades_to_rules(self, minimal_pack: PackConfig) -> None:
        client = StubClient(
            StubResponse({"name": "Charizard VMAX", "attributes": {}, "confidence": 0.9})
        )
        normalizer = LLMNormalizer(llm_settings(llm_max_calls_per_minute=1), client=client)
        await normalizer.normalize(MESSY, minimal_pack)
        result = await normalizer.normalize(MESSY + " second", minimal_pack)
        assert result.source == "rule"
        assert len(client.messages.calls) == 1

    async def test_low_confidence_falls_back_to_rules(self, minimal_pack: PackConfig) -> None:
        client = StubClient(
            StubResponse({"name": "Something else", "attributes": {}, "confidence": 0.1})
        )
        normalizer = LLMNormalizer(llm_settings(), client=client)
        result = await normalizer.normalize(MESSY, minimal_pack)
        assert result.source == "rule"

    async def test_a_refusal_falls_back_to_rules(self, minimal_pack: PackConfig) -> None:
        client = StubClient(
            StubResponse({"name": "x", "attributes": {}, "confidence": 1.0}, stop_reason="refusal")
        )
        normalizer = LLMNormalizer(llm_settings(), client=client)
        assert (await normalizer.normalize(MESSY, minimal_pack)).source == "rule"

    async def test_truncation_falls_back_to_rules(self, minimal_pack: PackConfig) -> None:
        client = StubClient(StubResponse({"name": "x"}, stop_reason="max_tokens"))
        normalizer = LLMNormalizer(llm_settings(), client=client)
        assert (await normalizer.normalize(MESSY, minimal_pack)).source == "rule"

    async def test_malformed_json_falls_back_to_rules(self, minimal_pack: PackConfig) -> None:
        client = StubClient(StubResponse("{not json"))
        normalizer = LLMNormalizer(llm_settings(), client=client)
        assert (await normalizer.normalize(MESSY, minimal_pack)).source == "rule"

    async def test_a_transport_failure_falls_back_to_rules(self, minimal_pack: PackConfig) -> None:
        client = StubClient(RuntimeError("network is down"))
        normalizer = LLMNormalizer(llm_settings(), client=client)
        assert (await normalizer.normalize(MESSY, minimal_pack)).source == "rule"

    async def test_hallucinated_attributes_are_discarded(self, minimal_pack: PackConfig) -> None:
        client = StubClient(
            StubResponse(
                {
                    "name": "Charizard VMAX",
                    "attributes": {
                        "condition": "Pristine",  # not in the pack's vocabulary
                        "grade": 99,  # outside min/max
                        "invented": "value",  # not an attribute at all
                        "foil": True,  # legitimate
                    },
                    "confidence": 0.95,
                }
            )
        )
        normalizer = LLMNormalizer(llm_settings(), client=client)
        result = await normalizer.normalize(MESSY, minimal_pack)
        assert result.inferred == {"foil": True}

    async def test_a_durable_cache_hit_skips_the_model(self, minimal_pack: PackConfig) -> None:
        class SeededCache:
            def __init__(self) -> None:
                self.writes = 0

            async def get(self, cache_key: str) -> NormalizedText | None:
                return NormalizedText(raw=MESSY, norm="charizard vmax", source="llm-cache")

            async def put(self, *args: Any, **kwargs: Any) -> None:
                self.writes += 1

        client = StubClient(StubResponse({"name": "x", "attributes": {}, "confidence": 1.0}))
        cache = SeededCache()
        normalizer = LLMNormalizer(llm_settings(), client=client, cache=cache)
        result = await normalizer.normalize(MESSY, minimal_pack)
        assert result.source == "llm-cache"
        assert client.messages.calls == []
        assert cache.writes == 0

    async def test_a_cache_write_failure_does_not_break_ingest(
        self, minimal_pack: PackConfig
    ) -> None:
        class BrokenCache:
            async def get(self, cache_key: str) -> NormalizedText | None:
                return None

            async def put(self, *args: Any, **kwargs: Any) -> None:
                raise RuntimeError("database is gone")

        client = StubClient(
            StubResponse({"name": "Charizard VMAX", "attributes": {}, "confidence": 0.9})
        )
        normalizer = LLMNormalizer(llm_settings(), client=client, cache=BrokenCache())
        result = await normalizer.normalize(MESSY, minimal_pack)
        assert result.source == "llm"

    async def test_request_uses_the_configured_model_and_effort(
        self, minimal_pack: PackConfig
    ) -> None:
        client = StubClient(
            StubResponse({"name": "Charizard VMAX", "attributes": {}, "confidence": 0.9})
        )
        settings = llm_settings(llm_model="claude-opus-5", llm_effort="low")
        normalizer = LLMNormalizer(settings, client=client)
        await normalizer.normalize(MESSY, minimal_pack)

        call = client.messages.calls[0]
        assert call["model"] == "claude-opus-5"
        assert call["output_config"]["effort"] == "low"
        assert call["output_config"]["format"]["type"] == "json_schema"


class TestSettingsGuard:
    def test_enabling_the_llm_without_a_key_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
            Settings(
                discord_token="t",  # type: ignore[arg-type]
                database_url="postgresql+psycopg://x/y",  # type: ignore[arg-type]
                llm_normalization_enabled=True,
                anthropic_api_key=None,
            )
