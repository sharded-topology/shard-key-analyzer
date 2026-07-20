"""Context-sensitive further-reading pointers shown in the report footer.

Each entry pairs a short title with a page on the Sharded Topology field guide.
:func:`select_links` picks the two or three that actually match what the analysis
found, so the footer stays short and relevant instead of listing everything.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .analysis import KeyAnalysis

__all__ = ["Link", "LINKS", "select_links", "GUIDE_ROOT"]

GUIDE_ROOT = "https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/"


@dataclass(frozen=True)
class Link:
    """A titled further-reading pointer."""

    key: str
    title: str
    url: str

    def as_markdown(self) -> str:
        """Render as a markdown link."""
        return f"[{self.title}]({self.url})"


_BASE = "https://www.shardedtopology.org"

LINKS: dict[str, Link] = {
    "topology": Link(
        "topology",
        "Vitess sharding architecture and topology design",
        f"{_BASE}/vitess-sharding-architecture-topology-design/",
    ),
    "partitioning": Link(
        "partitioning",
        "Understanding Vitess keyspace partitioning models",
        f"{_BASE}/vitess-sharding-architecture-topology-design/"
        "understanding-vitess-keyspace-partitioning-models/",
    ),
    "shard_count": Link(
        "shard_count",
        "How to calculate optimal shard count for MySQL",
        f"{_BASE}/vitess-sharding-architecture-topology-design/"
        "understanding-vitess-keyspace-partitioning-models/"
        "how-to-calculate-optimal-shard-count-for-mysql/",
    ),
    "horizontal": Link(
        "horizontal",
        "Designing horizontal shard topologies",
        f"{_BASE}/vitess-sharding-architecture-topology-design/"
        "designing-horizontal-shard-topologies/",
    ),
    "shard_key": Link(
        "shard_key",
        "Shard key selection best practices for e-commerce",
        f"{_BASE}/vitess-sharding-architecture-topology-design/"
        "designing-horizontal-shard-topologies/"
        "shard-key-selection-best-practices-for-e-commerce/",
    ),
    "vindex": Link(
        "vindex",
        "Range vs hash vindex selection",
        f"{_BASE}/vschema-configuration-routing-rule-management/"
        "vindex-selection-and-tuning/range-vs-hash-vindex-selection/",
    ),
    "fanout": Link(
        "fanout",
        "Reducing scatter-gather query fanout",
        f"{_BASE}/vitess-sharding-architecture-topology-design/"
        "vtgate-routing-architecture-deep-dive/reducing-scatter-gather-query-fanout/",
    ),
    "multitenant": Link(
        "multitenant",
        "Securing multi-tenant sharded databases",
        f"{_BASE}/vitess-sharding-architecture-topology-design/"
        "securing-multi-tenant-sharded-databases/",
    ),
}


def select_links(analysis: KeyAnalysis | None = None, limit: int = 3) -> list[Link]:
    """Pick the most relevant further-reading links for *analysis*.

    With no analysis (or nothing notable in it) the default trio covers shard-key
    selection, vindex choice and shard sizing.
    """
    keys: list[str] = []
    if analysis is not None:
        if analysis.unbalanceable:
            keys += ["multitenant", "shard_key"]
        if analysis.hot_shards:
            keys += ["horizontal", "shard_count"]
        if analysis.vindex in {"numeric", "binary", "reverse_bits"}:
            keys.append("vindex")
        if analysis.fanout is not None and analysis.fanout.single_shard_pct < 90:
            keys.append("fanout")
        if analysis.cardinality_ratio < 10:
            keys.append("partitioning")
    keys += ["shard_key", "vindex", "shard_count", "topology"]

    seen: set[str] = set()
    chosen: list[Link] = []
    for key in keys:
        if key not in seen and key in LINKS:
            seen.add(key)
            chosen.append(LINKS[key])
        if len(chosen) >= limit:
            break
    return chosen
