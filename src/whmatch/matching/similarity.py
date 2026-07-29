"""String similarity metrics.

Two metrics, chosen for different jobs:

**Trigram similarity** is what Postgres' ``pg_trgm`` computes natively, and it
is the only one of the two that a GIN index can accelerate -- so it is the
blocking key. :func:`trigrams` reproduces ``show_trgm``'s tokenisation exactly
(lowercase, split on non-alphanumerics, pad each word with two leading spaces
and one trailing space) so an in-process score and a Postgres ``similarity()``
call agree. That matters: blocking happens in SQL, re-scoring happens in
Python, and a mismatch between them would silently drop candidates.

**Jaro-Winkler** was designed for short strings and proper names, and its
prefix bonus rewards exactly the agreement trigrams are worst at on short item
names. Cohen et al. (2003) found hybrids of a token metric with Jaro-Winkler
best for entity names, which is why :func:`blended_similarity` mixes the two
rather than picking a winner -- no single string metric is universally best,
and the mix ratio is a per-pack knob.
"""

from __future__ import annotations

import unicodedata
from functools import lru_cache

__all__ = [
    "blended_similarity",
    "jaro",
    "jaro_winkler",
    "token_similarity",
    "trigram_similarity",
    "trigrams",
]

#: Winkler's constant scaling factor for the common-prefix bonus.
DEFAULT_PREFIX_SCALE = 0.1
#: Winkler considers at most this many leading characters.
MAX_PREFIX_LENGTH = 4


def _words(value: str) -> list[str]:
    """Split into alphanumeric runs, the way pg_trgm does."""
    words: list[str] = []
    current: list[str] = []
    for ch in value:
        if ch.isalnum():
            current.append(ch)
        elif current:
            words.append("".join(current))
            current = []
    if current:
        words.append("".join(current))
    return words


@lru_cache(maxsize=8192)
def trigrams(value: str) -> frozenset[str]:
    """The set of trigrams pg_trgm would produce for ``value``.

    ``show_trgm('cat')`` returns ``{"  c", " ca", "cat", "at "}``: the word is
    padded to ``"  cat "`` and cut into 3-grams. Multi-word input trigrams each
    word independently, so word order never affects the score.
    """
    if not value:
        return frozenset()
    folded = unicodedata.normalize("NFKC", value).casefold()
    result: set[str] = set()
    for word in _words(folded):
        padded = f"  {word} "
        result.update(padded[i : i + 3] for i in range(len(padded) - 2))
    return frozenset(result)


def trigram_similarity(a: str, b: str) -> float:
    """Jaccard similarity of trigram sets -- the same value Postgres' ``similarity()`` returns.

    pg_trgm computes ``count / (len1 + len2 - count)`` over de-duplicated,
    sorted trigram arrays, which is set Jaccard.
    """
    ta, tb = trigrams(a), trigrams(b)
    if not ta or not tb:
        # Two empty strings are trivially identical; one empty is not.
        return 1.0 if not ta and not tb else 0.0
    intersection = len(ta & tb)
    if intersection == 0:
        return 0.0
    return intersection / (len(ta) + len(tb) - intersection)


def jaro(a: str, b: str) -> float:
    """The Jaro similarity of two strings, in [0, 1]."""
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if la == 0 or lb == 0:
        return 0.0

    # Characters may only match if they are within this many positions.
    window = max(la, lb) // 2 - 1
    if window < 0:
        window = 0

    a_matched = [False] * la
    b_matched = [False] * lb
    matches = 0

    for i, ch in enumerate(a):
        start = max(0, i - window)
        end = min(i + window + 1, lb)
        for j in range(start, end):
            if b_matched[j] or b[j] != ch:
                continue
            a_matched[i] = True
            b_matched[j] = True
            matches += 1
            break

    if matches == 0:
        return 0.0

    # Count half-transpositions: matched characters that appear out of order.
    transpositions = 0
    k = 0
    for i in range(la):
        if not a_matched[i]:
            continue
        while not b_matched[k]:
            k += 1
        if a[i] != b[k]:
            transpositions += 1
        k += 1
    transpositions //= 2

    return (matches / la + matches / lb + (matches - transpositions) / matches) / 3.0


def jaro_winkler(
    a: str,
    b: str,
    *,
    prefix_scale: float = DEFAULT_PREFIX_SCALE,
    boost_threshold: float = 0.7,
) -> float:
    """Jaro similarity with Winkler's common-prefix bonus.

    The bonus is only applied above ``boost_threshold``: Winkler's rule is that
    a shared prefix is evidence only once the strings already look alike, so
    "Chair" and "Chaos" do not get promoted for sharing "Cha".
    """
    score = jaro(a, b)
    if score < boost_threshold:
        return score
    prefix = 0
    for ca, cb in zip(a, b, strict=False):
        if ca != cb:
            break
        prefix += 1
        if prefix == MAX_PREFIX_LENGTH:
            break
    return score + prefix * prefix_scale * (1.0 - score)


def _ramp(value: float, floor: float) -> float:
    """Rescale ``[floor, 1]`` onto ``[0, 1]``, clamping below ``floor`` to zero."""
    if floor >= 1.0:
        return 1.0 if value >= 1.0 else 0.0
    return min(max((value - floor) / (1.0 - floor), 0.0), 1.0)


def token_similarity(
    a: str,
    b: str,
    *,
    inner_floor: float = 0.8,
    boost_threshold: float = 0.7,
) -> float:
    """Symmetric token-alignment similarity -- an F1 over best-match token pairs.

    Whole-string Jaro-Winkler is the wrong tool for multi-word item names: its
    prefix bonus makes "dragon lance" and "dragon claw" look 93% alike, because
    they share a first word. Aligning *tokens* and scoring how completely each
    side is covered by the other separates "same item, extra descriptor" from
    "different item, shared noun".

    Each token scores against its best counterpart, ramped from ``inner_floor``
    so that a merely-suggestive character overlap ("charizard" vs "charmander")
    contributes a fraction rather than a full token match. The two directional
    averages are combined with a harmonic mean, so extra tokens on *either*
    side cost something.
    """
    ta, tb = a.split(), b.split()
    if not ta or not tb:
        return 1.0 if not ta and not tb else 0.0

    def directional(source: list[str], target: list[str]) -> float:
        total = 0.0
        for token in source:
            best = max(
                jaro_winkler(token, other, boost_threshold=boost_threshold) for other in target
            )
            total += _ramp(best, inner_floor)
        return total / len(source)

    precision = directional(ta, tb)
    recall = directional(tb, ta)
    if precision + recall <= 0:
        return 0.0
    return 2.0 * precision * recall / (precision + recall)


def blended_similarity(
    a: str,
    b: str,
    *,
    trigram_weight: float = 0.40,
    token_weight: float = 0.45,
    jaro_winkler_weight: float = 0.15,
    jaro_prefix_boost_threshold: float = 0.7,
    token_inner_floor: float = 0.8,
) -> float:
    """Convex blend of the three name metrics, in [0, 1].

    Each carries a different failure mode, which is why all three are in the
    mix and the ratio is a per-pack knob:

    * **trigram** -- order-insensitive and index-backed, but two unrelated
      short names still share a fifth of their trigrams.
    * **token alignment** -- the discriminating signal for multi-word names,
      blind to single-token input (it degenerates to inner Jaro-Winkler).
    * **whole-string Jaro-Winkler** -- strong on short single-token names and
      typos, far too generous on multi-word ones. Kept at a small weight for
      the cases the other two handle worst.

    Both inputs are case-folded first: ``trigrams`` does that itself, but
    :func:`jaro_winkler` is deliberately case-sensitive and callers pass raw
    attribute text here as well as pre-normalised names.
    """
    total = trigram_weight + token_weight + jaro_winkler_weight
    if total <= 0:
        return 0.0
    fa = unicodedata.normalize("NFKC", a).casefold()
    fb = unicodedata.normalize("NFKC", b).casefold()

    score = 0.0
    if trigram_weight:
        score += trigram_weight * trigram_similarity(fa, fb)
    if token_weight:
        score += token_weight * token_similarity(
            fa, fb, inner_floor=token_inner_floor, boost_threshold=jaro_prefix_boost_threshold
        )
    if jaro_winkler_weight:
        score += jaro_winkler_weight * jaro_winkler(
            fa, fb, boost_threshold=jaro_prefix_boost_threshold
        )
    return score / total
