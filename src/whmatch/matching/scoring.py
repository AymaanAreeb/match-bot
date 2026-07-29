"""Fellegi-Sunter scoring for one candidate pair.

Fellegi & Sunter (1969) score a candidate pair by summing, across fields, the
log-likelihood ratio of the agreement actually observed:

    agree    -> log2( m / u )
    disagree -> log2( (1-m) / (1-u) )

with ``m`` = P(agree | truly a match) and ``u`` = P(agree | not a match). The
sum is evidence in bits; adding the prior log-odds turns it into a posterior
probability, and *two* thresholds carve that into match / possible-match /
non-match. Reserving that middle band is the whole point: borderline pairs get
surfaced for a human "is this it?" instead of being silently dropped or wrongly
fired.

Three deliberate departures from the 1969 paper, all of them practical:

1. **Partial agreement.** Real fields are not binary. A price 3% over a ceiling
   or a condition one grade low is neither agreement nor disagreement, so each
   comparator returns an agreement score in [0, 1] and the field's weight is
   interpolated between the two extremes. This is the continuous form of the
   discrete comparison levels used in practice.
2. **Gates.** Some disagreements are dispositive regardless of how strong the
   rest of the evidence is -- a Pokemon card is not a Magic card no matter how
   similar the names. A gate field short-circuits to non-match.
3. **Missing data carries no evidence.** If either side left a field blank the
   field contributes exactly zero bits, rather than counting as disagreement.

The whole module is pure: no database, no Discord, no clock. That is what lets
the matcher be tested exhaustively at the bottom of the test pyramid.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..enums import AttributeMatchMode, Comparison, MatchDecision, Side
from ..packs.schema import AttributeConfig, PackConfig
from .normalize import normalize_token, parse_set
from .similarity import blended_similarity

__all__ = [
    "FieldScore",
    "ListingView",
    "PairScore",
    "agreement_weights",
    "posterior_probability",
    "score_pair",
]

#: Keeps probabilities off 0.0 and 1.0 so the logarithms stay finite.
_EPS = 1e-9
#: Beyond this the posterior is 1.0 (or 0.0) to float precision anyway; the
#: clamp only exists to keep ``2 ** x`` from overflowing.
_MAX_BITS = 512.0

#: What a gated pair's total evidence is stored as. JSON has no Infinity, and
#: the column is NOT NULL, so a finite sentinel stands in for -inf. Chosen far
#: below any score a real pair can reach, so it sorts and filters correctly.
GATED_WEIGHT_BITS = -999.0


def _json_number(value: float) -> float | None:
    """Round for storage, or None when the value has no JSON representation."""
    if not math.isfinite(value):
        return None
    return round(value, 4)


@dataclass(frozen=True, slots=True)
class ListingView:
    """A listing, reduced to exactly what scoring needs.

    Deliberately not the ORM model: the scorer must stay usable from a unit
    test that has never opened a database connection.
    """

    listing_id: int
    user_id: int
    side: Side
    category: str
    name_norm: str
    name_raw: str = ""
    price: float | None = None
    quantity: int = 1
    attributes: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_model(cls, listing: Any) -> ListingView:
        """Build a view from a :class:`whmatch.models.Listing` row."""
        price = listing.price
        return cls(
            listing_id=listing.id,
            user_id=listing.user_id,
            side=Side(listing.side),
            category=listing.category,
            name_norm=listing.name_norm,
            name_raw=listing.name_raw,
            price=float(price) if isinstance(price, Decimal | int | float) else None,
            quantity=listing.quantity,
            attributes=dict(listing.attributes or {}),
        )


@dataclass(frozen=True, slots=True)
class FieldScore:
    """One field's contribution to the pair's total evidence."""

    field: str
    #: Agreement in [0, 1], or None when neither side supplied a comparable value.
    agreement: float | None
    #: Signed contribution to the log-likelihood ratio, in bits.
    bits: float
    detail: str = ""

    @property
    def informative(self) -> bool:
        return self.agreement is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "agreement": None if self.agreement is None else round(self.agreement, 4),
            "bits": _json_number(self.bits),
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class PairScore:
    """The verdict on one candidate pair."""

    have_id: int
    want_id: int
    #: Posterior P(match) in [0, 1]. This is what thresholds compare against.
    score: float
    #: Summed log-likelihood ratio in bits, before the prior is folded in.
    weight_bits: float
    decision: MatchDecision
    fields: tuple[FieldScore, ...]
    auto_notify_threshold: float
    possible_match_threshold: float
    #: Name of the gate field that rejected the pair, if any.
    gate_failed: str | None = None

    @property
    def is_notifiable(self) -> bool:
        return self.decision is MatchDecision.MATCH

    @property
    def needs_confirmation(self) -> bool:
        return self.decision is MatchDecision.POSSIBLE

    def field_scores_json(self) -> dict[str, Any]:
        """Compact record for ``match_events.field_scores`` and weight tuning.

        Goes straight into a JSONB column, so it must contain only values JSON
        can actually represent. A gated pair carries ``-inf`` total evidence,
        and ``Infinity`` is not valid JSON -- Postgres rejects the whole INSERT,
        which would fail the listing that triggered it rather than merely
        declining to match it.
        """
        return {
            "gate_failed": self.gate_failed,
            "weight_bits": _json_number(self.weight_bits),
            "fields": [f.as_dict() for f in self.fields if f.informative or f.detail],
        }

    def explain(self) -> str:
        """One human-readable line per informative field, strongest first."""
        rows = sorted(
            (f for f in self.fields if f.informative),
            key=lambda f: abs(f.bits),
            reverse=True,
        )
        return "\n".join(
            f"{f.field}: {f.agreement:.0%} agreement ({f.bits:+.2f} bits)"
            + (f" - {f.detail}" if f.detail else "")
            for f in rows
        )


# ---------------------------------------------------------------------------
# The Fellegi-Sunter arithmetic
# ---------------------------------------------------------------------------
def agreement_weights(weight_bits: float, m_probability: float = 0.95) -> tuple[float, float]:
    """Translate a pack's ``weight`` into FS agree/disagree weights, in bits.

    A pack states ``weight`` -- how many bits of evidence *full* agreement on
    this field is worth -- because that is a quantity an author can reason
    about, unlike a bare ``u``. Inverting ``weight = log2(m/u)`` gives
    ``u = m / 2**weight``, and the disagreement weight follows from the same
    ``m`` and ``u``.

    Returns ``(agree_bits, disagree_bits)``; ``agree_bits`` equals
    ``weight_bits`` by construction, and ``disagree_bits`` is negative for any
    positive weight.
    """
    if weight_bits <= 0:
        return 0.0, 0.0
    m = min(max(m_probability, _EPS), 1.0 - _EPS)
    u = min(max(m / (2.0**weight_bits), _EPS), 1.0 - _EPS)
    agree = math.log2(m / u)
    disagree = math.log2((1.0 - m) / (1.0 - u))
    return agree, disagree


def _interpolate(agreement: float, agree_bits: float, disagree_bits: float) -> float:
    a = min(max(agreement, 0.0), 1.0)
    return a * agree_bits + (1.0 - a) * disagree_bits


def posterior_probability(weight_bits: float, prior: float) -> float:
    """Fold the prior log-odds into the evidence and return P(match).

    ``prior`` is P(match) over the pairs that *survive blocking*, not over all
    pairs in the table -- blocking has already discarded the obvious rubbish.
    """
    p = min(max(prior, _EPS), 1.0 - _EPS)
    prior_bits = math.log2(p / (1.0 - p))
    total = min(max(prior_bits + weight_bits, -_MAX_BITS), _MAX_BITS)
    return 1.0 / (1.0 + 2.0 ** (-total))


def _clamp01(value: float) -> float:
    return min(max(value, 0.0), 1.0)


def _decay(excess: float, tolerance: float) -> float:
    """Linear decay from 1.0 to 0.0 as ``excess`` grows across ``tolerance``."""
    if excess <= 0:
        return 1.0
    if tolerance <= 0:
        return 0.0
    return _clamp01(1.0 - excess / tolerance)


# ---------------------------------------------------------------------------
# Comparators
# ---------------------------------------------------------------------------
def _map_similarity(similarity: float, disagreement_below: float) -> float:
    """Rescale a raw similarity so that ``disagreement_below`` maps to 0.

    Without this, two unrelated three-word names still share enough trigrams to
    score ~0.2, which would quietly credit every pair with a fifth of the name
    field's evidence.
    """
    floor = min(max(disagreement_below, 0.0), 1.0 - _EPS)
    return _clamp01((similarity - floor) / (1.0 - floor))


def _score_name(have: ListingView, want: ListingView, pack: PackConfig) -> FieldScore:
    cfg = pack.name
    agree_bits, disagree_bits = agreement_weights(cfg.weight, cfg.m_probability)
    if not have.name_norm or not want.name_norm:
        return FieldScore("name", None, 0.0, "one side has no normalised name")

    similarity = blended_similarity(
        have.name_norm,
        want.name_norm,
        trigram_weight=cfg.trigram_weight,
        token_weight=cfg.token_weight,
        jaro_winkler_weight=cfg.jaro_winkler_weight,
        jaro_prefix_boost_threshold=cfg.jaro_prefix_boost_threshold,
        token_inner_floor=cfg.token_inner_floor,
    )
    agreement = _map_similarity(similarity, cfg.disagreement_below)
    return FieldScore(
        "name",
        agreement,
        _interpolate(agreement, agree_bits, disagree_bits),
        f"similarity {similarity:.3f}",
    )


def _score_price(have: ListingView, want: ListingView, pack: PackConfig) -> FieldScore:
    """Reconcile an asking price against a budget ceiling.

    Asymmetric by design: the HAVE side's price is what it costs, the WANT
    side's is the most that poster will pay. Anything at or under the ceiling
    agrees fully; above it, agreement decays across the tolerance band.
    """
    cfg = pack.price
    if not cfg.enabled or cfg.weight <= 0:
        return FieldScore("price", None, 0.0, "price matching disabled for this pack")
    if have.price is None or want.price is None:
        return FieldScore("price", None, 0.0, "price not supplied on both sides")

    agree_bits, disagree_bits = agreement_weights(cfg.weight, cfg.m_probability)
    asking, ceiling = have.price, want.price
    if asking <= ceiling:
        return FieldScore("price", 1.0, agree_bits, f"{asking:g} <= {ceiling:g}")

    band = max(cfg.absolute_tolerance, cfg.tolerance_pct * abs(ceiling))
    agreement = _decay(asking - ceiling, band)
    over = asking - ceiling
    return FieldScore(
        "price",
        agreement,
        _interpolate(agreement, agree_bits, disagree_bits),
        f"{asking:g} over {ceiling:g} by {over:g} (band {band:g})",
    )


def _score_quantity(have: ListingView, want: ListingView, pack: PackConfig) -> FieldScore:
    """A HAVE that cannot cover the WANT's quantity is a partial fill."""
    cfg = pack.quantity
    if not cfg.enabled or cfg.weight <= 0:
        return FieldScore("quantity", None, 0.0, "quantity matching disabled for this pack")

    agree_bits, disagree_bits = agreement_weights(cfg.weight, cfg.m_probability)
    available, requested = max(have.quantity, 0), max(want.quantity, 1)
    if available >= requested:
        return FieldScore("quantity", 1.0, agree_bits, f"{available} >= {requested}")

    agreement = _clamp01(available / requested)
    return FieldScore(
        "quantity",
        agreement,
        _interpolate(agreement, agree_bits, disagree_bits),
        f"only {available} of {requested} available",
    )


def _coerce_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float | Decimal):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _coerce_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().casefold()
        if lowered in {"true", "yes", "y", "1"}:
            return True
        if lowered in {"false", "no", "n", "0"}:
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _score_exact(attr: AttributeConfig, have_value: Any, want_value: Any) -> float:
    if attr.type == "boolean":
        hb, wb = _coerce_bool(have_value), _coerce_bool(want_value)
        if hb is None or wb is None:
            return 0.0
        return 1.0 if hb == wb else 0.0
    if attr.case_sensitive:
        return 1.0 if str(have_value).strip() == str(want_value).strip() else 0.0
    return 1.0 if normalize_token(str(have_value)) == normalize_token(str(want_value)) else 0.0


def _score_ordinal(attr: AttributeConfig, have_value: Any, want_value: Any) -> float | None:
    hi = attr.ordinal_index(str(have_value))
    wi = attr.ordinal_index(str(want_value))
    if hi is None or wi is None:
        # A value outside the pack's ordered list carries no ordinal meaning.
        return None
    if attr.comparison is Comparison.WANT_AT_LEAST:
        return 1.0 if hi >= wi else _decay(wi - hi, attr.tolerance)
    if attr.comparison is Comparison.WANT_AT_MOST:
        return 1.0 if hi <= wi else _decay(hi - wi, attr.tolerance)
    return _decay(abs(hi - wi), attr.tolerance)


def _score_numeric(attr: AttributeConfig, have_value: Any, want_value: Any) -> float | None:
    hv = _coerce_number(have_value)
    wv = _coerce_number(want_value)
    if hv is None or wv is None:
        return None
    # The want side states the constraint, so it anchors a proportional band.
    reference = abs(wv) if attr.comparison is not Comparison.SYMMETRIC else max(abs(hv), abs(wv))
    band = max(attr.tolerance, attr.tolerance_pct * reference)
    if attr.comparison is Comparison.WANT_AT_LEAST:
        return 1.0 if hv >= wv else _decay(wv - hv, band)
    if attr.comparison is Comparison.WANT_AT_MOST:
        return 1.0 if hv <= wv else _decay(hv - wv, band)
    return _decay(abs(hv - wv), band)


def _score_set_overlap(attr: AttributeConfig, have_value: Any, want_value: Any) -> float | None:
    have_set = set(parse_set(have_value, max_items=attr.max_items))
    want_set = set(parse_set(want_value, max_items=attr.max_items))
    if not have_set or not want_set:
        return None
    intersection = len(have_set & want_set)
    if attr.overlap == "want_coverage":
        # "What fraction of what the client asked for does this person offer?"
        return _clamp01(intersection / len(want_set))
    union = len(have_set | want_set)
    return _clamp01(intersection / union) if union else None


def _score_fuzzy(
    attr: AttributeConfig, have_value: Any, want_value: Any, pack: PackConfig
) -> float:
    similarity = blended_similarity(
        str(have_value),
        str(want_value),
        trigram_weight=pack.name.trigram_weight,
        token_weight=pack.name.token_weight,
        jaro_winkler_weight=pack.name.jaro_winkler_weight,
        jaro_prefix_boost_threshold=pack.name.jaro_prefix_boost_threshold,
        token_inner_floor=pack.name.token_inner_floor,
    )
    return _map_similarity(similarity, attr.fuzzy_disagreement_below)


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _score_attribute(
    attr: AttributeConfig, have: ListingView, want: ListingView, pack: PackConfig
) -> FieldScore:
    """Score one pack attribute. Returns a no-evidence score when incomparable."""
    if attr.applies_to != "both":
        return FieldScore(attr.key, None, 0.0, f"only collected on the {attr.applies_to} side")
    if attr.weight <= 0:
        return FieldScore(attr.key, None, 0.0, "zero weight")

    have_value = have.attributes.get(attr.key)
    want_value = want.attributes.get(attr.key)
    if _is_blank(have_value) or _is_blank(want_value):
        return FieldScore(attr.key, None, 0.0, "not supplied on both sides")

    match attr.mode:
        case AttributeMatchMode.EXACT:
            agreement: float | None = _score_exact(attr, have_value, want_value)
        case AttributeMatchMode.ORDINAL:
            agreement = _score_ordinal(attr, have_value, want_value)
        case AttributeMatchMode.NUMERIC:
            agreement = _score_numeric(attr, have_value, want_value)
        case AttributeMatchMode.SET_OVERLAP:
            agreement = _score_set_overlap(attr, have_value, want_value)
        case AttributeMatchMode.FUZZY:
            agreement = _score_fuzzy(attr, have_value, want_value, pack)
        case _:  # pragma: no cover - AttributeMatchMode is exhaustive
            agreement = None

    if agreement is None:
        return FieldScore(attr.key, None, 0.0, "values not comparable under this mode")

    agree_bits, disagree_bits = agreement_weights(attr.weight, attr.m_probability)
    return FieldScore(
        attr.key,
        agreement,
        _interpolate(agreement, agree_bits, disagree_bits),
        f"{have_value!r} vs {want_value!r}",
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def score_pair(
    have: ListingView,
    want: ListingView,
    pack: PackConfig,
    *,
    auto_notify_threshold: float | None = None,
    possible_match_threshold: float | None = None,
    prior: float | None = None,
) -> PairScore:
    """Score a HAVE against a WANT and return the three-way decision.

    Thresholds default to the pack's, so a caller only passes them to apply a
    per-guild override.
    """
    if have.side is not Side.HAVE or want.side is not Side.WANT:
        raise ValueError(
            f"score_pair expects (HAVE, WANT); got ({have.side.value}, {want.side.value})"
        )

    auto = pack.thresholds.auto_notify if auto_notify_threshold is None else auto_notify_threshold
    possible = (
        pack.thresholds.possible_match
        if possible_match_threshold is None
        else possible_match_threshold
    )
    prior_p = pack.thresholds.prior_match_probability if prior is None else prior

    name_score = _score_name(have, want, pack)
    price_score = _score_price(have, want, pack)
    fields: list[FieldScore] = [
        name_score,
        price_score,
        _score_quantity(have, want, pack),
    ]

    gate_failed: str | None = None

    # Optional "the identifier must agree" rule. Off by default: blocking
    # already applies a floor, and the name's own FS weight usually does this
    # job more gracefully than a cliff edge.
    if (
        pack.name.gate_below > 0.0
        and name_score.agreement is not None
        and name_score.agreement < pack.name.gate_below
    ):
        gate_failed = "name"

    # An asking price clean outside the buyer's band is a non-starter however
    # certain we are that the two listings describe the same thing.
    if (
        gate_failed is None
        and pack.price.gate
        and price_score.agreement is not None
        and price_score.agreement <= 0.0
    ):
        gate_failed = "price"

    # A HAVE that cannot cover the requested quantity is disqualifying only if
    # the pack says partial fills are unacceptable.
    if (
        gate_failed is None
        and pack.quantity.enabled
        and pack.quantity.gate
        and have.quantity < max(want.quantity, 1)
    ):
        gate_failed = "quantity"

    for attr in pack.attributes:
        score = _score_attribute(attr, have, want, pack)
        fields.append(score)
        if (
            gate_failed is None
            and attr.gate
            and score.agreement is not None
            and score.agreement <= 0.0
        ):
            gate_failed = attr.key

    if gate_failed is not None:
        return PairScore(
            have_id=have.listing_id,
            want_id=want.listing_id,
            score=0.0,
            weight_bits=-math.inf,
            decision=MatchDecision.NON_MATCH,
            fields=tuple(fields),
            auto_notify_threshold=auto,
            possible_match_threshold=possible,
            gate_failed=gate_failed,
        )

    weight_bits = sum(f.bits for f in fields)
    score = posterior_probability(weight_bits, prior_p)

    if score >= auto:
        decision = MatchDecision.MATCH
    elif score >= possible:
        decision = MatchDecision.POSSIBLE
    else:
        decision = MatchDecision.NON_MATCH

    return PairScore(
        have_id=have.listing_id,
        want_id=want.listing_id,
        score=score,
        weight_bits=weight_bits,
        decision=decision,
        fields=tuple(fields),
        auto_notify_threshold=auto,
        possible_match_threshold=possible,
    )
