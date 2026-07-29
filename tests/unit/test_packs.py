"""Niche-pack schema, loading and input validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError as PydanticValidationError

from whmatch.enums import Side
from whmatch.errors import ConfigError, ValidationError
from whmatch.packs.registry import PackRegistry, load_builtin_packs, load_pack_file
from whmatch.packs.schema import PackConfig
from whmatch.packs.validation import validate_attributes, validate_listing

BUILTIN_DIR = Path(__file__).resolve().parents[2] / "src" / "whmatch" / "packs" / "builtin"


class TestBuiltinPacks:
    def test_all_bundled_packs_validate(self) -> None:
        packs = load_builtin_packs(BUILTIN_DIR)
        assert {p.category for p in packs} == {
            "gaming-items",
            "collectibles-graded",
            "freelance-gigs",
        }

    def test_round_trip_through_json(self, builtin_packs: dict[str, PackConfig]) -> None:
        for pack in builtin_packs.values():
            assert PackConfig.from_json(pack.to_json()) == pack

    def test_prompted_attributes_fit_the_command_budget(
        self, builtin_packs: dict[str, PackConfig]
    ) -> None:
        for pack in builtin_packs.values():
            prompted = [a for a in pack.attributes if a.prompt_on_command]
            assert len(prompted) <= 20, pack.category

    def test_choice_lists_fit_discords_limit(self, builtin_packs: dict[str, PackConfig]) -> None:
        for pack in builtin_packs.values():
            for attr in pack.attributes:
                if attr.choices and attr.prompt_on_command:
                    assert len(attr.choices) <= 25, f"{pack.category}.{attr.key}"

    def test_descriptions_fit_discords_option_limit(
        self, builtin_packs: dict[str, PackConfig]
    ) -> None:
        for pack in builtin_packs.values():
            for attr in pack.attributes:
                assert len(attr.description) <= 100, f"{pack.category}.{attr.key}"

    def test_every_pack_carries_a_scam_warning(self, builtin_packs: dict[str, PackConfig]) -> None:
        for pack in builtin_packs.values():
            assert pack.safety.scam_warning.strip(), pack.category

    def test_gate_fields_carry_little_evidence(self, builtin_packs: dict[str, PackConfig]) -> None:
        # A gate field agrees on nearly every *blocked* non-match too, so its u
        # is near 1 and its evidential weight should be near 0. Over-weighting
        # gates is the classic way to swamp the identifying field.
        for pack in builtin_packs.values():
            for attr in pack.attributes:
                if attr.gate:
                    assert attr.weight <= 1.0, f"{pack.category}.{attr.key}"

    def test_the_name_dominates_the_evidence_budget(
        self, builtin_packs: dict[str, PackConfig]
    ) -> None:
        # The name is the identifier. If the corroborating fields can outvote
        # it, two different items with identical metadata become a match.
        for pack in builtin_packs.values():
            others = (
                sum(a.weight for a in pack.attributes) + pack.price.weight + pack.quantity.weight
            )
            assert pack.name.weight >= others / 2, pack.category


class TestSchemaValidation:
    def test_rejects_unknown_keys(self) -> None:
        with pytest.raises(PydanticValidationError):
            PackConfig.from_json({"category": "x-pack", "display_name": "X", "nonsense": True})

    def test_rejects_a_bad_category_slug(self) -> None:
        with pytest.raises(PydanticValidationError, match="kebab-case"):
            PackConfig.from_json({"category": "Not A Slug", "display_name": "X"})

    def test_rejects_duplicate_attribute_keys(self) -> None:
        with pytest.raises(PydanticValidationError, match="duplicate"):
            PackConfig.from_json(
                {
                    "category": "x-pack",
                    "display_name": "X",
                    "attributes": [
                        {"key": "a", "label": "A"},
                        {"key": "a", "label": "A again"},
                    ],
                }
            )

    def test_rejects_attributes_shadowing_core_fields(self) -> None:
        with pytest.raises(PydanticValidationError, match="shadow"):
            PackConfig.from_json(
                {
                    "category": "x-pack",
                    "display_name": "X",
                    "attributes": [{"key": "price", "label": "Price"}],
                }
            )

    def test_ordinal_requires_ordered_choices(self) -> None:
        with pytest.raises(PydanticValidationError, match=r"ordered"):
            PackConfig.from_json(
                {
                    "category": "x-pack",
                    "display_name": "X",
                    "attributes": [{"key": "cond", "label": "C", "mode": "ordinal"}],
                }
            )

    def test_numeric_requires_a_tolerance(self) -> None:
        with pytest.raises(PydanticValidationError, match="tolerance"):
            PackConfig.from_json(
                {
                    "category": "x-pack",
                    "display_name": "X",
                    "attributes": [
                        {
                            "key": "g",
                            "label": "G",
                            "type": "number",
                            "mode": "numeric",
                            "tolerance": 0,
                            "tolerance_pct": 0,
                        }
                    ],
                }
            )

    def test_name_metric_weights_must_sum_to_one(self) -> None:
        with pytest.raises(PydanticValidationError, match=r"equal 1\.0"):
            PackConfig.from_json(
                {
                    "category": "x-pack",
                    "display_name": "X",
                    "name": {"trigram_weight": 0.9, "token_weight": 0.9},
                }
            )

    def test_thresholds_must_be_ordered(self) -> None:
        with pytest.raises(PydanticValidationError, match="possible_match"):
            PackConfig.from_json(
                {
                    "category": "x-pack",
                    "display_name": "X",
                    "thresholds": {"auto_notify": 0.5, "possible_match": 0.9},
                }
            )

    def test_ordinal_index_lookup_is_case_insensitive(self, minimal_pack: PackConfig) -> None:
        condition = minimal_pack.attribute_map["condition"]
        assert condition.ordinal_index("near mint") == condition.ordinal_index("Near Mint")
        assert condition.ordinal_index("nonexistent") is None


class TestPackLoading:
    def test_bad_json_names_the_file(self, tmp_path: Path) -> None:
        broken = tmp_path / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        with pytest.raises(ConfigError, match=r"broken\.json"):
            load_pack_file(broken)

    def test_invalid_pack_names_the_file(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.json"
        bad.write_text(json.dumps({"category": "x"}), encoding="utf-8")
        with pytest.raises(ConfigError, match=r"bad\.json"):
            load_pack_file(bad)

    def test_missing_directory_is_not_an_error(self, tmp_path: Path) -> None:
        assert load_builtin_packs(tmp_path / "nope") == []


class TestPackRegistry:
    def test_get_missing_category_raises(self) -> None:
        from whmatch.errors import PackNotFoundError

        registry = PackRegistry()
        with pytest.raises(PackNotFoundError):
            registry.get("nope")
        assert registry.try_get("nope") is None

    def test_put_and_list(self, minimal_pack: PackConfig) -> None:
        registry = PackRegistry()
        registry.put(minimal_pack)
        assert minimal_pack.category in registry
        assert registry.categories() == [minimal_pack.category]
        assert len(registry) == 1
        registry.clear()
        assert len(registry) == 0


class TestListingValidation:
    def test_accepts_a_clean_listing(self, collectibles: PackConfig) -> None:
        result = validate_listing(
            collectibles,
            side=Side.HAVE,
            name="  Charizard   VMAX ",
            price="240.005",
            quantity=2,
            notes="  mint sleeve  ",
            attributes={"condition": "near mint", "grader": "psa", "grade": "9"},
        )
        assert result.name == "Charizard VMAX"
        assert str(result.price) == "240.01"
        assert result.notes == "mint sleeve"
        # Choice values snap to the pack's own spelling.
        assert result.attributes["condition"] == "Near mint"
        assert result.attributes["grader"] == "PSA"
        assert result.attributes["grade"] == 9.0

    def test_strips_zero_width_characters(self, collectibles: PackConfig) -> None:
        # Zero-width joiners make two visually identical listings compare
        # unequal, and can hide a prohibited term from the substring check.
        sneaky = "char" + chr(0x200B) + "izard" + chr(0xFEFF) + " vmax"
        result = validate_listing(
            collectibles,
            side=Side.HAVE,
            name=sneaky,
            attributes={"condition": "Near mint"},
        )
        assert result.name == "charizard vmax"

    def test_hidden_characters_cannot_smuggle_a_prohibited_term(
        self, collectibles: PackConfig
    ) -> None:
        with pytest.raises(ValidationError):
            validate_listing(
                collectibles,
                side=Side.HAVE,
                name="Charizard",
                notes="pass" + chr(0x200B) + "word please",
                attributes={"condition": "Near mint"},
            )

    def test_rejects_a_short_name(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError, match="shorter"):
            validate_listing(collectibles, side=Side.HAVE, name="x")

    def test_rejects_a_long_name(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError, match="longer"):
            validate_listing(collectibles, side=Side.HAVE, name="x" * 500)

    def test_rejects_prohibited_terms(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError) as exc:
            validate_listing(
                collectibles, side=Side.HAVE, name="Charizard VMAX", notes="dm me your password"
            )
        assert "credential" in exc.value.user_message

    def test_prohibited_check_is_case_insensitive(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError):
            validate_listing(collectibles, side=Side.HAVE, name="SELLING ACCOUNT cheap")

    def test_rejects_a_negative_price(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError, match="negative"):
            validate_listing(collectibles, side=Side.HAVE, name="Charizard", price=-1)

    def test_rejects_a_non_numeric_price(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError, match="not a number"):
            validate_listing(collectibles, side=Side.HAVE, name="Charizard", price="free")

    def test_rejects_a_price_above_the_pack_maximum(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError, match="above"):
            validate_listing(collectibles, side=Side.HAVE, name="Charizard", price=10_000_000)

    def test_rejects_a_quantity_below_one(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError, match="below 1"):
            validate_listing(collectibles, side=Side.HAVE, name="Charizard", quantity=0)

    def test_rejects_a_missing_required_attribute(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError) as exc:
            validate_listing(collectibles, side=Side.HAVE, name="Charizard", attributes={})
        assert "Condition" in exc.value.user_message

    def test_rejects_a_value_outside_the_choice_list(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError) as exc:
            validate_listing(
                collectibles,
                side=Side.HAVE,
                name="Charizard",
                attributes={"condition": "Near mint", "grader": "Nonexistent"},
            )
        assert "must be one of" in exc.value.user_message

    def test_rejects_a_numeric_attribute_out_of_range(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError, match="above maximum"):
            validate_listing(
                collectibles,
                side=Side.HAVE,
                name="Charizard",
                attributes={"condition": "Near mint", "grade": 99},
            )

    def test_drops_unknown_attribute_keys(self, collectibles: PackConfig) -> None:
        result = validate_listing(
            collectibles,
            side=Side.HAVE,
            name="Charizard",
            attributes={"condition": "Near mint", "not_a_field": "x"},
        )
        assert "not_a_field" not in result.attributes

    def test_set_attributes_are_normalised_and_deduplicated(self, freelance: PackConfig) -> None:
        result = validate_attributes(freelance, Side.HAVE, {"skills": "Python, rust, PYTHON, go"})
        assert result["skills"] == "python, rust, go"

    def test_empty_set_attribute_is_rejected(self, freelance: PackConfig) -> None:
        with pytest.raises(ValidationError, match="empty set"):
            validate_attributes(freelance, Side.HAVE, {"skills": " , , "})

    def test_boolean_coercion(self, collectibles: PackConfig) -> None:
        result = validate_attributes(
            collectibles,
            Side.HAVE,
            {"condition": "Near mint", "first_edition": "yes"},
        )
        assert result["first_edition"] is True

    def test_rejects_a_bad_boolean(self, collectibles: PackConfig) -> None:
        with pytest.raises(ValidationError, match="boolean"):
            validate_attributes(
                collectibles, Side.HAVE, {"condition": "Near mint", "first_edition": "maybe"}
            )
