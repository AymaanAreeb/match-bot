"""Similarity metrics.

The Jaro-Winkler cases are the canonical published examples; if these drift the
implementation is wrong, not the expectation. The trigram cases are checked
against ``show_trgm``'s documented output, because blocking happens in Postgres
and re-scoring happens here -- a divergence between the two would silently drop
candidates rather than fail loudly.
"""

from __future__ import annotations

import pytest

from whmatch.matching.similarity import (
    blended_similarity,
    jaro,
    jaro_winkler,
    token_similarity,
    trigram_similarity,
    trigrams,
)


class TestTrigrams:
    def test_matches_show_trgm_for_single_word(self) -> None:
        assert trigrams("cat") == {"  c", " ca", "cat", "at "}

    def test_matches_show_trgm_for_multiple_words(self) -> None:
        assert trigrams("foo|bar") == {
            "  f",
            " fo",
            "foo",
            "oo ",
            "  b",
            " ba",
            "bar",
            "ar ",
        }

    def test_single_character_word(self) -> None:
        assert trigrams("a") == {"  a", " a "}

    def test_is_case_insensitive(self) -> None:
        assert trigrams("CAT") == trigrams("cat")

    def test_punctuation_is_a_word_separator(self) -> None:
        assert trigrams("foo-bar") == trigrams("foo bar")

    def test_empty_string_has_no_trigrams(self) -> None:
        assert trigrams("") == frozenset()
        assert trigrams("!!!") == frozenset()


class TestTrigramSimilarity:
    def test_identical_strings_score_one(self) -> None:
        assert trigram_similarity("charizard vmax", "charizard vmax") == 1.0

    def test_word_order_does_not_matter(self) -> None:
        assert trigram_similarity("foo bar", "bar foo") == 1.0

    def test_disjoint_strings_score_zero(self) -> None:
        assert trigram_similarity("abc", "xyz") == 0.0

    def test_two_empty_strings_are_identical(self) -> None:
        assert trigram_similarity("", "") == 1.0

    def test_one_empty_string_is_not_a_match(self) -> None:
        assert trigram_similarity("cat", "") == 0.0

    def test_is_symmetric(self) -> None:
        a, b = "charizard vmax", "charizard vstar"
        assert trigram_similarity(a, b) == pytest.approx(trigram_similarity(b, a))

    def test_is_jaccard_over_trigram_sets(self) -> None:
        a, b = "night", "nacht"
        ta, tb = trigrams(a), trigrams(b)
        expected = len(ta & tb) / len(ta | tb)
        assert trigram_similarity(a, b) == pytest.approx(expected)


class TestJaroWinkler:
    @pytest.mark.parametrize(
        ("a", "b", "expected"),
        [
            ("MARTHA", "MARHTA", 0.9611),
            ("DIXON", "DICKSONX", 0.8133),
            ("DWAYNE", "DUANE", 0.8400),
            ("CRATE", "TRACE", 0.7333),
        ],
    )
    def test_canonical_published_values(self, a: str, b: str, expected: float) -> None:
        assert jaro_winkler(a, b) == pytest.approx(expected, abs=1e-4)

    def test_identical_strings_score_one(self) -> None:
        assert jaro_winkler("abc", "abc") == 1.0

    def test_empty_inputs(self) -> None:
        assert jaro("", "") == 1.0
        assert jaro("abc", "") == 0.0

    def test_prefix_bonus_is_withheld_below_the_boost_threshold(self) -> None:
        # Winkler's rule: a shared prefix is evidence only once the strings
        # already look alike. Pinned to the pair's own Jaro rather than a magic
        # number, so the test states the rule instead of a coincidence.
        a, b = "chair", "chaos"
        base = jaro(a, b)
        assert jaro_winkler(a, b, boost_threshold=base + 0.01) == pytest.approx(base)
        assert jaro_winkler(a, b, boost_threshold=base - 0.01) > base

    def test_prefix_bonus_rewards_a_shared_prefix(self) -> None:
        # Same Jaro, different prefix overlap: the one sharing a prefix wins.
        shared = jaro_winkler("abcdx", "abcdy")
        assert shared > jaro("abcdx", "abcdy")

    def test_is_symmetric(self) -> None:
        assert jaro_winkler("martha", "marhta") == pytest.approx(jaro_winkler("marhta", "martha"))


class TestTokenSimilarity:
    def test_identical_token_sets_score_one(self) -> None:
        assert token_similarity("dragon lance", "dragon lance") == 1.0

    def test_word_order_does_not_matter(self) -> None:
        assert token_similarity("react frontend dev", "dev frontend react") == 1.0

    def test_shared_noun_does_not_imply_a_match(self) -> None:
        # This is the failure whole-string Jaro-Winkler has: it rates these 0.93.
        assert token_similarity("dragon lance", "dragon claw") < 0.6

    def test_extra_descriptor_costs_something_but_not_everything(self) -> None:
        score = token_similarity("charizard vmax alt art", "charizard vmax")
        assert 0.4 < score < 0.9

    def test_empty_inputs(self) -> None:
        assert token_similarity("", "") == 1.0
        assert token_similarity("abc", "") == 0.0


class TestBlendedSimilarity:
    def test_identical_strings_score_one(self) -> None:
        assert blended_similarity("charizard vmax", "charizard vmax") == pytest.approx(1.0)

    def test_case_is_folded_before_comparison(self) -> None:
        assert blended_similarity("Charizard VMAX", "charizard vmax") == pytest.approx(1.0)

    def test_zero_weights_degrade_safely(self) -> None:
        assert (
            blended_similarity(
                "a", "b", trigram_weight=0.0, token_weight=0.0, jaro_winkler_weight=0.0
            )
            == 0.0
        )

    def test_stays_in_range(self) -> None:
        for a, b in [("abc", "xyz"), ("abc", "abc"), ("a b c", "c b a"), ("", "x")]:
            assert 0.0 <= blended_similarity(a, b) <= 1.0

    @pytest.mark.parametrize(
        ("same", "different"),
        [
            (("logo design", "logo designer"), ("logo design", "web design")),
            (
                ("charizard vmax alt art", "charizard vmax alternate art"),
                ("charizard vmax alt art", "blastoise vmax"),
            ),
            (
                ("blue eyes white dragon", "blue-eyes white dragon"),
                ("blue eyes white dragon", "red eyes black dragon"),
            ),
        ],
    )
    def test_ranks_same_item_above_different_item(
        self, same: tuple[str, str], different: tuple[str, str]
    ) -> None:
        assert blended_similarity(*same) > blended_similarity(*different)
