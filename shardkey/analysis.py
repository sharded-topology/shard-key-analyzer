"""Distribution, skew and cross-shard-risk analysis for a candidate shard key.

The pipeline is:

1. map every sampled value through a vindex to a keyspace ID (:mod:`shardkey.vindexes`)
2. route each keyspace ID to a shard (:mod:`shardkey.keyrange`)
3. summarise the resulting distribution as :class:`KeyAnalysis`

The metrics are deliberately boring and standard so they can be reasoned about:
max/mean ratio, Gini coefficient, coefficient of variation and normalised Shannon
entropy.  The one opinionated addition is **heavy-hitter detection**: a single
value whose own frequency exceeds one shard's fair share of the keyspace can never
be balanced by *any* vindex, because a vindex maps one value to exactly one shard.
Surfacing those values is usually the single most actionable output of the tool.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .keyrange import ShardLayout
from .sources import ValueSample, is_null
from .vindexes import Vindex, VindexError

__all__ = [
    "ShardLoad",
    "HeavyHitter",
    "SkewMetrics",
    "FanoutReport",
    "KeyAnalysis",
    "AnalysisError",
    "analyse_key",
    "compare_candidates",
    "gini",
    "coefficient_of_variation",
    "normalised_entropy",
    "extract_predicate_values",
    "fanout_from_query_log",
    "fanout_from_co_access",
]

_EQUALITY = re.compile(
    r"\b{column}\b\s*(?:=|<=>)\s*(?P<value>'[^']*'|\"[^\"]*\"|-?\d+)", re.IGNORECASE
)
_IN_LIST = re.compile(r"\b{column}\b\s+IN\s*\((?P<values>[^)]*)\)", re.IGNORECASE)
_LITERAL = re.compile(r"'([^']*)'|\"([^\"]*)\"|(-?\d+)")


class AnalysisError(ValueError):
    """Raised when a sample cannot be analysed against the given layout."""


@dataclass(frozen=True)
class ShardLoad:
    """How many sampled rows a single shard would own."""

    name: str
    rows: int
    share: float
    expected_share: float

    @property
    def ratio(self) -> float:
        """Observed share divided by the shard's fair share of the keyspace."""
        if self.expected_share <= 0:
            return float("inf") if self.rows else 0.0
        return self.share / self.expected_share


@dataclass(frozen=True)
class HeavyHitter:
    """A single value frequent enough to overload a shard on its own."""

    value: str
    rows: int
    share: float
    shard: str
    #: True when this one value exceeds a shard's fair share of the keyspace.
    unbalanceable: bool


@dataclass(frozen=True)
class SkewMetrics:
    """Standard dispersion metrics over the per-shard row counts."""

    max_mean_ratio: float
    gini: float
    coefficient_of_variation: float
    normalised_entropy: float
    max_shard: str
    min_shard: str

    def verdict(self) -> str:
        """A one-word assessment of the distribution."""
        if self.max_mean_ratio <= 1.10:
            return "excellent"
        if self.max_mean_ratio <= 1.25:
            return "good"
        if self.max_mean_ratio <= 2.0:
            return "marginal"
        return "poor"


@dataclass(frozen=True)
class FanoutReport:
    """Estimated query fanout under a candidate key."""

    source: str
    queries: int
    single_shard: int
    scatter: int
    #: fanout (number of shards touched) -> number of queries
    distribution: dict[int, int] = field(default_factory=dict)
    unparsed: int = 0

    @property
    def single_shard_pct(self) -> float:
        """Percentage of analysed queries that would route to exactly one shard."""
        return 100.0 * self.single_shard / self.queries if self.queries else 0.0

    @property
    def mean_fanout(self) -> float:
        """Average number of shards touched per analysed query."""
        total = sum(fanout * count for fanout, count in self.distribution.items())
        counted = sum(self.distribution.values())
        return total / counted if counted else 0.0


@dataclass(frozen=True)
class KeyAnalysis:
    """The full result of analysing one candidate shard key."""

    column: str
    vindex: str
    vindex_algorithm: str
    origin: str
    shard_count: int
    total_rows: int
    mapped_rows: int
    null_rows: int
    unmappable_rows: int
    distinct_values: int
    loads: tuple[ShardLoad, ...]
    metrics: SkewMetrics
    hot_shards: tuple[ShardLoad, ...]
    heavy_hitters: tuple[HeavyHitter, ...]
    hot_threshold: float
    #: Every value whose own frequency exceeds a shard's fair share, regardless of
    #: how many heavy hitters ``top_n`` asked to *display*.  Scoring uses this so
    #: that ``--top-n 0`` cannot flatter a badly skewed key.
    unbalanceable: tuple[HeavyHitter, ...] = ()
    fanout: FanoutReport | None = None
    warnings: tuple[str, ...] = ()

    @property
    def null_rate(self) -> float:
        """Percentage of sampled rows that were NULL or empty."""
        return 100.0 * self.null_rows / self.total_rows if self.total_rows else 0.0

    @property
    def cardinality_ratio(self) -> float:
        """Distinct values per shard -- below ~10 the key is too coarse."""
        return self.distinct_values / self.shard_count if self.shard_count else 0.0

    def score(self) -> float:
        """Score the candidate from 0 (unusable) to 100 (ideal), higher is better.

        The weighting is: 45 points for balance (normalised entropy), 25 for the
        absence of unbalanceable heavy hitters, 15 for single-shard query
        routing, 10 for cardinality headroom and 5 for a low null rate.
        """
        balance = 45.0 * max(0.0, min(1.0, self.metrics.normalised_entropy))

        hitter_share = sum(h.share for h in self.unbalanceable)
        hitters = 25.0 * max(0.0, 1.0 - hitter_share * self.shard_count)

        if self.fanout and self.fanout.queries:
            routing = 15.0 * (self.fanout.single_shard_pct / 100.0)
        else:
            routing = 15.0 * max(0.0, min(1.0, self.metrics.normalised_entropy))

        headroom = 10.0 * min(1.0, math.log10(max(self.cardinality_ratio, 1.0) + 1) / 2.0)
        nulls = 5.0 * max(0.0, 1.0 - self.null_rate / 5.0)
        return round(balance + hitters + routing + headroom + nulls, 1)

    def reasons(self) -> list[str]:
        """Human-readable bullet points explaining the score."""
        notes: list[str] = []
        notes.append(
            f"distribution is {self.metrics.verdict()} "
            f"(max/mean {self.metrics.max_mean_ratio:.2f}x, Gini {self.metrics.gini:.3f})"
        )
        if self.unbalanceable:
            worst = self.unbalanceable[0]
            notes.append(
                f"{len(self.unbalanceable)} value(s) exceed a shard's fair share on their own -- "
                f"{worst.value!r} alone is {worst.share * 100:.1f}% of rows and pins to {worst.shard}"
            )
        else:
            notes.append("no single value exceeds a shard's fair share")
        if self.hot_shards:
            names = ", ".join(load.name for load in self.hot_shards)
            notes.append(
                f"{len(self.hot_shards)} hot shard(s) above {self.hot_threshold:.2f}x fair share: {names}"
            )
        if self.cardinality_ratio < 10:
            notes.append(
                f"only {self.cardinality_ratio:.1f} distinct values per shard -- too coarse to rebalance"
            )
        if self.null_rate > 0:
            notes.append(f"{self.null_rate:.2f}% of rows have a NULL/empty key")
        if self.unmappable_rows:
            notes.append(f"{self.unmappable_rows} row(s) could not be mapped by this vindex")
        if self.fanout and self.fanout.queries:
            notes.append(
                f"{self.fanout.single_shard_pct:.1f}% of sampled queries are single-shard "
                f"(mean fanout {self.fanout.mean_fanout:.2f} shards)"
            )
        return notes


# --------------------------------------------------------------------------- #
# Metric primitives
# --------------------------------------------------------------------------- #


def gini(counts: Sequence[float]) -> float:
    """Gini coefficient of *counts*: 0.0 is perfectly even, 1.0 maximally skewed."""
    values = sorted(float(c) for c in counts)
    total = sum(values)
    n = len(values)
    if n == 0 or total <= 0:
        return 0.0
    weighted = sum((index + 1) * value for index, value in enumerate(values))
    return max(0.0, (2.0 * weighted) / (n * total) - (n + 1.0) / n)


def coefficient_of_variation(counts: Sequence[float]) -> float:
    """Standard deviation divided by the mean (population form)."""
    values = [float(c) for c in counts]
    n = len(values)
    if n == 0:
        return 0.0
    mean = sum(values) / n
    if mean == 0:
        return 0.0
    variance = sum((value - mean) ** 2 for value in values) / n
    return math.sqrt(variance) / mean


def normalised_entropy(counts: Sequence[float]) -> float:
    """Shannon entropy of the distribution divided by ``log(len(counts))``.

    1.0 means every shard carries exactly its share; 0.0 means one shard has
    everything.  With a single shard the result is defined as 1.0.
    """
    values = [float(c) for c in counts if c >= 0]
    total = sum(values)
    n = len(values)
    if n <= 1:
        return 1.0
    if total <= 0:
        return 0.0
    entropy = 0.0
    for value in values:
        if value > 0:
            p = value / total
            entropy -= p * math.log(p)
    return min(1.0, entropy / math.log(n))


# --------------------------------------------------------------------------- #
# Query fanout
# --------------------------------------------------------------------------- #


def extract_predicate_values(query: str, column: str) -> list[str] | None:
    """Return the literal values *column* is constrained to in *query*.

    Returns an empty list when the column is referenced but not usefully
    constrained, and ``None`` when there is no predicate on the column at all
    (which VTGate must answer with a scatter-gather).
    """
    pattern = re.escape(column)
    values: list[str] = []
    for match in re.finditer(_IN_LIST.pattern.format(column=pattern), query, re.IGNORECASE):
        for literal in _LITERAL.finditer(match.group("values")):
            values.append(next(group for group in literal.groups() if group is not None))
    for match in re.finditer(_EQUALITY.pattern.format(column=pattern), query, re.IGNORECASE):
        raw = match.group("value")
        values.append(raw[1:-1] if raw[:1] in {"'", '"'} else raw)
    if values:
        return values
    if re.search(rf"\b{pattern}\b", query, re.IGNORECASE):
        return []
    return None


def _route(values: Iterable[Any], vindex: Vindex, layout: ShardLayout) -> set[int]:
    shards: set[int] = set()
    for value in values:
        try:
            shards.add(layout.index_for(vindex.map(value)))
        except VindexError:
            return set(range(len(layout)))
    return shards


def fanout_from_query_log(
    queries: Sequence[str], column: str, vindex: Vindex, layout: ShardLayout
) -> FanoutReport:
    """Estimate per-query shard fanout from a log of sample queries.

    A query with no predicate on *column* is counted as a full scatter across every
    shard; an equality predicate routes to one shard; an ``IN`` list routes to the
    distinct shards its literals map to.
    """
    shard_count = len(layout)
    distribution: Counter[int] = Counter()
    single = scatter = unparsed = 0
    analysed = 0

    for raw in queries:
        query = raw.strip()
        if not query or query.startswith(("#", "--")):
            continue
        analysed += 1
        predicate = extract_predicate_values(query, column)
        if predicate is None or predicate == []:
            fanout = shard_count
            unparsed += 1 if predicate == [] else 0
        else:
            fanout = len(_route(predicate, vindex, layout)) or shard_count
        distribution[fanout] += 1
        if fanout == 1:
            single += 1
        elif fanout == shard_count and shard_count > 1:
            scatter += 1

    return FanoutReport(
        source="query log",
        queries=analysed,
        single_shard=single,
        scatter=scatter,
        distribution=dict(sorted(distribution.items())),
        unparsed=unparsed,
    )


def fanout_from_co_access(
    key_values: Sequence[Any],
    group_values: Sequence[Any],
    vindex: Vindex,
    layout: ShardLayout,
    group_column: str = "group",
) -> FanoutReport:
    """Estimate fanout from a co-access grouping column.

    Rows sharing a *group* value are assumed to be fetched together (an order and
    its line items, a tenant and its users).  The fanout of that access is the
    number of distinct shards the group's shard-key values land on.
    """
    if len(key_values) != len(group_values):
        raise AnalysisError(
            f"co-access column has {len(group_values)} values but the key has {len(key_values)}"
        )
    groups: dict[Any, set[int]] = {}
    for key, group in zip(key_values, group_values, strict=True):
        if is_null(group) or is_null(key):
            continue
        try:
            shard = layout.index_for(vindex.map(key))
        except VindexError:
            shard = -1
        bucket = groups.setdefault(group, set())
        if shard < 0:
            bucket.update(range(len(layout)))
        else:
            bucket.add(shard)

    distribution: Counter[int] = Counter()
    single = scatter = 0
    for shards in groups.values():
        fanout = len(shards)
        distribution[fanout] += 1
        if fanout == 1:
            single += 1
        elif fanout == len(layout) and len(layout) > 1:
            scatter += 1

    return FanoutReport(
        source=f"co-access on {group_column}",
        queries=len(groups),
        single_shard=single,
        scatter=scatter,
        distribution=dict(sorted(distribution.items())),
    )


# --------------------------------------------------------------------------- #
# Main entry point
# --------------------------------------------------------------------------- #


def analyse_key(
    sample: ValueSample,
    vindex: Vindex,
    layout: ShardLayout,
    hot_threshold: float = 1.5,
    top_n: int = 10,
    fanout: FanoutReport | None = None,
) -> KeyAnalysis:
    """Analyse one candidate shard key against a shard layout.

    *hot_threshold* is a multiple of a shard's fair share of the keyspace; a shard
    carrying more than that is reported as hot.  *top_n* bounds the number of
    heavy-hitter values returned.
    """
    if hot_threshold <= 0:
        raise AnalysisError("hot-shard threshold must be positive")
    shard_count = len(layout)
    counts = [0] * shard_count
    warnings: list[str] = []
    frequencies: Counter[str] = Counter()
    value_shard: dict[str, str] = {}
    mapped = 0
    unmappable = 0
    null_rows = 0
    distinct: set[str] = set()

    if vindex.scatters:
        warnings.append(
            f"{vindex.name} resolves rows through a lookup table: every unindexed read "
            "is a scatter-gather and the distribution below cannot be simulated offline"
        )

    for value in sample.values:
        if is_null(value):
            null_rows += 1
            continue
        key = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
        distinct.add(key)
        try:
            keyspace_id = vindex.map(value)
        except VindexError as exc:
            unmappable += 1
            if len(warnings) < 5 and str(exc) not in warnings:
                warnings.append(str(exc))
            continue
        index = layout.index_for(keyspace_id)
        counts[index] += 1
        mapped += 1
        frequencies[key] += 1
        value_shard.setdefault(key, layout.shards[index].name)

    total = len(sample.values)
    expected = layout.expected_share()
    loads = tuple(
        ShardLoad(
            name=layout.shards[i].name,
            rows=counts[i],
            share=counts[i] / mapped if mapped else 0.0,
            expected_share=expected[i],
        )
        for i in range(shard_count)
    )

    mean = mapped / shard_count if shard_count else 0.0
    max_load = max(loads, key=lambda load: load.rows) if loads else None
    min_load = min(loads, key=lambda load: load.rows) if loads else None
    metrics = SkewMetrics(
        max_mean_ratio=(max(counts) / mean) if mean else 0.0,
        gini=gini(counts),
        coefficient_of_variation=coefficient_of_variation(counts),
        normalised_entropy=normalised_entropy(counts),
        max_shard=max_load.name if max_load else "",
        min_shard=min_load.name if min_load else "",
    )

    hot = tuple(load for load in loads if load.ratio > hot_threshold and load.rows)
    fair_share = 1.0 / shard_count if shard_count else 1.0

    def _hitter(value: str, count: int) -> HeavyHitter:
        share = count / mapped if mapped else 0.0
        return HeavyHitter(
            value=value,
            rows=count,
            share=share,
            shard=value_shard.get(value, "?"),
            unbalanceable=share > fair_share,
        )

    hitters = tuple(
        _hitter(value, count) for value, count in frequencies.most_common(max(top_n, 0))
    )
    # Computed over the *whole* frequency table, not just the displayed top N.
    threshold_rows = fair_share * mapped
    unbalanceable = tuple(
        _hitter(value, count)
        for value, count in frequencies.most_common()
        if count > threshold_rows
    )

    return KeyAnalysis(
        column=sample.column,
        vindex=vindex.name,
        vindex_algorithm=vindex.algorithm,
        origin=sample.origin,
        shard_count=shard_count,
        total_rows=total,
        mapped_rows=mapped,
        null_rows=null_rows,
        unmappable_rows=unmappable,
        distinct_values=len(distinct),
        loads=loads,
        metrics=metrics,
        hot_shards=hot,
        heavy_hitters=hitters,
        hot_threshold=hot_threshold,
        unbalanceable=unbalanceable,
        fanout=fanout,
        warnings=tuple(warnings),
    )


def compare_candidates(analyses: Sequence[KeyAnalysis]) -> list[KeyAnalysis]:
    """Rank *analyses* best-first by :meth:`KeyAnalysis.score`."""
    if not analyses:
        raise AnalysisError("nothing to compare")
    return sorted(analyses, key=lambda a: (-a.score(), a.metrics.max_mean_ratio, a.column))
