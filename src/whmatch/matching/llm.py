"""Optional LLM canonicalisation, behind the same interface as the rule normaliser.

The LLM4EM literature is consistent on two points: foundation models are very
good at *canonicalising* messy entity text zero-shot, and per-call cost and
latency make them unusable as the per-candidate-pair matcher at any scale. So
the model never sees a pair. It runs at most once per distinct raw string, on
cache miss, to turn "charizard vmax, NM 1st ed" into
``{name: "charizard vmax", condition: "Near mint", first_edition: true}`` --
after which classical scoring does all the comparing.

Four independent brakes keep the bill bounded:

1. **Disabled by default.** ``WHMATCH_LLM_NORMALIZATION_ENABLED=false``.
2. **Only on messy input.** Clean text never reaches the model; the rule
   normaliser already handles it.
3. **Two cache layers.** An in-process LRU in front of a Postgres table, so a
   restart does not re-buy every canonicalisation.
4. **A token-bucket ceiling.** When the per-minute budget is spent the
   normaliser degrades to rules rather than queueing.

Every failure path degrades to the rule normaliser. A listing is never rejected
because a model call failed.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import time
from collections import OrderedDict
from typing import Any, Protocol

from ..config import Settings
from ..enums import AttributeMatchMode
from ..logging_config import get_logger
from ..metrics import ERRORS
from ..packs.schema import PackConfig
from .normalize import NormalizedText, RuleNormalizer

log = get_logger(__name__)

SYSTEM_PROMPT = """\
You canonicalise short marketplace listing titles for a structured matching \
engine. You are given one raw listing title and the attribute vocabulary of its \
category.

Return the cleaned item name plus any attributes the text states explicitly.

Rules:
- The name is the item itself. Strip condition words, grades, prices, quantities, \
trade jargon ("WTB", "WTS", "LF", "PC"), emoji and decoration.
- Expand abbreviations you are confident about; leave anything ambiguous alone.
- Only fill an attribute the text actually states or unambiguously implies. \
Never guess, never infer from world knowledge, and never invent a plausible \
value. Use null when the text does not say.
- Attributes with a fixed vocabulary must use one of the listed values verbatim.
- Preserve the item's own language; do not translate.
- confidence is your own 0-1 estimate that this canonicalisation is faithful to \
the input. Be strict: below 0.5 means the text was too ambiguous to be useful.\
"""

#: Punctuation, casing and length signals that suggest the rule normaliser is
#: out of its depth. Deliberately conservative -- a false negative costs
#: nothing but a slightly worse match, a false positive costs an API call.
_MESSY_CHARS = set("()[]{}/\\|<>*~^_=+;:\"'`!?@#$%")


@functools.lru_cache(maxsize=1)
def _sdk_error_types() -> dict[str, type[Exception]]:
    """The SDK's typed exceptions, if the optional extra is installed.

    Resolved lazily and cached: importing ``anthropic`` at module scope would
    make the whole matcher depend on an optional package.
    """
    try:
        import anthropic
    except ImportError:
        return {}
    return {
        "rate_limit": anthropic.RateLimitError,
        "connection": anthropic.APIConnectionError,
        "status": anthropic.APIStatusError,
    }


def _classify_failure(exc: Exception) -> tuple[str, str]:
    """Label a failed call for the error metric. Most specific first."""
    types = _sdk_error_types()
    rate_limit = types.get("rate_limit")
    if rate_limit is not None and isinstance(exc, rate_limit):
        return "rate_limit", "rate limited"
    connection = types.get("connection")
    if connection is not None and isinstance(exc, connection):
        return "connection", "connection error"
    status = types.get("status")
    if status is not None and isinstance(exc, status):
        return f"status_{getattr(exc, 'status_code', 'unknown')}", str(exc)
    return "unexpected", f"{type(exc).__name__}: {exc}"


class NormalizationCache(Protocol):
    """Durable cache. The DB-backed implementation lives in the service layer."""

    async def get(self, cache_key: str) -> NormalizedText | None: ...

    async def put(self, cache_key: str, category: str, raw: str, value: NormalizedText) -> None: ...


class NullCache:
    """No durable cache -- used in tests and when the DB is unavailable."""

    async def get(self, cache_key: str) -> NormalizedText | None:
        return None

    async def put(self, cache_key: str, category: str, raw: str, value: NormalizedText) -> None:
        return None


class TokenBucket:
    """A simple refilling budget.

    Not a queue: when the budget is spent, callers are told so immediately and
    fall back to rules. Making a Discord interaction wait on a rate limiter
    would trade money for the thing users actually notice.
    """

    def __init__(self, capacity: int, per_seconds: float = 60.0) -> None:
        self.capacity = max(capacity, 1)
        self.per_seconds = per_seconds
        self._tokens = float(self.capacity)
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def try_acquire(self, amount: float = 1.0) -> bool:
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._updated
            self._updated = now
            self._tokens = min(
                self.capacity, self._tokens + elapsed * (self.capacity / self.per_seconds)
            )
            if self._tokens >= amount:
                self._tokens -= amount
                return True
            return False

    @property
    def available(self) -> float:
        return self._tokens


def cache_key_for(pack: PackConfig, raw: str) -> str:
    """Stable key over the pack *version* and the raw text.

    Including the version means editing a pack's vocabulary invalidates its
    cached canonicalisations rather than silently serving stale ones.
    """
    material = f"{pack.category}:{pack.version}:{' '.join(raw.split()).casefold()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def needs_llm(raw: str, rule_result: NormalizedText, pack: PackConfig) -> bool:
    """Decide whether this string is messy enough to be worth a model call.

    The rule normaliser handles ordinary input well, so the model is reserved
    for text it visibly mangles: heavy punctuation, many tokens, listings that
    bundle attributes into the title, or a name that normalised to almost
    nothing.
    """
    stripped = raw.strip()
    if not stripped:
        return False
    if len(rule_result.norm) < pack.validation.name_min_length:
        return True

    punctuation = sum(1 for ch in stripped if ch in _MESSY_CHARS)
    if punctuation >= 3:
        return True
    # A comma or slash usually means the poster packed attributes into the
    # title -- "charizard vmax, NM, PSA 9" -- which is exactly the shape the
    # rule normaliser flattens into one meaningless name.
    if stripped.count(",") + stripped.count("/") >= 2:
        return True
    if len(rule_result.tokens) > 8:
        return True
    # Losing more than half the characters means the rules deleted a lot.
    return len(rule_result.norm) * 2 < len(stripped) and len(stripped) > 20


def build_output_schema(pack: PackConfig) -> dict[str, Any]:
    """A JSON schema for structured outputs, derived from the pack.

    Constraint-style keywords (``minimum``, ``maxLength``) are not supported by
    structured outputs, so bounds are enforced after parsing instead. Every
    object sets ``additionalProperties: false``, which structured outputs
    requires.
    """
    attribute_properties: dict[str, Any] = {}
    for attr in pack.attributes:
        nullable_string: dict[str, Any]
        if attr.choices and attr.mode in (
            AttributeMatchMode.EXACT,
            AttributeMatchMode.ORDINAL,
        ):
            nullable_string = {
                "anyOf": [
                    {"type": "string", "enum": list(attr.choices)},
                    {"type": "null"},
                ]
            }
        elif attr.type == "boolean":
            nullable_string = {"anyOf": [{"type": "boolean"}, {"type": "null"}]}
        elif attr.type in ("number", "integer"):
            nullable_string = {"anyOf": [{"type": "number"}, {"type": "null"}]}
        else:
            nullable_string = {"anyOf": [{"type": "string"}, {"type": "null"}]}
        nullable_string["description"] = attr.description or attr.label
        attribute_properties[attr.key] = nullable_string

    return {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The item itself, with condition/price/jargon removed.",
            },
            "attributes": {
                "type": "object",
                "properties": attribute_properties,
                "required": sorted(attribute_properties),
                "additionalProperties": False,
            },
            "confidence": {
                "type": "number",
                "description": "0-1 estimate that this canonicalisation is faithful.",
            },
        },
        "required": ["name", "attributes", "confidence"],
        "additionalProperties": False,
    }


def _user_prompt(raw: str, pack: PackConfig) -> str:
    lines = [f"Category: {pack.display_name} ({pack.category})"]
    if pack.description:
        lines.append(f"Category description: {pack.description}")
    if pack.abbreviations:
        known = ", ".join(f"{k} = {v}" for k, v in list(pack.abbreviations.items())[:40])
        lines.append(f"Known abbreviations in this category: {known}")
    lines.append("")
    lines.append(f"Raw listing title:\n{raw.strip()[:400]}")
    return "\n".join(lines)


class LLMNormalizer:
    """Rule normalisation, with a model consulted only for the messy tail."""

    source = "llm"

    def __init__(
        self,
        settings: Settings,
        *,
        rules: RuleNormalizer | None = None,
        cache: NormalizationCache | None = None,
        client: Any | None = None,
    ) -> None:
        self._settings = settings
        self._rules = rules or RuleNormalizer()
        self._cache: NormalizationCache = cache or NullCache()
        self._memory: OrderedDict[str, NormalizedText] = OrderedDict()
        self._memory_limit = settings.llm_cache_size
        self._bucket = TokenBucket(settings.llm_max_calls_per_minute)
        self._schema_cache: dict[str, dict[str, Any]] = {}
        self._client = client
        self._client_lock = asyncio.Lock()

    # --- client -----------------------------------------------------------
    async def _get_client(self) -> Any | None:
        """Build the async client lazily so importing this module needs no SDK."""
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is not None:
                return self._client
            try:
                from anthropic import AsyncAnthropic
            except ImportError:
                log.error("llm.sdk_missing", hint="pip install 'whmatch[llm]'")
                return None
            key = self._settings.anthropic_api_key
            self._client = AsyncAnthropic(
                api_key=key.get_secret_value() if key else None,
                timeout=self._settings.llm_timeout_seconds,
                max_retries=self._settings.llm_max_retries,
            )
            return self._client

    def _schema_for(self, pack: PackConfig) -> dict[str, Any]:
        key = f"{pack.category}:{pack.version}"
        schema = self._schema_cache.get(key)
        if schema is None:
            schema = build_output_schema(pack)
            self._schema_cache[key] = schema
        return schema

    # --- memory cache -----------------------------------------------------
    def _memory_get(self, key: str) -> NormalizedText | None:
        value = self._memory.get(key)
        if value is not None:
            self._memory.move_to_end(key)
        return value

    def _memory_put(self, key: str, value: NormalizedText) -> None:
        self._memory[key] = value
        self._memory.move_to_end(key)
        while len(self._memory) > self._memory_limit:
            self._memory.popitem(last=False)

    # --- entry point ------------------------------------------------------
    async def normalize(self, raw: str, pack: PackConfig) -> NormalizedText:
        rule_result = self._rules.normalize_sync(raw, pack)

        if not self._settings.llm_normalization_enabled:
            return rule_result
        if not needs_llm(raw, rule_result, pack):
            return rule_result

        key = cache_key_for(pack, raw)
        cached = self._memory_get(key)
        if cached is not None:
            return cached
        cached = await self._cache.get(key)
        if cached is not None:
            self._memory_put(key, cached)
            return cached

        if not await self._bucket.try_acquire():
            log.info("llm.budget_exhausted", category=pack.category)
            return rule_result

        result = await self._call_model(raw, pack, rule_result)
        if result is None:
            return rule_result

        self._memory_put(key, result)
        try:
            await self._cache.put(key, pack.category, raw, result)
        except Exception as exc:  # noqa: BLE001 - a cache write must not fail ingest
            log.warning("llm.cache_write_failed", error=str(exc))
        return result

    async def _call_model(
        self, raw: str, pack: PackConfig, rule_result: NormalizedText
    ) -> NormalizedText | None:
        client = await self._get_client()
        if client is None:
            return None

        try:
            response = await client.messages.create(
                model=self._settings.llm_model,
                max_tokens=self._settings.llm_max_tokens,
                system=SYSTEM_PROMPT,
                output_config={
                    "effort": self._settings.llm_effort,
                    "format": {"type": "json_schema", "schema": self._schema_for(pack)},
                },
                messages=[{"role": "user", "content": _user_prompt(raw, pack)}],
            )
        except Exception as exc:  # noqa: BLE001 - normalisation must never break ingest
            # One handler, because every failure here has the same remedy: fall
            # back to the rule normaliser. The typed classification below is for
            # the metric label, not for a retry decision -- and resolving the
            # SDK's exception classes lazily keeps this path working when the
            # optional `llm` extra is not installed.
            kind, detail = _classify_failure(exc)
            ERRORS.inc(component="llm", type=kind)
            log.warning("llm.call_failed", kind=kind, detail=detail)
            return None

        # Safety classifiers can decline a request; the call still returns 200
        # with an empty or partial body, so check before touching content.
        if response.stop_reason == "refusal":
            log.info("llm.refused", category=pack.category)
            return None
        if response.stop_reason == "max_tokens":
            log.warning("llm.truncated", category=pack.category)
            return None

        return self._parse(response, pack, rule_result)

    def _parse(
        self, response: Any, pack: PackConfig, rule_result: NormalizedText
    ) -> NormalizedText | None:
        text = next(
            (block.text for block in response.content if getattr(block, "type", None) == "text"),
            None,
        )
        if not text:
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            ERRORS.inc(component="llm", type="bad_json")
            return None

        confidence = data.get("confidence")
        confidence = float(confidence) if isinstance(confidence, int | float) else 0.0
        confidence = min(max(confidence, 0.0), 1.0)
        if confidence < 0.5:
            log.info("llm.low_confidence", confidence=confidence, category=pack.category)
            return None

        # Re-run the deterministic normaliser over the model's cleaned name so
        # the stored form obeys exactly the same rules as every other listing.
        # Without this, LLM-touched listings would be indexed differently from
        # rule-only ones and would silently fail to block against them.
        name = str(data.get("name") or "").strip()
        if not name:
            return None
        canonical = self._rules.normalize_sync(name, pack)
        if len(canonical.norm) < pack.validation.name_min_length:
            return None

        inferred = self._clean_attributes(data.get("attributes"), pack)
        return NormalizedText(
            raw=rule_result.raw,
            norm=canonical.norm,
            tokens=canonical.tokens,
            inferred=inferred,
            confidence=confidence,
            source=self.source,
        )

    @staticmethod
    def _clean_attributes(raw_attributes: Any, pack: PackConfig) -> dict[str, Any]:
        """Drop nulls and anything outside the pack's declared vocabulary."""
        if not isinstance(raw_attributes, dict):
            return {}
        allowed = pack.attribute_map
        cleaned: dict[str, Any] = {}
        for key, value in raw_attributes.items():
            attr = allowed.get(key)
            if attr is None or value is None or value == "":
                continue
            if attr.choices is not None and str(value) not in attr.choices:
                continue
            if isinstance(value, int | float) and not isinstance(value, bool):
                if attr.min_value is not None and value < attr.min_value:
                    continue
                if attr.max_value is not None and value > attr.max_value:
                    continue
            cleaned[key] = value
        return cleaned
