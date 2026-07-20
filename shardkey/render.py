"""Report rendering: rich terminal output, JSON and markdown.

The terminal renderer uses ``rich`` for tables and a horizontal bar chart of
per-shard load.  The same :class:`~shardkey.analysis.KeyAnalysis` objects feed the
JSON and markdown renderers, so the three outputs never drift apart.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .analysis import KeyAnalysis
from .keyrange import ShardLayout
from .links import select_links

__all__ = [
    "BAR_WIDTH",
    "render_console",
    "render_json",
    "render_markdown",
    "analysis_to_dict",
    "make_console",
]

BAR_WIDTH = 28

_VERDICT_STYLE = {
    "excellent": "bold green",
    "good": "green",
    "marginal": "yellow",
    "poor": "bold red",
}


def make_console(record: bool = False, width: int | None = None, no_color: bool = False) -> Console:
    """Build a :class:`rich.console.Console`, optionally recording for SVG export."""
    return Console(record=record, width=width, no_color=no_color, highlight=False)


def _bar(ratio: float, width: int = BAR_WIDTH) -> str:
    """Render a horizontal bar where a full bar means 1.0x the fair share."""
    filled = int(round(min(ratio, 2.0) / 2.0 * width))
    return "█" * max(filled, 1 if ratio > 0 else 0) + "·" * (width - filled)


def _ratio_style(ratio: float, threshold: float) -> str:
    if ratio > threshold:
        return "bold red"
    if ratio > 1.15:
        return "yellow"
    if ratio < 0.85:
        return "cyan"
    return "green"


def _shard_table(analysis: KeyAnalysis) -> Table:
    table = Table(
        title=f"Per-shard load — {analysis.column} via {analysis.vindex}",
        title_style="bold",
        header_style="bold",
        expand=False,
    )
    table.add_column("shard", style="bold")
    table.add_column("rows", justify="right")
    table.add_column("share", justify="right")
    table.add_column("fair", justify="right")
    table.add_column("vs fair", justify="right")
    table.add_column("load", no_wrap=True)

    for load in analysis.loads:
        style = _ratio_style(load.ratio, analysis.hot_threshold)
        table.add_row(
            load.name,
            f"{load.rows:,}",
            f"{load.share * 100:6.2f}%",
            f"{load.expected_share * 100:6.2f}%",
            Text(f"{load.ratio:5.2f}x", style=style),
            Text(_bar(load.ratio), style=style),
        )
    return table


def _metrics_table(analysis: KeyAnalysis) -> Table:
    metrics = analysis.metrics
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("metric", style="bold")
    table.add_column("value")
    table.add_row("rows sampled", f"{analysis.total_rows:,} ({analysis.mapped_rows:,} mapped)")
    table.add_row("distinct values", f"{analysis.distinct_values:,} ({analysis.cardinality_ratio:.1f} per shard)")
    table.add_row("null / empty", f"{analysis.null_rows:,} ({analysis.null_rate:.2f}%)")
    table.add_row("max/mean ratio", f"{metrics.max_mean_ratio:.3f}x  (hottest {metrics.max_shard})")
    table.add_row("gini coefficient", f"{metrics.gini:.4f}")
    table.add_row("coeff. of variation", f"{metrics.coefficient_of_variation:.4f}")
    table.add_row("normalised entropy", f"{metrics.normalised_entropy:.4f}  (1.0 = perfectly even)")
    table.add_row(
        "verdict",
        Text(metrics.verdict().upper(), style=_VERDICT_STYLE.get(metrics.verdict(), "white")),
    )
    return table


def _hitter_table(analysis: KeyAnalysis) -> Table | None:
    if not analysis.heavy_hitters:
        return None
    table = Table(
        title="Top values by frequency",
        title_style="bold",
        header_style="bold",
        expand=False,
    )
    table.add_column("value")
    table.add_column("rows", justify="right")
    table.add_column("share", justify="right")
    table.add_column("lands on")
    table.add_column("verdict")
    for hitter in analysis.heavy_hitters:
        note = (
            Text("EXCEEDS A SHARD'S FAIR SHARE", style="bold red")
            if hitter.unbalanceable
            else Text("ok", style="green")
        )
        table.add_row(
            hitter.value if len(hitter.value) <= 32 else hitter.value[:29] + "...",
            f"{hitter.rows:,}",
            f"{hitter.share * 100:6.2f}%",
            hitter.shard,
            note,
        )
    return table


def _fanout_table(analysis: KeyAnalysis) -> Table | None:
    report = analysis.fanout
    if report is None or not report.queries:
        return None
    table = Table(
        title=f"Query fanout — {report.source}",
        title_style="bold",
        header_style="bold",
        expand=False,
    )
    table.add_column("shards touched", justify="right")
    table.add_column("queries", justify="right")
    table.add_column("share", justify="right")
    table.add_column("")
    for fanout, count in sorted(report.distribution.items()):
        share = count / report.queries
        label = "single-shard" if fanout == 1 else (
            "full scatter" if fanout >= analysis.shard_count > 1 else "partial fanout"
        )
        style = "green" if fanout == 1 else ("red" if fanout >= analysis.shard_count > 1 else "yellow")
        table.add_row(
            str(fanout),
            f"{count:,}",
            f"{share * 100:6.2f}%",
            Text(f"{'█' * max(1, int(share * 20))} {label}", style=style),
        )
    return table


def render_console(
    analyses: Sequence[KeyAnalysis],
    layout: ShardLayout,
    console: Console,
    show_links: bool = True,
) -> None:
    """Render the full human report for one or more candidate keys."""
    keyspace = f" (keyspace {layout.keyspace})" if layout.keyspace else ""
    console.print(
        Panel(
            Text.assemble(
                ("shard-key-analyzer", "bold"),
                ("  —  simulating Vitess vindexes over ", "dim"),
                (layout.describe() + keyspace, "bold cyan"),
            ),
            border_style="cyan",
        )
    )

    for analysis in analyses:
        console.print()
        console.print(_shard_table(analysis))
        console.print()
        console.print(_metrics_table(analysis))
        hitters = _hitter_table(analysis)
        if hitters is not None:
            console.print()
            console.print(hitters)
        fanout = _fanout_table(analysis)
        if fanout is not None:
            console.print()
            console.print(fanout)
        console.print()
        console.print(Text("Findings", style="bold"))
        for reason in analysis.reasons():
            console.print(Text(f"  • {reason}"))
        for warning in analysis.warnings:
            console.print(Text(f"  ! {warning}", style="yellow"))

    if len(analyses) > 1:
        console.print()
        console.print(_ranking_table(analyses))

    if show_links:
        console.print()
        links = select_links(analyses[0] if analyses else None)
        body = Text()
        for index, link in enumerate(links):
            if index:
                body.append("\n")
            body.append(f"{link.title}\n", style="bold")
            body.append(link.url, style="dim underline")
        console.print(Panel(body, title="Further reading", border_style="dim", title_align="left"))


def _ranking_table(analyses: Sequence[KeyAnalysis]) -> Table:
    ranked = sorted(analyses, key=lambda a: -a.score())
    table = Table(title="Candidate ranking", title_style="bold", header_style="bold")
    table.add_column("#", justify="right")
    table.add_column("candidate", style="bold")
    table.add_column("vindex")
    table.add_column("score", justify="right")
    table.add_column("max/mean", justify="right")
    table.add_column("gini", justify="right")
    table.add_column("hot shards", justify="right")
    table.add_column("single-shard", justify="right")
    for position, analysis in enumerate(ranked, start=1):
        fanout = (
            f"{analysis.fanout.single_shard_pct:.1f}%"
            if analysis.fanout and analysis.fanout.queries
            else "n/a"
        )
        style = "bold green" if position == 1 else ""
        table.add_row(
            str(position),
            Text(analysis.column, style=style),
            analysis.vindex,
            Text(f"{analysis.score():.1f}", style=style),
            f"{analysis.metrics.max_mean_ratio:.2f}x",
            f"{analysis.metrics.gini:.3f}",
            str(len(analysis.hot_shards)),
            fanout,
        )
    return table


def analysis_to_dict(analysis: KeyAnalysis) -> dict[str, Any]:
    """Convert a :class:`KeyAnalysis` to a JSON-serialisable dictionary."""
    return {
        "column": analysis.column,
        "vindex": analysis.vindex,
        "vindex_algorithm": analysis.vindex_algorithm,
        "origin": analysis.origin,
        "score": analysis.score(),
        "verdict": analysis.metrics.verdict(),
        "shard_count": analysis.shard_count,
        "rows": {
            "total": analysis.total_rows,
            "mapped": analysis.mapped_rows,
            "null": analysis.null_rows,
            "unmappable": analysis.unmappable_rows,
            "null_rate_pct": round(analysis.null_rate, 4),
        },
        "distinct_values": analysis.distinct_values,
        "distinct_per_shard": round(analysis.cardinality_ratio, 4),
        "shards": [
            {
                "name": load.name,
                "rows": load.rows,
                "share_pct": round(load.share * 100, 4),
                "expected_share_pct": round(load.expected_share * 100, 4),
                "ratio_vs_fair": round(load.ratio, 4),
                "hot": load.ratio > analysis.hot_threshold and load.rows > 0,
            }
            for load in analysis.loads
        ],
        "metrics": {
            "max_mean_ratio": round(analysis.metrics.max_mean_ratio, 6),
            "gini": round(analysis.metrics.gini, 6),
            "coefficient_of_variation": round(analysis.metrics.coefficient_of_variation, 6),
            "normalised_entropy": round(analysis.metrics.normalised_entropy, 6),
            "hottest_shard": analysis.metrics.max_shard,
            "coldest_shard": analysis.metrics.min_shard,
        },
        "hot_shards": [load.name for load in analysis.hot_shards],
        "hot_threshold": analysis.hot_threshold,
        "heavy_hitters": [asdict(hitter) for hitter in analysis.heavy_hitters],
        "unbalanceable_values": {
            "count": len(analysis.unbalanceable),
            "combined_share_pct": round(sum(h.share for h in analysis.unbalanceable) * 100, 4),
            "values": [h.value for h in analysis.unbalanceable[:20]],
        },
        "fanout": (
            {
                "source": analysis.fanout.source,
                "queries": analysis.fanout.queries,
                "single_shard": analysis.fanout.single_shard,
                "single_shard_pct": round(analysis.fanout.single_shard_pct, 4),
                "scatter": analysis.fanout.scatter,
                "mean_fanout": round(analysis.fanout.mean_fanout, 4),
                "distribution": {str(k): v for k, v in analysis.fanout.distribution.items()},
                "queries_without_usable_predicate": analysis.fanout.unparsed,
            }
            if analysis.fanout
            else None
        ),
        "findings": analysis.reasons(),
        "warnings": list(analysis.warnings),
    }


def render_json(analyses: Sequence[KeyAnalysis], layout: ShardLayout) -> str:
    """Render the machine-readable JSON report."""
    ranked = sorted(analyses, key=lambda a: -a.score())
    document = {
        "tool": "shard-key-analyzer",
        "keyspace": layout.keyspace,
        "shard_layout": layout.names,
        "candidates": [analysis_to_dict(analysis) for analysis in analyses],
        "recommendation": ranked[0].column if ranked else None,
        "ranking": [
            {"rank": i, "column": a.column, "vindex": a.vindex, "score": a.score()}
            for i, a in enumerate(ranked, start=1)
        ],
        "further_reading": [
            {"title": link.title, "url": link.url}
            for link in select_links(analyses[0] if analyses else None)
        ],
    }
    return json.dumps(document, indent=2, sort_keys=False)


def _md_table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(["---"] * len(header)) + "|"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def render_markdown(analyses: Sequence[KeyAnalysis], layout: ShardLayout) -> str:
    """Render a markdown report suitable for pasting into a design document."""
    ranked = sorted(analyses, key=lambda a: -a.score())
    out: list[str] = ["# Shard key analysis", ""]
    keyspace = f"`{layout.keyspace}`" if layout.keyspace else "(unnamed)"
    out.append(f"Keyspace {keyspace} — {layout.describe()}")
    out.append("")

    if len(analyses) > 1:
        out.append("## Recommendation")
        out.append("")
        best = ranked[0]
        out.append(f"**`{best.column}`** with the `{best.vindex}` vindex (score {best.score():.1f}/100).")
        out.append("")
        out.append(
            _md_table(
                ["rank", "candidate", "vindex", "score", "max/mean", "gini", "hot shards"],
                [
                    [
                        str(i),
                        f"`{a.column}`",
                        f"`{a.vindex}`",
                        f"{a.score():.1f}",
                        f"{a.metrics.max_mean_ratio:.2f}x",
                        f"{a.metrics.gini:.3f}",
                        str(len(a.hot_shards)),
                    ]
                    for i, a in enumerate(ranked, start=1)
                ],
            )
        )
        out.append("")

    for analysis in analyses:
        out.append(f"## `{analysis.column}` via `{analysis.vindex}`")
        out.append("")
        out.append(f"*Algorithm:* {analysis.vindex_algorithm}")
        out.append("")
        out.append(
            _md_table(
                ["metric", "value"],
                [
                    ["rows sampled", f"{analysis.total_rows:,}"],
                    ["rows mapped", f"{analysis.mapped_rows:,}"],
                    ["distinct values", f"{analysis.distinct_values:,}"],
                    ["null / empty", f"{analysis.null_rows:,} ({analysis.null_rate:.2f}%)"],
                    ["max/mean ratio", f"{analysis.metrics.max_mean_ratio:.3f}x"],
                    ["Gini coefficient", f"{analysis.metrics.gini:.4f}"],
                    ["coefficient of variation", f"{analysis.metrics.coefficient_of_variation:.4f}"],
                    ["normalised entropy", f"{analysis.metrics.normalised_entropy:.4f}"],
                    ["verdict", f"**{analysis.metrics.verdict()}**"],
                    ["score", f"{analysis.score():.1f}/100"],
                ],
            )
        )
        out.append("")
        out.append(
            _md_table(
                ["shard", "rows", "share", "fair share", "vs fair", "hot"],
                [
                    [
                        f"`{load.name}`",
                        f"{load.rows:,}",
                        f"{load.share * 100:.2f}%",
                        f"{load.expected_share * 100:.2f}%",
                        f"{load.ratio:.2f}x",
                        "**yes**" if load.ratio > analysis.hot_threshold and load.rows else "no",
                    ]
                    for load in analysis.loads
                ],
            )
        )
        out.append("")
        if analysis.heavy_hitters:
            out.append("### Heavy hitters")
            out.append("")
            out.append(
                _md_table(
                    ["value", "rows", "share", "lands on", "unbalanceable"],
                    [
                        [
                            f"`{h.value}`",
                            f"{h.rows:,}",
                            f"{h.share * 100:.2f}%",
                            f"`{h.shard}`",
                            "**yes**" if h.unbalanceable else "no",
                        ]
                        for h in analysis.heavy_hitters
                    ],
                )
            )
            out.append("")
        if analysis.fanout and analysis.fanout.queries:
            report = analysis.fanout
            out.append("### Query fanout")
            out.append("")
            out.append(
                f"{report.single_shard_pct:.1f}% of {report.queries:,} sampled accesses "
                f"({report.source}) are single-shard; mean fanout {report.mean_fanout:.2f} shards."
            )
            out.append("")
            out.append(
                _md_table(
                    ["shards touched", "accesses", "share"],
                    [
                        [str(k), f"{v:,}", f"{100.0 * v / report.queries:.2f}%"]
                        for k, v in sorted(report.distribution.items())
                    ],
                )
            )
            out.append("")
        out.append("### Findings")
        out.append("")
        out += [f"- {reason}" for reason in analysis.reasons()]
        out += [f"- **warning:** {warning}" for warning in analysis.warnings]
        out.append("")

    out.append("## Further reading")
    out.append("")
    out += [f"- {link.as_markdown()}" for link in select_links(analyses[0] if analyses else None, limit=4)]
    out.append("")
    return "\n".join(out)
