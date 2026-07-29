"""The rule normaliser and set parsing."""

from __future__ import annotations

import pytest

from whmatch.matching.normalize import RuleNormalizer, normalize_token, parse_set
from whmatch.packs.schema import PackConfig


@pytest.fixture
def normalizer() -> RuleNormalizer:
    return RuleNormalizer()


class TestRuleNormalizer:
    def test_lowercases_and_collapses_whitespace(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        assert normalizer.normalize_sync("  Charizard   VMAX  ", minimal_pack).norm == (
            "charizard vmax"
        )

    def test_punctuation_becomes_a_separator(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        assert (
            normalizer.normalize_sync("charizard-vmax (alt art)", minimal_pack).norm
            == "charizard vmax alt art"
        )

    def test_expands_single_word_abbreviations(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        assert normalizer.normalize_sync("charizard NM", minimal_pack).norm == (
            "charizard near mint"
        )

    def test_expands_longest_phrase_first(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        # "rev holo" must win over any single-token rule, leaving no stray "rev".
        result = normalizer.normalize_sync("pikachu rev holo", minimal_pack).norm
        assert result == "pikachu reverse holofoil"

    def test_drops_stopwords(self, normalizer: RuleNormalizer, minimal_pack: PackConfig) -> None:
        assert normalizer.normalize_sync("the black lotus", minimal_pack).norm == "black lotus"

    def test_never_normalises_to_nothing(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        # Every token is a stopword; keeping them beats matching everything.
        assert normalizer.normalize_sync("the", minimal_pack).norm == "the"

    def test_keeps_meaningful_symbols(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        assert normalizer.normalize_sync("C++ and C#", minimal_pack).norm == "c++ and c#"

    def test_preserves_non_ascii_letters(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        assert "pokémon" in normalizer.normalize_sync("Pokémon card", minimal_pack).norm

    def test_empty_input_yields_empty_norm(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        result = normalizer.normalize_sync("   !!!   ", minimal_pack)
        assert result.norm == ""
        assert not result

    def test_is_idempotent(self, normalizer: RuleNormalizer, minimal_pack: PackConfig) -> None:
        once = normalizer.normalize_sync("Charizard VMAX (Alt Art)", minimal_pack).norm
        twice = normalizer.normalize_sync(once, minimal_pack).norm
        assert once == twice

    def test_truncates_to_the_pack_maximum(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        result = normalizer.normalize_sync("word " * 200, minimal_pack)
        assert len(result.norm) <= minimal_pack.validation.name_max_length

    def test_reports_its_source_and_confidence(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        result = normalizer.normalize_sync("charizard", minimal_pack)
        assert result.source == "rule"
        assert result.confidence == 1.0
        assert result.inferred == {}

    def test_tokens_match_the_normalised_string(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        result = normalizer.normalize_sync("Charizard VMAX Alt Art", minimal_pack)
        assert list(result.tokens) == result.norm.split()

    @pytest.mark.asyncio
    async def test_async_interface_matches_sync(
        self, normalizer: RuleNormalizer, minimal_pack: PackConfig
    ) -> None:
        raw = "Charizard NM"
        assert (await normalizer.normalize(raw, minimal_pack)).norm == (
            normalizer.normalize_sync(raw, minimal_pack).norm
        )


class TestNormalizeToken:
    def test_folds_case_and_trims(self) -> None:
        assert normalize_token("  PlayStation  ") == "playstation"

    def test_collapses_internal_whitespace(self) -> None:
        assert normalize_token("Near   Mint") == "near mint"

    def test_keeps_internal_punctuation(self) -> None:
        assert normalize_token("C++") == "c++"


class TestParseSet:
    def test_splits_on_commas(self) -> None:
        assert parse_set("python, rust, go") == ("python", "rust", "go")

    def test_splits_on_mixed_separators(self) -> None:
        assert parse_set("python; rust / go") == ("python", "rust", "go")

    def test_deduplicates_preserving_first_order(self) -> None:
        assert parse_set("rust, python, RUST") == ("rust", "python")

    def test_respects_max_items(self) -> None:
        assert parse_set("a,b,c,d,e", max_items=3) == ("a", "b", "c")

    def test_none_and_empty(self) -> None:
        assert parse_set(None) == ()
        assert parse_set("  ,  ,  ") == ()

    def test_accepts_an_iterable(self) -> None:
        assert parse_set(["Python", "Rust"]) == ("python", "rust")
