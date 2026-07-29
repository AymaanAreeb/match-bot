"""Ingest-time normalisation.

Both the raw and the canonical form of every name are stored: the raw string is
what the user sees echoed back, the normalised one is what the index and the
matcher work on. Nothing downstream ever has to guess which it is holding.

The rule-based normaliser handles the overwhelming majority of real input --
case, punctuation, spacing, and the pack's abbreviation dictionary ("NM" ->
"near mint"). An LLM normaliser is available behind the same interface for the
messy tail, but it is not on the per-pair path: see
:mod:`whmatch.matching.llm`.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..packs.schema import PackConfig

__all__ = [
    "NormalizedText",
    "Normalizer",
    "RuleNormalizer",
    "normalize_token",
    "parse_set",
]

#: Characters kept inside a token even though they are not alphanumeric.
#: "c++" and "c#" are distinct skills; "d&d" is one word. pg_trgm splits on all
#: of them anyway, so this only ever sharpens the Jaro-Winkler half of the
#: blend -- it can't make trigram blocking miss.
_KEPT_SYMBOLS = "+#&"
#: ``\w`` is Unicode-aware, so accented and non-Latin item names survive
#: normalisation instead of being stripped to nothing.
_KEEP_RE = re.compile(rf"[^\w{re.escape(_KEPT_SYMBOLS)}\s]+", re.UNICODE)
_WS_RE = re.compile(r"\s+")
#: Separators accepted in a comma-separated attribute ("python, rust / go").
_SET_SPLIT_RE = re.compile(r"[,;/|\n]+")


@dataclass(frozen=True, slots=True)
class NormalizedText:
    """The result of normalising one free-text field."""

    raw: str
    norm: str
    tokens: tuple[str, ...] = ()
    #: Attributes the normaliser inferred from the text, e.g. an LLM pulling
    #: ``{"condition": "Near mint"}`` out of "charizard vmax, NM". Never
    #: overwrites a value the user supplied explicitly.
    inferred: Mapping[str, Any] = field(default_factory=dict)
    #: 1.0 for deterministic rules; an LLM reports its own confidence.
    confidence: float = 1.0
    source: str = "rule"

    def __bool__(self) -> bool:
        return bool(self.norm)


@runtime_checkable
class Normalizer(Protocol):
    """Anything that can canonicalise a listing name for a category."""

    async def normalize(self, raw: str, pack: PackConfig) -> NormalizedText: ...


def _fold(value: str) -> str:
    """NFKC + casefold. Collapses full-width and ligature forms to plain ASCII-ish."""
    return unicodedata.normalize("NFKC", value).casefold()


def normalize_token(value: str) -> str:
    """Canonicalise a single value used for exact comparison.

    Case, surrounding whitespace and internal runs of whitespace are not
    meaningful for "is this the same platform?", so they are normalised away.
    Punctuation is *kept*: "PlayStation 5" and "PlayStation-5" are the same
    thing to a human, but "C++" and "C" are not.
    """
    return _WS_RE.sub(" ", _fold(value)).strip()


def parse_set(value: str | Iterable[str] | None, *, max_items: int = 10) -> tuple[str, ...]:
    """Parse a comma-separated attribute into a normalised, de-duplicated tuple.

    Order is preserved (first occurrence wins) so the value round-trips back to
    the user in the order they typed it.
    """
    if value is None:
        return ()
    parts: list[str] = []
    if isinstance(value, str):
        parts = _SET_SPLIT_RE.split(value)
    else:
        for item in value:
            parts.extend(_SET_SPLIT_RE.split(str(item)))

    seen: set[str] = set()
    result: list[str] = []
    for part in parts:
        token = normalize_token(part)
        if not token or token in seen:
            continue
        seen.add(token)
        result.append(token)
        if len(result) >= max_items:
            break
    return tuple(result)


def _expand_abbreviations(
    tokens: Sequence[str], abbreviations: Mapping[str, tuple[str, ...]], max_phrase: int
) -> list[str]:
    """Greedy longest-phrase-first expansion over a token list.

    Longest-first matters: a pack with both ``"holo" -> "holofoil"`` and
    ``"rev holo" -> "reverse holofoil"`` must expand the two-word phrase, not
    leave a stray "rev" behind.
    """
    if not abbreviations:
        return list(tokens)

    out: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        matched = False
        for span in range(min(max_phrase, n - i), 0, -1):
            phrase = " ".join(tokens[i : i + span])
            expansion = abbreviations.get(phrase)
            if expansion is not None:
                out.extend(expansion)
                i += span
                matched = True
                break
        if not matched:
            out.append(tokens[i])
            i += 1
    return out


class RuleNormalizer:
    """Deterministic normaliser driven entirely by the niche pack.

    Pipeline: NFKC + casefold -> strip punctuation to spaces -> tokenise ->
    expand the pack's abbreviations (longest phrase first) -> drop the pack's
    stopwords -> collapse whitespace.

    Stopword removal never empties the string: a listing genuinely called "The
    One" keeps its tokens rather than normalising to nothing and matching
    everything.
    """

    source = "rule"

    def __init__(self) -> None:
        self._cache: dict[str, tuple[dict[str, tuple[str, ...]], int, frozenset[str]]] = {}

    def _pack_tables(
        self, pack: PackConfig
    ) -> tuple[dict[str, tuple[str, ...]], int, frozenset[str]]:
        """Pre-tokenise the pack's dictionaries once per pack version."""
        key = f"{pack.category}:{pack.version}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        abbreviations: dict[str, tuple[str, ...]] = {}
        max_phrase = 1
        for abbrev, expansion in pack.abbreviations.items():
            src = tuple(self._tokenize(abbrev))
            dst = tuple(self._tokenize(expansion))
            if not src or not dst:
                continue
            abbreviations[" ".join(src)] = dst
            max_phrase = max(max_phrase, len(src))

        stopwords = frozenset(token for word in pack.stopwords for token in self._tokenize(word))
        tables = (abbreviations, max_phrase, stopwords)
        self._cache[key] = tables
        return tables

    @staticmethod
    def _tokenize(value: str) -> list[str]:
        cleaned = _KEEP_RE.sub(" ", _fold(value))
        return _WS_RE.sub(" ", cleaned).strip().split()

    def normalize_sync(self, raw: str, pack: PackConfig) -> NormalizedText:
        """The whole normaliser, synchronously. The async method just wraps this."""
        abbreviations, max_phrase, stopwords = self._pack_tables(pack)

        tokens = self._tokenize(raw)
        if not tokens:
            return NormalizedText(raw=raw, norm="", tokens=(), source=self.source)

        tokens = _expand_abbreviations(tokens, abbreviations, max_phrase)

        # Re-run expansion once so that an expansion which itself contains an
        # abbreviation settles, without risking a cycle.
        tokens = _expand_abbreviations(tokens, abbreviations, max_phrase)

        kept = [t for t in tokens if t not in stopwords]
        if not kept:
            kept = tokens  # never normalise a listing down to nothing

        norm = " ".join(kept)[: pack.validation.name_max_length].strip()
        return NormalizedText(
            raw=raw,
            norm=norm,
            tokens=tuple(norm.split()),
            source=self.source,
        )

    async def normalize(self, raw: str, pack: PackConfig) -> NormalizedText:
        return self.normalize_sync(raw, pack)
