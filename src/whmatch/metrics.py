"""A tiny, dependency-free Prometheus-compatible metrics registry.

The Google SRE book's "Monitoring Distributed Systems" chapter names four
golden signals -- latency, traffic, errors, saturation -- and the instruments
below are grouped to make each one directly readable:

    latency     ``whmatch_interaction_latency_seconds``, ``..._match_latency_seconds``
    traffic     ``whmatch_interactions_total``, ``whmatch_listings_created_total``
    errors      ``whmatch_errors_total``, ``whmatch_outbox_failed_total``
    saturation  ``whmatch_outbox_backlog``, ``whmatch_db_pool_in_use``

This is deliberately hand-rolled rather than pulling in ``prometheus_client``:
the exposition format is a dozen lines of text, and keeping it in-tree means
the pure-logic test tier needs no extra install.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Final

_NAME_OK: Final = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_:")

DEFAULT_BUCKETS: Final[tuple[float, ...]] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)


def _validate_name(name: str) -> str:
    if not name or name[0].isdigit() or not set(name) <= _NAME_OK:
        raise ValueError(f"invalid metric name: {name!r}")
    return name


def _escape_label_value(value: str) -> str:
    return value.replace("\\", r"\\").replace("\n", r"\n").replace('"', r"\"")


def _format_value(value: float) -> str:
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if math.isnan(value):
        return "NaN"
    return repr(float(value))


class _Metric:
    """Shared label bookkeeping for every instrument type."""

    kind: str = "untyped"

    def __init__(self, name: str, documentation: str, labelnames: Sequence[str] = ()) -> None:
        self.name = _validate_name(name)
        self.documentation = documentation
        self.labelnames: tuple[str, ...] = tuple(_validate_name(n) for n in labelnames)
        self._lock = threading.Lock()

    def _key(self, labels: Mapping[str, str]) -> tuple[str, ...]:
        if set(labels) != set(self.labelnames):
            raise ValueError(
                f"{self.name} expects labels {self.labelnames!r}, got {tuple(labels)!r}"
            )
        return tuple(str(labels[n]) for n in self.labelnames)

    def _label_suffix(self, key: Sequence[str], extra: tuple[str, str] | None = None) -> str:
        pairs = [
            f'{n}="{_escape_label_value(v)}"' for n, v in zip(self.labelnames, key, strict=True)
        ]
        if extra is not None:
            pairs.append(f'{extra[0]}="{_escape_label_value(extra[1])}"')
        return "{" + ",".join(pairs) + "}" if pairs else ""

    def render(self) -> list[str]:  # pragma: no cover - overridden
        raise NotImplementedError

    def _header(self) -> list[str]:
        return [
            f"# HELP {self.name} {self.documentation}",
            f"# TYPE {self.name} {self.kind}",
        ]


class Counter(_Metric):
    """A monotonically increasing count. Traffic and errors."""

    kind = "counter"

    def __init__(self, name: str, documentation: str, labelnames: Sequence[str] = ()) -> None:
        super().__init__(name, documentation, labelnames)
        self._values: dict[tuple[str, ...], float] = {}
        if not self.labelnames:
            self._values[()] = 0.0

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        if amount < 0:
            raise ValueError("counters may not decrease")
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        return self._values.get(self._key(labels), 0.0)

    def render(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        return self._header() + [
            f"{self.name}{self._label_suffix(k)} {_format_value(v)}" for k, v in items
        ]


class Gauge(_Metric):
    """A value that goes up and down. Saturation."""

    kind = "gauge"

    def __init__(self, name: str, documentation: str, labelnames: Sequence[str] = ()) -> None:
        super().__init__(name, documentation, labelnames)
        self._values: dict[tuple[str, ...], float] = {}
        if not self.labelnames:
            self._values[()] = 0.0

    def set(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = float(value)

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def dec(self, amount: float = 1.0, **labels: str) -> None:
        self.inc(-amount, **labels)

    def value(self, **labels: str) -> float:
        return self._values.get(self._key(labels), 0.0)

    def render(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        return self._header() + [
            f"{self.name}{self._label_suffix(k)} {_format_value(v)}" for k, v in items
        ]


class Histogram(_Metric):
    """Cumulative bucket counts plus sum and count. Latency."""

    kind = "histogram"

    def __init__(
        self,
        name: str,
        documentation: str,
        labelnames: Sequence[str] = (),
        buckets: Sequence[float] = DEFAULT_BUCKETS,
    ) -> None:
        super().__init__(name, documentation, labelnames)
        bounds = sorted(float(b) for b in buckets if not math.isinf(b))
        if not bounds:
            raise ValueError("histogram needs at least one finite bucket")
        self.upper_bounds: tuple[float, ...] = (*bounds, math.inf)
        self._buckets: dict[tuple[str, ...], list[int]] = {}
        self._sums: dict[tuple[str, ...], float] = {}
        self._counts: dict[tuple[str, ...], int] = {}

    def observe(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            counts = self._buckets.setdefault(key, [0] * len(self.upper_bounds))
            for i, bound in enumerate(self.upper_bounds):
                if value <= bound:
                    counts[i] += 1
            self._sums[key] = self._sums.get(key, 0.0) + value
            self._counts[key] = self._counts.get(key, 0) + 1

    @contextmanager
    def time(self, **labels: str) -> Iterator[None]:
        """Observe the wall-clock duration of the block, even if it raises."""
        start = time.perf_counter()
        try:
            yield
        finally:
            self.observe(time.perf_counter() - start, **labels)

    def count(self, **labels: str) -> int:
        return self._counts.get(self._key(labels), 0)

    def sum(self, **labels: str) -> float:
        return self._sums.get(self._key(labels), 0.0)

    def render(self) -> list[str]:
        with self._lock:
            keys = sorted(self._counts)
            snapshot = {k: (list(self._buckets[k]), self._sums[k], self._counts[k]) for k in keys}
        lines = self._header()
        for key, (counts, total, n) in snapshot.items():
            # observe() bumps every bucket whose bound the value clears, so the
            # stored counts are already cumulative -- exactly what `le` means.
            for bound, cumulative in zip(self.upper_bounds, counts, strict=True):
                suffix = self._label_suffix(key, ("le", _format_value(bound)))
                lines.append(f"{self.name}_bucket{suffix} {cumulative}")
            lines.append(f"{self.name}_sum{self._label_suffix(key)} {_format_value(total)}")
            lines.append(f"{self.name}_count{self._label_suffix(key)} {n}")
        return lines


class Registry:
    """Holds instruments and renders the Prometheus text exposition format."""

    def __init__(self) -> None:
        self._metrics: dict[str, _Metric] = {}
        self._lock = threading.Lock()

    def register(self, metric: _Metric) -> _Metric:
        with self._lock:
            if metric.name in self._metrics:
                raise ValueError(f"metric already registered: {metric.name}")
            self._metrics[metric.name] = metric
        return metric

    def counter(self, name: str, doc: str, labelnames: Sequence[str] = ()) -> Counter:
        c = Counter(name, doc, labelnames)
        self.register(c)
        return c

    def gauge(self, name: str, doc: str, labelnames: Sequence[str] = ()) -> Gauge:
        g = Gauge(name, doc, labelnames)
        self.register(g)
        return g

    def histogram(
        self,
        name: str,
        doc: str,
        labelnames: Sequence[str] = (),
        buckets: Sequence[float] = DEFAULT_BUCKETS,
    ) -> Histogram:
        h = Histogram(name, doc, labelnames, buckets)
        self.register(h)
        return h

    def render(self) -> str:
        with self._lock:
            metrics = [self._metrics[n] for n in sorted(self._metrics)]
        lines: list[str] = []
        for m in metrics:
            lines.extend(m.render())
        return "\n".join(lines) + "\n"


REGISTRY = Registry()

# --- Traffic -----------------------------------------------------------------
INTERACTIONS = REGISTRY.counter(
    "whmatch_interactions_total", "Slash-command interactions handled.", ["command", "outcome"]
)
LISTINGS_CREATED = REGISTRY.counter(
    "whmatch_listings_created_total", "Listings accepted.", ["category", "side"]
)
MATCH_EVENTS = REGISTRY.counter(
    "whmatch_match_events_total", "Scored candidate pairs by decision.", ["category", "decision"]
)
NOTIFICATIONS_DELIVERED = REGISTRY.counter(
    "whmatch_notifications_delivered_total", "Outbox rows delivered.", ["channel"]
)
TRADES_CONFIRMED = REGISTRY.counter(
    "whmatch_trades_confirmed_total", "Trades confirmed by both parties."
)

# --- Errors ------------------------------------------------------------------
ERRORS = REGISTRY.counter(
    "whmatch_errors_total", "Handled and unhandled errors.", ["component", "type"]
)
OUTBOX_FAILED = REGISTRY.counter(
    "whmatch_outbox_failed_total", "Outbox rows that exhausted their retries."
)
DISCORD_INVALID_RESPONSES = REGISTRY.counter(
    "whmatch_discord_invalid_responses_total",
    "401/403/429 responses -- the Cloudflare invalid-request budget.",
    ["status"],
)

# --- Latency -----------------------------------------------------------------
INTERACTION_LATENCY = REGISTRY.histogram(
    "whmatch_interaction_latency_seconds", "Slash-command handler duration.", ["command"]
)
MATCH_LATENCY = REGISTRY.histogram(
    "whmatch_match_latency_seconds",
    "Blocking + scoring duration for one new listing.",
    ["category"],
)
DELIVERY_LATENCY = REGISTRY.histogram(
    "whmatch_delivery_latency_seconds",
    "Time from outbox insert to successful delivery.",
    buckets=(0.5, 1, 2, 5, 10, 30, 60, 300, 900, 3600),
)

# --- Saturation --------------------------------------------------------------
OUTBOX_BACKLOG = REGISTRY.gauge(
    "whmatch_outbox_backlog", "Pending outbox rows that are due for delivery."
)
DB_POOL_IN_USE = REGISTRY.gauge(
    "whmatch_db_pool_in_use", "Connections checked out of the SQLAlchemy pool."
)
ACTIVE_LISTINGS = REGISTRY.gauge(
    "whmatch_active_listings", "Active listings, by category and side.", ["category", "side"]
)
INVALID_REQUEST_BUDGET_USED = REGISTRY.gauge(
    "whmatch_invalid_request_budget_used",
    "Fraction of the rolling invalid-request budget consumed (0..1).",
)
CANDIDATES_SCORED = REGISTRY.histogram(
    "whmatch_candidates_scored",
    "Candidate pairs scored per new listing (blocking selectivity).",
    buckets=(1, 2, 5, 10, 25, 50, 100, 250, 500, 1000),
)
