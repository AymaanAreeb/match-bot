"""Fellegi-Sunter scoring.

The scenario table at the bottom is the calibration contract for the shipped
packs: it is what stops a weight tweak from quietly turning "Charizard VMAX"
and "Blastoise VMAX" back into an automatic match.
"""

from __future__ import annotations

import math

import pytest

from whmatch.enums import MatchDecision, Side
from whmatch.matching.normalize import RuleNormalizer
from whmatch.matching.scoring import (
    ListingView,
    agreement_weights,
    posterior_probability,
    score_pair,
)
from whmatch.packs.schema import PackConfig


def view(side: Side, name: str, /, **kwargs: object) -> ListingView:
    return ListingView(
        listing_id=kwargs.pop("listing_id", 1 if side is Side.HAVE else 2),  # type: ignore[arg-type]
        user_id=kwargs.pop("user_id", 11 if side is Side.HAVE else 22),  # type: ignore[arg-type]
        side=side,
        category="test-pack",
        name_norm=name,
        name_raw=name,
        **kwargs,  # type: ignore[arg-type]
    )


class TestAgreementWeights:
    def test_agreement_weight_equals_the_configured_bits(self) -> None:
        agree, _ = agreement_weights(4.0)
        assert agree == pytest.approx(4.0)

    def test_disagreement_weight_is_negative(self) -> None:
        _, disagree = agreement_weights(4.0)
        assert disagree < 0

    def test_zero_weight_contributes_nothing_either_way(self) -> None:
        assert agreement_weights(0.0) == (0.0, 0.0)

    def test_higher_m_makes_disagreement_more_damning(self) -> None:
        _, lenient = agreement_weights(6.0, 0.95)
        _, strict = agreement_weights(6.0, 0.999)
        assert strict < lenient

    def test_weights_stay_finite_at_the_extremes(self) -> None:
        for weight in (0.001, 1.0, 20.0):
            for m in (0.5, 0.95, 1.0):
                agree, disagree = agreement_weights(weight, m)
                assert math.isfinite(agree)
                assert math.isfinite(disagree)


class TestPosteriorProbability:
    def test_zero_evidence_returns_the_prior(self) -> None:
        assert posterior_probability(0.0, 0.15) == pytest.approx(0.15)

    def test_is_monotonic_in_evidence(self) -> None:
        low = posterior_probability(1.0, 0.15)
        high = posterior_probability(5.0, 0.15)
        assert low < high

    def test_saturates_without_overflowing(self) -> None:
        assert posterior_probability(10_000.0, 0.15) == pytest.approx(1.0)
        assert posterior_probability(-10_000.0, 0.15) == pytest.approx(0.0)

    def test_stays_a_probability(self) -> None:
        for bits in (-50, -1, 0, 1, 50):
            assert 0.0 <= posterior_probability(bits, 0.05) <= 1.0


class TestArgumentOrder:
    def test_rejects_a_reversed_pair(self, minimal_pack: PackConfig) -> None:
        have = view(Side.HAVE, "sword")
        want = view(Side.WANT, "sword")
        with pytest.raises(ValueError, match="expects"):
            score_pair(want, have, minimal_pack)  # type: ignore[arg-type]


class TestNameField:
    def test_identical_names_agree_fully(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "black lotus"), view(Side.WANT, "black lotus"), minimal_pack
        )
        name = next(f for f in result.fields if f.field == "name")
        assert name.agreement == pytest.approx(1.0)

    def test_unrelated_names_disagree(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "black lotus"), view(Side.WANT, "goblin guide"), minimal_pack
        )
        name = next(f for f in result.fields if f.field == "name")
        assert name.agreement == pytest.approx(0.0)
        assert name.bits < 0

    def test_missing_name_carries_no_evidence(self, minimal_pack: PackConfig) -> None:
        result = score_pair(view(Side.HAVE, ""), view(Side.WANT, "sword"), minimal_pack)
        name = next(f for f in result.fields if f.field == "name")
        assert name.agreement is None
        assert name.bits == 0.0


class TestPriceField:
    def test_asking_under_the_ceiling_agrees_fully(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", price=80.0),
            view(Side.WANT, "sword", price=100.0),
            minimal_pack,
        )
        price = next(f for f in result.fields if f.field == "price")
        assert price.agreement == pytest.approx(1.0)

    def test_slightly_over_decays_within_the_band(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", price=105.0),
            view(Side.WANT, "sword", price=100.0),
            minimal_pack,
        )
        price = next(f for f in result.fields if f.field == "price")
        assert 0.0 < (price.agreement or 0.0) < 1.0

    def test_far_over_the_band_disagrees(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", price=1000.0),
            view(Side.WANT, "sword", price=100.0),
            minimal_pack,
        )
        price = next(f for f in result.fields if f.field == "price")
        assert price.agreement == pytest.approx(0.0)

    def test_one_sided_price_carries_no_evidence(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", price=80.0), view(Side.WANT, "sword"), minimal_pack
        )
        price = next(f for f in result.fields if f.field == "price")
        assert price.agreement is None

    def test_price_gate_rejects_when_enabled(self, minimal_pack: PackConfig) -> None:
        gated = minimal_pack.model_copy(
            update={"price": minimal_pack.price.model_copy(update={"gate": True})}
        )
        result = score_pair(
            view(Side.HAVE, "sword", price=1000.0),
            view(Side.WANT, "sword", price=100.0),
            gated,
        )
        assert result.gate_failed == "price"
        assert result.decision is MatchDecision.NON_MATCH
        assert result.score == 0.0


class TestQuantityField:
    def test_sufficient_stock_agrees(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "arrow", quantity=10),
            view(Side.WANT, "arrow", quantity=4),
            minimal_pack,
        )
        quantity = next(f for f in result.fields if f.field == "quantity")
        assert quantity.agreement == pytest.approx(1.0)

    def test_partial_fill_is_partial_agreement(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "arrow", quantity=2),
            view(Side.WANT, "arrow", quantity=4),
            minimal_pack,
        )
        quantity = next(f for f in result.fields if f.field == "quantity")
        assert quantity.agreement == pytest.approx(0.5)

    def test_quantity_gate_rejects_partial_fills(self, minimal_pack: PackConfig) -> None:
        gated = minimal_pack.model_copy(
            update={"quantity": minimal_pack.quantity.model_copy(update={"gate": True})}
        )
        result = score_pair(
            view(Side.HAVE, "arrow", quantity=2),
            view(Side.WANT, "arrow", quantity=4),
            gated,
        )
        assert result.gate_failed == "quantity"


class TestAttributeModes:
    def test_exact_gate_short_circuits_everything(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", attributes={"game": "Skyrim"}),
            view(Side.WANT, "sword", attributes={"game": "Oblivion"}),
            minimal_pack,
        )
        assert result.gate_failed == "game"
        assert result.score == 0.0
        assert result.weight_bits == -math.inf

    def test_exact_match_is_case_insensitive(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", attributes={"game": "skyrim"}),
            view(Side.WANT, "sword", attributes={"game": "Skyrim"}),
            minimal_pack,
        )
        assert result.gate_failed is None

    def test_ordinal_want_at_least_accepts_better(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", attributes={"condition": "Mint"}),
            view(Side.WANT, "sword", attributes={"condition": "Good"}),
            minimal_pack,
        )
        condition = next(f for f in result.fields if f.field == "condition")
        assert condition.agreement == pytest.approx(1.0)

    def test_ordinal_one_grade_short_is_partial(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", attributes={"condition": "Good"}),
            view(Side.WANT, "sword", attributes={"condition": "Near mint"}),
            minimal_pack,
        )
        condition = next(f for f in result.fields if f.field == "condition")
        assert condition.agreement == pytest.approx(0.0)

    def test_ordinal_value_outside_the_vocabulary_carries_no_evidence(
        self, minimal_pack: PackConfig
    ) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", attributes={"condition": "Pristine"}),
            view(Side.WANT, "sword", attributes={"condition": "Mint"}),
            minimal_pack,
        )
        condition = next(f for f in result.fields if f.field == "condition")
        assert condition.agreement is None

    def test_numeric_want_at_least(self, minimal_pack: PackConfig) -> None:
        better = score_pair(
            view(Side.HAVE, "sword", attributes={"grade": 10}),
            view(Side.WANT, "sword", attributes={"grade": 9}),
            minimal_pack,
        )
        worse = score_pair(
            view(Side.HAVE, "sword", attributes={"grade": 7}),
            view(Side.WANT, "sword", attributes={"grade": 9}),
            minimal_pack,
        )
        assert next(f for f in better.fields if f.field == "grade").agreement == 1.0
        assert next(f for f in worse.fields if f.field == "grade").agreement == 0.0

    def test_numeric_accepts_strings(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "sword", attributes={"grade": "9.5"}),
            view(Side.WANT, "sword", attributes={"grade": "9"}),
            minimal_pack,
        )
        assert next(f for f in result.fields if f.field == "grade").agreement == 1.0

    def test_set_overlap_measures_want_coverage(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "gig", attributes={"skills": "python, rust"}),
            view(Side.WANT, "gig", attributes={"skills": "python, rust, go, sql"}),
            minimal_pack,
        )
        skills = next(f for f in result.fields if f.field == "skills")
        assert skills.agreement == pytest.approx(0.5)

    def test_set_overlap_full_coverage(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "gig", attributes={"skills": "python, rust, extra"}),
            view(Side.WANT, "gig", attributes={"skills": "python, rust"}),
            minimal_pack,
        )
        skills = next(f for f in result.fields if f.field == "skills")
        assert skills.agreement == pytest.approx(1.0)

    def test_boolean_attributes(self, minimal_pack: PackConfig) -> None:
        agree = score_pair(
            view(Side.HAVE, "card", attributes={"foil": True}),
            view(Side.WANT, "card", attributes={"foil": "yes"}),
            minimal_pack,
        )
        assert next(f for f in agree.fields if f.field == "foil").agreement == 1.0

    def test_fuzzy_attribute_uses_name_metrics(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "card", attributes={"set_name": "Champion's Path"}),
            view(Side.WANT, "card", attributes={"set_name": "Champions Path"}),
            minimal_pack,
        )
        set_name = next(f for f in result.fields if f.field == "set_name")
        assert (set_name.agreement or 0) > 0.5

    def test_blank_attribute_carries_no_evidence(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "card", attributes={"foil": ""}),
            view(Side.WANT, "card", attributes={"foil": True}),
            minimal_pack,
        )
        assert next(f for f in result.fields if f.field == "foil").agreement is None


class TestDecisionBands:
    def test_thresholds_can_be_overridden_per_call(self, minimal_pack: PackConfig) -> None:
        have = view(Side.HAVE, "black lotus", price=90.0)
        want = view(Side.WANT, "black lotus", price=100.0)
        strict = score_pair(have, want, minimal_pack, auto_notify_threshold=0.999999)
        loose = score_pair(have, want, minimal_pack, auto_notify_threshold=0.1)
        assert strict.decision is not MatchDecision.MATCH
        assert loose.decision is MatchDecision.MATCH

    def test_possible_band_sits_between_the_thresholds(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "black lotus"),
            view(Side.WANT, "black lotus"),
            minimal_pack,
            auto_notify_threshold=0.99,
            possible_match_threshold=0.5,
        )
        assert result.decision is MatchDecision.POSSIBLE
        assert result.needs_confirmation
        assert not result.is_notifiable

    def test_field_scores_json_is_serialisable(self, minimal_pack: PackConfig) -> None:
        import json

        result = score_pair(
            view(Side.HAVE, "black lotus"), view(Side.WANT, "black lotus"), minimal_pack
        )
        json.dumps(result.field_scores_json())

    def test_a_gated_pair_serialises_without_infinity(self, minimal_pack: PackConfig) -> None:
        """This payload goes straight into a JSONB column.

        JSON has no Infinity, and Postgres rejects the whole INSERT if it sees
        one -- which would fail the listing that tripped the gate rather than
        merely declining to match it.
        """
        import json

        result = score_pair(
            view(Side.HAVE, "sword", attributes={"game": "A"}),
            view(Side.WANT, "sword", attributes={"game": "B"}),
            minimal_pack,
        )
        assert result.gate_failed == "game"
        assert result.weight_bits == -math.inf

        payload = result.field_scores_json()
        assert payload["weight_bits"] is None
        encoded = json.dumps(payload)
        assert "Infinity" not in encoded
        # Round-trips through a strict parser, which is what the driver does.
        json.loads(encoded, parse_constant=_reject_constant)


def _reject_constant(name: str) -> object:
    raise AssertionError(f"non-JSON constant leaked into the payload: {name}")

    def test_explain_lists_informative_fields_only(self, minimal_pack: PackConfig) -> None:
        result = score_pair(
            view(Side.HAVE, "black lotus"), view(Side.WANT, "black lotus"), minimal_pack
        )
        text = result.explain()
        assert "name" in text
        # No price was supplied on either side, so it must not appear.
        assert "price:" not in text


# ---------------------------------------------------------------------------
# Calibration contract for the shipped packs
# ---------------------------------------------------------------------------
CARD = {
    "condition": "Near mint",
    "grader": "PSA",
    "grade": 9,
    "language": "English",
    "first_edition": False,
    "set_name": "Champion's Path",
    "ships_from": "USA",
}
GAME_ITEM = {
    "game": "RuneScape",
    "platform": "PC",
    "server_region": "Europe",
    "rarity": "Rare",
    "tradeable": True,
}
GIG_HAVE = {
    "skills": "illustrator, branding, logo design",
    "engagement": "One-off project",
    "experience_level": "Advanced",
    "turnaround_days": 5,
    "rate_basis": "Per project",
    "timezone_band": "Europe / Africa",
    "languages": "english",
}
GIG_WANT = {**GIG_HAVE, "skills": "branding, logo design", "experience_level": "Intermediate"}

SCENARIOS = [
    # (pack, have name/price/attrs, want name/price/attrs, expected)
    (
        "collectibles-graded",
        ("Charizard VMAX Alt Art", 240.0, CARD),
        ("charizard vmax alt-art", 250.0, CARD),
        MatchDecision.MATCH,
    ),
    (
        "collectibles-graded",
        ("Charizard VMAX Alt Art", 240.0, CARD),
        ("Blastoise VMAX", 250.0, CARD),
        MatchDecision.NON_MATCH,
    ),
    (
        "collectibles-graded",
        ("Charizard VMAX", 240.0, CARD),
        ("Charizard VSTAR", 250.0, CARD),
        MatchDecision.NON_MATCH,
    ),
    (
        "collectibles-graded",
        ("Charizard VMAX Alt Art", 400.0, CARD),
        ("Charizard VMAX Alt Art", 150.0, CARD),
        MatchDecision.NON_MATCH,
    ),
    (
        "collectibles-graded",
        ("Charizard VMAX Alt Art", 255.0, CARD),
        ("Charizard VMAX Alt Art", 250.0, CARD),
        MatchDecision.MATCH,
    ),
    (
        "collectibles-graded",
        ("Charizard VMAX Alt Art", 240.0, {**CARD, "grader": "CGC", "grade": 7}),
        ("Charizard VMAX Alt Art", 250.0, {**CARD, "grade": 10}),
        MatchDecision.POSSIBLE,
    ),
    (
        "collectibles-graded",
        ("Charizard VMAX Alt Art", None, {}),
        ("Charizard VMAX Alt Art", None, {}),
        MatchDecision.MATCH,
    ),
    (
        "gaming-items",
        ("Dragon Scimitar", 100_000.0, GAME_ITEM),
        ("Dragon Scimitar", 150_000.0, GAME_ITEM),
        MatchDecision.MATCH,
    ),
    (
        "gaming-items",
        ("Dragon Lance", 100_000.0, GAME_ITEM),
        ("Dragon Claw", 150_000.0, GAME_ITEM),
        MatchDecision.NON_MATCH,
    ),
    (
        "gaming-items",
        ("Dragon Scimitar", 100_000.0, GAME_ITEM),
        ("Dragon Scimitar", 150_000.0, {**GAME_ITEM, "game": "Old School RuneScape"}),
        MatchDecision.NON_MATCH,
    ),
    (
        "gaming-items",
        ("Dragon Scimitar", 100_000.0, GAME_ITEM),
        ("Dragon Scimitar", 150_000.0, {**GAME_ITEM, "server_region": "Asia"}),
        MatchDecision.POSSIBLE,
    ),
    (
        "freelance-gigs",
        ("Logo design", 400.0, GIG_HAVE),
        ("Logo designer", 500.0, GIG_WANT),
        MatchDecision.MATCH,
    ),
    (
        "freelance-gigs",
        ("Frontend React developer", 400.0, {**GIG_HAVE, "skills": "react, typescript, css"}),
        ("Backend Node developer", 500.0, {**GIG_WANT, "skills": "node, postgres, devops"}),
        MatchDecision.NON_MATCH,
    ),
    (
        "freelance-gigs",
        ("Logo design", 2000.0, GIG_HAVE),
        ("Logo design", 300.0, GIG_WANT),
        MatchDecision.NON_MATCH,
    ),
]


@pytest.mark.parametrize(("category", "have_spec", "want_spec", "expected"), SCENARIOS)
def test_shipped_packs_decide_correctly(
    builtin_packs: dict[str, PackConfig],
    category: str,
    have_spec: tuple[str, float | None, dict[str, object]],
    want_spec: tuple[str, float | None, dict[str, object]],
    expected: MatchDecision,
) -> None:
    pack = builtin_packs[category]
    normalizer = RuleNormalizer()

    def build(side: Side, spec: tuple[str, float | None, dict[str, object]]) -> ListingView:
        name, price, attributes = spec
        return ListingView(
            listing_id=1 if side is Side.HAVE else 2,
            user_id=11 if side is Side.HAVE else 22,
            side=side,
            category=pack.category,
            name_norm=normalizer.normalize_sync(name, pack).norm,
            name_raw=name,
            price=price,
            quantity=1,
            attributes=attributes,
        )

    result = score_pair(build(Side.HAVE, have_spec), build(Side.WANT, want_spec), pack)
    assert result.decision is expected, (
        f"{category}: {have_spec[0]!r} vs {want_spec[0]!r} scored {result.score:.3f} "
        f"({result.weight_bits:.2f} bits) -> {result.decision.value}, expected {expected.value}"
    )
