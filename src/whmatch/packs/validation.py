"""Input validation driven by the niche pack.

Pure functions: no database, no Discord. Every slash-command option is checked
here before anything is written, and every rejection carries a message that is
safe to show the user.

Discord enforces min/max length and numeric ranges on the options themselves,
which stops most bad input at the client. This layer exists because those
constraints are advisory -- a crafted interaction can carry anything -- and
because the pack's rules (choice vocabularies, ordinal grades, prohibited
terms) have no equivalent in the option schema.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from ..enums import AttributeMatchMode, Side
from ..errors import ValidationError
from .schema import AttributeConfig, PackConfig

__all__ = ["ValidatedListing", "validate_attributes", "validate_listing"]

_WS = re.compile(r"\s+")
#: Zero-width and bidi-override characters. Stripped rather than rejected: they
#: are almost always copy-paste debris, but they can also be used to make two
#: visually identical listings compare unequal, or to disguise a prohibited
#: term.
_INVISIBLE_RANGES = ((0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x2064), (0xFEFF, 0xFEFF))
_INVISIBLE = re.compile("[" + "".join(f"{chr(lo)}-{chr(hi)}" for lo, hi in _INVISIBLE_RANGES) + "]")


@dataclass(slots=True)
class ValidatedListing:
    """Clean, coerced listing input ready to be persisted."""

    name: str
    price: Decimal | None
    quantity: int
    notes: str | None
    attributes: dict[str, Any] = field(default_factory=dict)


def _clean_text(value: str) -> str:
    return _WS.sub(" ", _INVISIBLE.sub("", value)).strip()


def _check_prohibited(pack: PackConfig, *parts: str | None) -> None:
    """Reject listings that advertise the things Discord's rules forbid.

    Discord's Community Guidelines prohibit using the platform to "promote,
    coordinate, or execute financial scams", and account/credential sales are
    the standard vector. Blocking them at ingest is cheaper than moderating
    them afterwards.
    """
    haystack = " ".join(p for p in parts if p).casefold()
    if not haystack:
        return
    for term in pack.validation.prohibited_terms:
        if term.casefold() in haystack:
            raise ValidationError(
                f"listing contains prohibited term {term!r}",
                user_message=(
                    "That listing looks like it involves account or credential "
                    "trading, which isn't allowed here. If you think this is a "
                    "mistake, contact a server moderator."
                ),
            )


def _coerce_number(attr: AttributeConfig, value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValidationError(
            f"{attr.key}: {value!r} is not a number",
            user_message=f"**{attr.label}** must be a number.",
        ) from None
    if attr.type == "integer" and number != int(number):
        raise ValidationError(
            f"{attr.key}: {value!r} is not a whole number",
            user_message=f"**{attr.label}** must be a whole number.",
        )
    if attr.min_value is not None and number < attr.min_value:
        raise ValidationError(
            f"{attr.key}: {number} below minimum {attr.min_value}",
            user_message=f"**{attr.label}** must be at least {attr.min_value:g}.",
        )
    if attr.max_value is not None and number > attr.max_value:
        raise ValidationError(
            f"{attr.key}: {number} above maximum {attr.max_value}",
            user_message=f"**{attr.label}** must be at most {attr.max_value:g}.",
        )
    return int(number) if attr.type == "integer" else number


def _coerce_bool(attr: AttributeConfig, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    lowered = str(value).strip().casefold()
    if lowered in {"true", "yes", "y", "1"}:
        return True
    if lowered in {"false", "no", "n", "0"}:
        return False
    raise ValidationError(
        f"{attr.key}: {value!r} is not a boolean",
        user_message=f"**{attr.label}** must be yes or no.",
    )


def _coerce_choice(attr: AttributeConfig, value: Any) -> str:
    text = _clean_text(str(value))
    if not attr.choices:
        if len(text) > attr.max_length:
            raise ValidationError(
                f"{attr.key}: longer than {attr.max_length}",
                user_message=f"**{attr.label}** must be {attr.max_length} characters or fewer.",
            )
        return text
    for choice in attr.choices:
        if choice.casefold() == text.casefold():
            # Snap to the pack's spelling so stored values are consistent even
            # when a client sends a differently-cased option value.
            return choice
    allowed = ", ".join(attr.choices)
    raise ValidationError(
        f"{attr.key}: {text!r} not in choices",
        user_message=f"**{attr.label}** must be one of: {allowed}.",
    )


def _coerce_set(attr: AttributeConfig, value: Any) -> str:
    from ..matching.normalize import parse_set

    items = parse_set(str(value), max_items=attr.max_items)
    if not items:
        raise ValidationError(
            f"{attr.key}: empty set",
            user_message=f"**{attr.label}** needs at least one comma-separated value.",
        )
    joined = ", ".join(items)
    if len(joined) > attr.max_length:
        raise ValidationError(
            f"{attr.key}: longer than {attr.max_length}",
            user_message=f"**{attr.label}** must be {attr.max_length} characters or fewer.",
        )
    return joined


def validate_attributes(pack: PackConfig, side: Side, raw: dict[str, Any] | None) -> dict[str, Any]:
    """Coerce and check pack attributes for one side of the market.

    Unknown keys are dropped rather than rejected: a pack that loses an
    attribute should not start refusing listings that still carry it.
    """
    raw = raw or {}
    result: dict[str, Any] = {}
    for attr in pack.attributes:
        if attr.applies_to not in ("both", side.value):
            continue
        value = raw.get(attr.key)
        if value is None or (isinstance(value, str) and not value.strip()):
            if attr.required:
                raise ValidationError(
                    f"{attr.key} is required",
                    user_message=f"**{attr.label}** is required for this category.",
                )
            continue

        match attr.mode:
            case AttributeMatchMode.NUMERIC:
                result[attr.key] = _coerce_number(attr, value)
            case AttributeMatchMode.SET_OVERLAP:
                result[attr.key] = _coerce_set(attr, value)
            case _:
                if attr.type == "boolean":
                    result[attr.key] = _coerce_bool(attr, value)
                elif attr.type in ("number", "integer"):
                    result[attr.key] = _coerce_number(attr, value)
                else:
                    result[attr.key] = _coerce_choice(attr, value)
    return result


def validate_listing(
    pack: PackConfig,
    *,
    side: Side,
    name: str,
    price: float | Decimal | str | None = None,
    quantity: int = 1,
    notes: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> ValidatedListing:
    """Validate a whole listing. Raises :class:`ValidationError` on the first problem."""
    cleaned_name = _clean_text(name)
    rules = pack.validation
    if len(cleaned_name) < rules.name_min_length:
        raise ValidationError(
            f"name shorter than {rules.name_min_length}",
            user_message=f"The item name must be at least {rules.name_min_length} characters.",
        )
    if len(cleaned_name) > rules.name_max_length:
        raise ValidationError(
            f"name longer than {rules.name_max_length}",
            user_message=f"The item name must be {rules.name_max_length} characters or fewer.",
        )

    cleaned_notes = _clean_text(notes) if notes else None
    if cleaned_notes and len(cleaned_notes) > rules.notes_max_length:
        raise ValidationError(
            f"notes longer than {rules.notes_max_length}",
            user_message=f"Notes must be {rules.notes_max_length} characters or fewer.",
        )

    _check_prohibited(pack, cleaned_name, cleaned_notes)

    decimal_price: Decimal | None = None
    if price is not None and price != "":
        try:
            # ROUND_HALF_UP, not Decimal's default banker's rounding: 240.005
            # becoming 240.00 is not what anyone typing a price expects.
            decimal_price = Decimal(str(price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, ValueError):
            raise ValidationError(
                f"price {price!r} is not a number",
                user_message="Price must be a number.",
            ) from None
        if decimal_price < 0:
            raise ValidationError("price is negative", user_message="Price can't be negative.")
        if float(decimal_price) > rules.max_price:
            raise ValidationError(
                f"price above {rules.max_price}",
                user_message=f"Price must be at most {rules.max_price:,.0f}.",
            )
    elif pack.price.required and pack.price.enabled:
        label = pack.price.have_label if side is Side.HAVE else pack.price.want_label
        raise ValidationError(
            "price is required",
            user_message=f"**{label}** is required for this category.",
        )

    if quantity < 1:
        raise ValidationError("quantity below 1", user_message="Quantity must be at least 1.")
    max_quantity = min(rules.max_quantity, pack.quantity.max_quantity)
    if quantity > max_quantity:
        raise ValidationError(
            f"quantity above {max_quantity}",
            user_message=f"Quantity must be at most {max_quantity}.",
        )

    return ValidatedListing(
        name=cleaned_name,
        price=decimal_price,
        quantity=quantity,
        notes=cleaned_notes,
        attributes=validate_attributes(pack, side, attributes),
    )
