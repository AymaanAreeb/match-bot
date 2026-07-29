"""The niche-pack configuration schema.

Every knob the matcher reads lives here, so a new category ships as data.

**What ``weight`` means.** Fellegi & Sunter (1969) score a candidate pair by
summing, over fields, the log-likelihood ratio of the observed agreement:

    agreement weight    = log2( m / u )
    disagreement weight = log2( (1-m) / (1-u) )

where ``m`` = P(field agrees | the pair really is a match) and ``u`` = P(field
agrees | the pair is not a match). Asking pack authors for ``m`` and ``u``
directly is a poor interface, so a pack states ``weight`` -- **the number of
bits of evidence full agreement on this field contributes** -- and ``u`` is
derived as ``u = m / 2**weight``. A weight of 4.0 therefore means "agreement
here is 16x more likely among true matches than among random pairs".

Partial agreement (a price inside tolerance, a condition one grade off) is
handled by interpolating between the two weights on an agreement score in
[0, 1], which is the continuous generalisation of the discrete comparison
levels used in practice.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..enums import AttributeMatchMode, Comparison

Weight = Annotated[float, Field(ge=0.0, le=20.0)]
Probability = Annotated[float, Field(ge=0.0, le=1.0)]

#: Discord caps a slash-command option at 25 predefined choices.
MAX_DISCORD_CHOICES = 25

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_CATEGORY_RE = re.compile(r"^[a-z][a-z0-9-]{1,63}$")


class _Strict(BaseModel):
    """Reject unknown keys: a typo in a pack must fail loudly at load time."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class NameConfig(_Strict):
    """How the item name is compared.

    Three metrics, blended, because no single string metric is universally best
    and each fails differently (see :func:`whmatch.matching.similarity.blended_similarity`).
    The defaults were fitted against labelled same-item / different-item pairs;
    ``docs/NICHE_PACKS.md`` explains how to re-fit them for a new domain.

    The name is the *identifying* field, so ``m_probability`` is high: two
    listings that really are the same item essentially always agree on the
    name, which is what makes name disagreement heavily negative evidence
    rather than a mild demerit.
    """

    weight: Weight = 6.0
    #: P(names agree | the pair really is the same item).
    m_probability: Probability = 0.99
    #: pg_trgm similarity a candidate must clear to be considered at all.
    #: Postgres' own default for the `%` operator is 0.3.
    blocking_threshold: Probability = 0.30

    trigram_weight: Probability = 0.45
    token_weight: Probability = 0.40
    jaro_winkler_weight: Probability = 0.15
    #: Winkler's prefix bonus only applies above this Jaro score.
    jaro_prefix_boost_threshold: Probability = 0.7
    #: Inside token alignment, a token pair below this Jaro-Winkler score
    #: contributes nothing. Stops "charizard"/"charmander" reading as a match.
    token_inner_floor: Probability = 0.75
    #: Below this blended similarity the name counts as outright disagreement.
    disagreement_below: Probability = 0.40
    #: Optional hard floor: a pair whose *mapped* name agreement falls below
    #: this is rejected outright, however well every other field agrees.
    #: 0.0 disables it, which is the default -- blocking already applies a
    #: floor, and the FS weights are usually the better lever.
    gate_below: Probability = 0.0

    @model_validator(mode="after")
    def _weights_sum(self) -> Self:
        total = self.trigram_weight + self.token_weight + self.jaro_winkler_weight
        if abs(total - 1.0) > 1e-9:
            raise ValueError(
                f"trigram_weight + token_weight + jaro_winkler_weight must equal 1.0 (got {total})"
            )
        return self


class PriceConfig(_Strict):
    """How the two sides' prices are reconciled.

    The semantics are asymmetric on purpose: a HAVE's price is what the poster
    is asking, a WANT's price is the most the poster will pay. Any asking price
    at or below the ceiling is *full* agreement; above it, agreement decays
    across the tolerance band and then hits zero.
    """

    enabled: bool = True
    weight: Weight = 1.5
    m_probability: Probability = 0.9
    required: bool = False
    #: True -> an asking price beyond the tolerance band is a hard reject.
    #:
    #: Price is a *constraint*, not an identity signal. Two listings for the
    #: same card at wildly different prices are still the same card, so pure
    #: Fellegi-Sunter scoring keeps calling them a match -- correctly, and
    #: uselessly. Gating separates "is this the same thing?" from "is this
    #: worth interrupting someone over?"
    gate: bool = False
    #: Tolerance band above the buyer's ceiling, as a fraction of the ceiling.
    tolerance_pct: Probability = 0.15
    #: Floor for the tolerance band, so cheap items are not scored to zero by
    #: a rounding-scale difference.
    absolute_tolerance: float = Field(default=0.0, ge=0.0)
    currency_label: str = Field(default="", max_length=16)
    have_label: str = Field(default="Asking price", max_length=64)
    want_label: str = Field(default="Max price", max_length=64)


class QuantityConfig(_Strict):
    """Whether a HAVE must be able to cover a WANT's quantity."""

    enabled: bool = True
    weight: Weight = 0.3
    m_probability: Probability = 0.9
    #: True -> a HAVE with less stock than the WANT asks for is a hard reject.
    gate: bool = False
    max_quantity: int = Field(default=9999, ge=1)


class AttributeConfig(_Strict):
    """One pack-defined attribute stored in ``listings.attributes``."""

    key: str
    label: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=100)
    type: Literal["string", "number", "integer", "boolean", "string_set"] = "string"
    mode: AttributeMatchMode = AttributeMatchMode.EXACT

    #: Bits of evidence *full* agreement contributes, i.e. ``log2(m/u)``.
    #:
    #: The trap when authoring a pack is over-weighting low-cardinality
    #: fields. ``u`` is P(agree | NOT a match) among the pairs that already
    #: survived blocking -- and blocking has already forced the same guild,
    #: the same category and a similar name. In a server that trades one
    #: game, "game" agrees on ~100% of non-matching pairs too, so its ``u``
    #: is ~1 and its true weight is ~0: it belongs as a ``gate``, not as
    #: evidence. Ask "what fraction of *blocked non-matches* also agree
    #: here?" and set ``weight = log2(m / that fraction)``.
    weight: Weight = 1.0
    #: P(this field agrees | the pair is a true match). Real data is noisy;
    #: 0.95 says "true matches agree here 95% of the time".
    m_probability: Probability = 0.95

    required: bool = False
    #: A gate field short-circuits the whole pair on disagreement, no matter
    #: how strong the other evidence is (wrong game, wrong platform).
    gate: bool = False
    applies_to: Literal["both", "have", "want"] = "both"
    prompt_on_command: bool = True

    #: EXACT / ORDINAL: the allowed values. ORDINAL treats the list as ordered
    #: worst -> best.
    choices: list[str] | None = None
    case_sensitive: bool = False

    #: ORDINAL / NUMERIC
    comparison: Comparison = Comparison.SYMMETRIC
    #: ORDINAL: how many grades apart still counts as partial agreement.
    #: NUMERIC: absolute tolerance in the field's own units.
    tolerance: float = Field(default=1.0, ge=0.0)
    #: NUMERIC: additional tolerance proportional to the reference value.
    tolerance_pct: Probability = 0.0
    min_value: float | None = None
    max_value: float | None = None

    #: SET_OVERLAP: ``want_coverage`` asks "what fraction of the requested set
    #: does the other side offer?"; ``jaccard`` treats the sets symmetrically.
    overlap: Literal["jaccard", "want_coverage"] = "want_coverage"
    max_items: int = Field(default=10, ge=1, le=50)

    #: FUZZY: reuse the name similarity blend on a free-text attribute.
    fuzzy_disagreement_below: Probability = 0.35

    max_length: int = Field(default=100, ge=1, le=1000)

    @model_validator(mode="after")
    def _check_shape(self) -> Self:
        if not _KEY_RE.match(self.key):
            raise ValueError(
                f"attribute key {self.key!r} must be snake_case, start with a letter, <=32 chars"
            )
        if self.mode is AttributeMatchMode.ORDINAL:
            if not self.choices or len(self.choices) < 2:
                raise ValueError(f"{self.key}: ordinal attributes need >=2 ordered `choices`")
            if self.tolerance <= 0:
                raise ValueError(f"{self.key}: ordinal attributes need tolerance > 0")
        if self.mode is AttributeMatchMode.NUMERIC and self.type not in ("number", "integer"):
            raise ValueError(f"{self.key}: numeric matching needs type number|integer")
        if self.mode is AttributeMatchMode.SET_OVERLAP and self.type != "string_set":
            raise ValueError(f"{self.key}: set_overlap matching needs type string_set")
        if (
            self.mode is AttributeMatchMode.NUMERIC
            and self.tolerance == 0
            and self.tolerance_pct == 0
        ):
            raise ValueError(f"{self.key}: numeric matching needs tolerance or tolerance_pct > 0")
        if self.choices is not None:
            if len(self.choices) != len(set(self.choices)):
                raise ValueError(f"{self.key}: duplicate values in `choices`")
            if len(self.choices) > MAX_DISCORD_CHOICES and self.prompt_on_command:
                raise ValueError(
                    f"{self.key}: {len(self.choices)} choices exceeds Discord's "
                    f"{MAX_DISCORD_CHOICES}-choice limit for a prompted option"
                )
        if (
            self.min_value is not None
            and self.max_value is not None
            and self.min_value > self.max_value
        ):
            raise ValueError(f"{self.key}: min_value must be <= max_value")
        return self

    def ordinal_index(self, value: str) -> int | None:
        """Position of ``value`` in the ordered ``choices``, or None."""
        if not self.choices:
            return None
        needle = value if self.case_sensitive else value.casefold()
        for i, choice in enumerate(self.choices):
            haystack = choice if self.case_sensitive else choice.casefold()
            if haystack == needle:
                return i
        return None


class ThresholdConfig(_Strict):
    """The two Fellegi-Sunter decision thresholds, in posterior-probability space."""

    auto_notify: Probability = 0.90
    possible_match: Probability = 0.60
    #: Prior P(match) over the pairs that survive blocking. Blocking has
    #: already thrown away the obvious non-matches, so this is not the prior
    #: over all pairs in the table.
    prior_match_probability: Probability = 0.05

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.possible_match > self.auto_notify:
            raise ValueError("possible_match must be <= auto_notify")
        return self


class ValidationConfig(_Strict):
    """Input rules enforced before anything touches the database."""

    name_min_length: int = Field(default=2, ge=1, le=200)
    name_max_length: int = Field(default=100, ge=2, le=200)
    max_price: float = Field(default=1_000_000.0, gt=0)
    max_quantity: int = Field(default=999, ge=1)
    notes_max_length: int = Field(default=280, ge=0, le=500)
    #: Case-insensitive substrings that reject a listing outright. The defaults
    #: exist because Discord's Community Guidelines prohibit using the platform
    #: to "promote, coordinate, or execute financial scams", and account or
    #: credential sales are the canonical vector.
    prohibited_terms: list[str] = Field(
        default_factory=lambda: [
            "account for sale",
            "selling account",
            "password",
            "login details",
            "gift card code",
            "cvv",
        ]
    )

    @model_validator(mode="after")
    def _lengths(self) -> Self:
        if self.name_min_length > self.name_max_length:
            raise ValueError("name_min_length must be <= name_max_length")
        return self


class SafetyConfig(_Strict):
    """Category-specific safety copy appended to outbound notifications."""

    #: Shown in every match DM. Kept as config so a pack can sharpen it for a
    #: category with a known scam pattern.
    scam_warning: str = Field(
        default=(
            "Trade at your own risk. This bot only introduces people -- it never "
            "holds funds or items. Never share passwords, login codes or 2FA "
            "codes, and be wary of anyone who insists on moving the conversation "
            "off this server."
        ),
        max_length=600,
    )
    #: Real-money trading is often against the *game's* terms as well as risky
    #: under Discord's, so a pack can turn the item-only reminder on.
    discourage_real_money: bool = False


class PackConfig(_Strict):
    """A complete niche pack."""

    category: str
    display_name: str = Field(min_length=1, max_length=100)
    version: int = Field(default=1, ge=1)
    description: str = Field(default="", max_length=400)

    #: Expanded during normalisation: {"nm": "near mint", "wts": "want to sell"}.
    abbreviations: dict[str, str] = Field(default_factory=dict)
    #: Dropped during normalisation once they are not the whole string.
    stopwords: list[str] = Field(default_factory=list)

    name: NameConfig = Field(default_factory=NameConfig)
    price: PriceConfig = Field(default_factory=PriceConfig)
    quantity: QuantityConfig = Field(default_factory=QuantityConfig)
    attributes: list[AttributeConfig] = Field(default_factory=list)
    thresholds: ThresholdConfig = Field(default_factory=ThresholdConfig)
    validation: ValidationConfig = Field(default_factory=ValidationConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not _CATEGORY_RE.match(self.category):
            raise ValueError(
                f"category {self.category!r} must be kebab-case, start with a letter, <=64 chars"
            )
        keys = [a.key for a in self.attributes]
        dupes = {k for k in keys if keys.count(k) > 1}
        if dupes:
            raise ValueError(f"duplicate attribute keys: {sorted(dupes)}")
        reserved = {"name", "price", "quantity", "side", "category", "notes"}
        clash = reserved.intersection(keys)
        if clash:
            raise ValueError(f"attribute keys shadow core fields: {sorted(clash)}")
        # Discord allows 25 options on a command; /have and /want already spend
        # 5 on the core fields.
        prompted = sum(1 for a in self.attributes if a.prompt_on_command)
        if prompted > 20:
            raise ValueError(
                f"{prompted} prompted attributes exceeds the 20 slash-command option "
                "slots left after the core fields; set prompt_on_command=false on some"
            )
        for key, expansion in self.abbreviations.items():
            if not key.strip() or not expansion.strip():
                raise ValueError("abbreviations must have non-empty keys and expansions")
        return self

    @property
    def attribute_map(self) -> dict[str, AttributeConfig]:
        return {a.key: a for a in self.attributes}

    def attributes_for(self, side: str) -> list[AttributeConfig]:
        return [a for a in self.attributes if a.applies_to in ("both", side)]

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> PackConfig:
        return cls.model_validate(data)

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
