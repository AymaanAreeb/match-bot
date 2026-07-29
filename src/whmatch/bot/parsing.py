"""Parsing the free-text ``details`` option into pack attributes.

Slash commands are declared once, globally, but a niche pack's attributes are
per-category configuration -- so they cannot each become a real command option
without regenerating the command tree per guild (and burning through the
~100-command app limit). Two routes are offered instead, and this module powers
the first:

* ``details:"condition=near mint; grader=PSA"`` -- one option, parsed here.
* a modal, when ``details`` is omitted and the pack wants attributes.

Keys match on the attribute key *or* its human label, case- and
punctuation-insensitively, so ``Grading service``, ``grading_service`` and
``grader`` all reach the same field.
"""

from __future__ import annotations

import re

from ..enums import Side
from ..errors import ValidationError
from ..packs.schema import PackConfig

__all__ = ["describe_details_syntax", "parse_details"]

#: Pairs are separated by ';' or a newline. Commas are *not* separators: a
#: skills list ("python, rust, go") is a single value.
_PAIR_SPLIT = re.compile(r"[;\n]+")
_KV_SPLIT = re.compile(r"\s*[=:]\s*")
_KEY_NOISE = re.compile(r"[^a-z0-9]+")


def _key_form(value: str) -> str:
    return _KEY_NOISE.sub("", value.casefold())


def parse_details(pack: PackConfig, side: Side, text: str | None) -> dict[str, str]:
    """Parse ``key=value; key=value`` into an attribute dict.

    Raises :class:`ValidationError` with the accepted keys listed when a key is
    not recognised -- a silent drop would leave the user wondering why their
    condition never affected any match.
    """
    if not text or not text.strip():
        return {}

    lookup: dict[str, str] = {}
    for attr in pack.attributes:
        if attr.applies_to not in ("both", side.value):
            continue
        lookup[_key_form(attr.key)] = attr.key
        lookup[_key_form(attr.label)] = attr.key

    result: dict[str, str] = {}
    for chunk in _PAIR_SPLIT.split(text):
        piece = chunk.strip()
        if not piece:
            continue
        parts = _KV_SPLIT.split(piece, maxsplit=1)
        if len(parts) != 2:
            raise ValidationError(
                f"details fragment {piece!r} is not key=value",
                user_message=(
                    f"I couldn't read `{piece[:60]}`. Use `key=value`, separated "
                    "by semicolons — for example `condition=near mint; grader=PSA`."
                ),
            )
        raw_key, raw_value = parts[0].strip(), parts[1].strip()
        key = lookup.get(_key_form(raw_key))
        if key is None:
            known = ", ".join(sorted({a.label for a in pack.attributes})) or "none"
            raise ValidationError(
                f"unknown detail key {raw_key!r}",
                user_message=f"`{raw_key[:40]}` isn't a field here. Try one of: {known}.",
            )
        if raw_value:
            result[key] = raw_value
    return result


def describe_details_syntax(pack: PackConfig, side: Side) -> str:
    """A one-line example built from the pack, for command help text."""
    examples: list[str] = []
    for attr in pack.attributes_for(side.value)[:2]:
        sample = attr.choices[0] if attr.choices else "value"
        examples.append(f"{attr.key}={sample}")
    return "; ".join(examples) or "key=value"
