"""Parsing the free-text `details:` option."""

from __future__ import annotations

import pytest

from whmatch.bot.parsing import describe_details_syntax, parse_details
from whmatch.enums import Side
from whmatch.errors import ValidationError
from whmatch.packs.schema import PackConfig


class TestParseDetails:
    def test_empty_input_yields_nothing(self, collectibles: PackConfig) -> None:
        assert parse_details(collectibles, Side.HAVE, None) == {}
        assert parse_details(collectibles, Side.HAVE, "   ") == {}

    def test_parses_equals_pairs(self, collectibles: PackConfig) -> None:
        result = parse_details(collectibles, Side.HAVE, "condition=Near mint; grader=PSA")
        assert result == {"condition": "Near mint", "grader": "PSA"}

    def test_parses_colon_pairs(self, collectibles: PackConfig) -> None:
        assert parse_details(collectibles, Side.HAVE, "condition: Near mint") == {
            "condition": "Near mint"
        }

    def test_newlines_separate_pairs(self, collectibles: PackConfig) -> None:
        result = parse_details(collectibles, Side.HAVE, "condition=Mint\ngrader=PSA")
        assert result == {"condition": "Mint", "grader": "PSA"}

    def test_commas_stay_inside_a_value(self, freelance: PackConfig) -> None:
        # A skills list is one value; splitting on commas would shred it.
        result = parse_details(freelance, Side.HAVE, "skills=python, rust, go")
        assert result == {"skills": "python, rust, go"}

    def test_matches_on_the_human_label(self, collectibles: PackConfig) -> None:
        assert parse_details(collectibles, Side.HAVE, "Grading service=PSA") == {"grader": "PSA"}

    def test_key_matching_ignores_case_and_punctuation(self, collectibles: PackConfig) -> None:
        assert parse_details(collectibles, Side.HAVE, "Set_Name = Base Set") == {
            "set_name": "Base Set"
        }

    def test_unknown_key_is_rejected_with_guidance(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError) as exc:
            parse_details(collectibles, Side.HAVE, "nonsense=x")
        assert "isn't a field here" in exc.value.user_message
        assert "Condition" in exc.value.user_message

    def test_malformed_fragment_is_rejected(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError) as exc:
            parse_details(collectibles, Side.HAVE, "just some words")
        assert "key=value" in exc.value.user_message

    def test_empty_values_are_dropped(self, collectibles: PackConfig) -> None:
        assert parse_details(collectibles, Side.HAVE, "condition=;grader=PSA") == {"grader": "PSA"}

    def test_trailing_separators_are_tolerated(self, collectibles: PackConfig) -> None:
        assert parse_details(collectibles, Side.HAVE, "grader=PSA;;") == {"grader": "PSA"}

    def test_values_containing_equals_survive(self, collectibles: PackConfig) -> None:
        assert parse_details(collectibles, Side.HAVE, "set_name=A=B") == {"set_name": "A=B"}


class TestDescribeDetailsSyntax:
    def test_builds_an_example_from_the_pack(self, collectibles: PackConfig) -> None:
        example = describe_details_syntax(collectibles, Side.HAVE)
        assert "=" in example
        # Every key in the example must round-trip through the parser.
        parse_details(collectibles, Side.HAVE, example)

    def test_handles_a_pack_with_no_attributes(self) -> None:
        pack = PackConfig.from_json({"category": "bare-pack", "display_name": "Bare"})
        assert describe_details_syntax(pack, Side.HAVE) == "key=value"
