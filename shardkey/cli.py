"""Command-line interface for shard-key-analyzer.

Subcommands
-----------
``analyze``
    Sample candidate shard-key values, simulate a vindex over a shard layout and
    report distribution skew, hot shards, heavy hitters and query fanout.
``vindex``
    Map individual values to keyspace IDs and shards -- the debugging escape hatch.
``shards``
    Print or convert a shard layout (generated, listed or read from vtctldclient).

Exit codes
----------
``0`` success, ``1`` the skew gate failed, ``2`` a usage or input error.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .analysis import (
    AnalysisError,
    FanoutReport,
    KeyAnalysis,
    analyse_key,
    fanout_from_co_access,
    fanout_from_query_log,
)
from .keyrange import (
    ShardLayout,
    ShardLayoutError,
    generate_shard_layout,
    load_layout_from_vtctld_json,
    looks_like_key_range_token,
    parse_shard_list,
)
from .links import LINKS
from .render import (
    make_console,
    render_console,
    render_json,
    render_markdown,
)
from .sources import (
    PyMySQLClient,
    SourceError,
    ValueSample,
    load_samples,
    parse_dsn,
    sample_from_database,
)
from .vindexes import VINDEX_TYPES, VindexError, get_vindex

__all__ = ["main", "build_parser", "KeyRangeArgumentParser"]

EXIT_OK = 0
EXIT_SKEW = 1
EXIT_USAGE = 2

_FORMATS = ("text", "json", "markdown")


class KeyRangeArgumentParser(argparse.ArgumentParser):
    """An :class:`argparse.ArgumentParser` that understands Vitess key ranges.

    Vitess names its shards after key ranges, and the most common spellings start
    with ``-``: ``-80``, ``-40``, and the bare ``-`` of an unsharded keyspace.
    Stock argparse treats any token beginning with a prefix character as an
    option, so ``--shard-list -80,80-`` fails with "expected one argument" on
    every Python up to and including 3.13.  (``-80`` alone survives only by
    accident, because it matches argparse's negative-number pattern.)

    The fix is to intercept :meth:`_parse_optional` and return ``None`` -- "this
    token is a value, not an option" -- for anything that looks like a key range.
    Returning ``None`` is the one part of that private API whose meaning is stable
    across versions; everything else is delegated to ``super()``, so the
    version-specific tuple shape (3-tuple up to 3.12, 4-tuple from 3.13) is never
    constructed here and the fix is version-independent.

    Tokens already registered as option strings are checked first and always win,
    and :func:`~shardkey.keyrange.looks_like_key_range_token` requires whole-byte
    hex bounds, so short flags such as ``-c``, ``-f``, ``-i`` and ``-v`` are never
    mistaken for key ranges and genuinely unknown options such as ``--nope`` still
    raise the normal error.
    """

    def _parse_optional(self, arg_string):  # type: ignore[override]
        if (
            arg_string
            and arg_string[0] in self.prefix_chars
            and arg_string not in self._option_string_actions
            and looks_like_key_range_token(arg_string)
        ):
            return None
        return super()._parse_optional(arg_string)


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser for the whole CLI.

    Returns a :class:`KeyRangeArgumentParser`; subparsers inherit the class
    automatically because :meth:`argparse.ArgumentParser.add_subparsers` defaults
    ``parser_class`` to ``type(self)``.
    """
    parser = KeyRangeArgumentParser(
        prog="python -m shardkey",
        description=(
            "Simulate a Vitess vindex over a shard layout and report distribution "
            "skew, hot shards and cross-shard query risk before you commit to a shard key."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"shard-key-analyzer {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    analyze = subparsers.add_parser(
        "analyze", help="analyse one or more candidate shard keys", description="Analyse candidate shard keys."
    )
    _add_layout_args(analyze)
    source = analyze.add_argument_group("input")
    source.add_argument("--input", "-i", metavar="PATH", help="CSV/TSV/JSON/newline file of sampled values")
    source.add_argument("--delimiter", help="explicit delimiter for CSV/TSV input")
    source.add_argument("--dsn", help="live MySQL/VTGate DSN, e.g. mysql://user:pw@127.0.0.1:15306/commerce")
    source.add_argument("--table", help="table to sample from when using --dsn")
    source.add_argument("--limit", type=int, default=100_000, help="row limit for the live sample (default: 100000)")
    source.add_argument("--where", help="raw WHERE clause appended to the sampling query")
    source.add_argument("--order-by", help="raw ORDER BY clause appended to the sampling query")
    source.add_argument("--connect-timeout", type=int, default=10, help="live connect timeout in seconds")

    candidates = analyze.add_argument_group("candidates")
    candidates.add_argument(
        "--candidate",
        "-c",
        action="append",
        default=[],
        metavar="COLUMN",
        help="candidate shard-key column; repeat to compare candidates side by side",
    )
    candidates.add_argument(
        "--vindex",
        "-v",
        action="append",
        default=[],
        choices=sorted(VINDEX_TYPES),
        help="vindex to simulate; give once for all candidates or once per candidate",
    )

    tuning = analyze.add_argument_group("analysis tuning")
    tuning.add_argument("--hot-threshold", type=float, default=1.5, help="hot-shard cutoff as a multiple of fair share (default: 1.5)")
    tuning.add_argument("--top-n", type=int, default=10, help="number of heavy-hitter values to report (default: 10)")
    tuning.add_argument("--query-log", metavar="PATH", help="file of sample queries used to estimate fanout")
    tuning.add_argument("--co-access", metavar="COLUMN", help="grouping column: rows sharing a value are fetched together")
    tuning.add_argument("--fail-over-skew", type=float, metavar="RATIO", help="exit 1 when max/mean shard ratio exceeds RATIO")

    output = analyze.add_argument_group("output")
    output.add_argument("--format", "-f", choices=_FORMATS, default="text", help="output format (default: text)")
    output.add_argument("--width", type=int, help="force the terminal width used for rendering")
    output.add_argument("--no-color", action="store_true", help="disable ANSI colour in the text report")
    output.add_argument("--no-links", action="store_true", help="omit the further-reading footer")
    output.add_argument("--save-svg", metavar="PATH", help="also write the rendered report to an SVG file")

    vindex_cmd = subparsers.add_parser(
        "vindex", help="map values to keyspace IDs and shards", description="Map values through a vindex."
    )
    _add_layout_args(vindex_cmd, required=False)
    vindex_cmd.add_argument("values", nargs="+", help="values to map")
    vindex_cmd.add_argument("--vindex", "-v", default="hash", choices=sorted(VINDEX_TYPES), help="vindex type (default: hash)")
    vindex_cmd.add_argument("--format", "-f", choices=("text", "json"), default="text", help="output format")

    shards_cmd = subparsers.add_parser(
        "shards", help="print or convert a shard layout", description="Inspect a shard layout."
    )
    _add_layout_args(shards_cmd)
    shards_cmd.add_argument("--format", "-f", choices=("text", "json"), default="text", help="output format")

    subparsers.add_parser(
        "links", help="list the further-reading references embedded in reports"
    ).add_argument("--format", "-f", choices=("text", "json"), default="text", help="output format")

    return parser


def _add_layout_args(parser: argparse.ArgumentParser, required: bool = True) -> None:
    group = parser.add_argument_group("shard layout")
    group.add_argument("--shards", type=int, metavar="N", help="generate an even N-way layout (2, 4, 8, ... work best)")
    group.add_argument("--shard-list", metavar="RANGES", help="explicit shard list, e.g. '-80,80-'")
    group.add_argument("--shards-json", metavar="PATH", help="vtctldclient FindAllShardsInKeyspace --json dump")
    group.add_argument("--keyspace", help="keyspace name, used for report labelling only")
    group.set_defaults(_layout_required=required)


def _resolve_layout(args: argparse.Namespace) -> ShardLayout:
    """Build a :class:`ShardLayout` from the mutually exclusive layout flags."""
    chosen = [name for name in ("shards", "shard_list", "shards_json") if getattr(args, name, None)]
    if len(chosen) > 1:
        raise ShardLayoutError(
            "--shards, --shard-list and --shards-json are mutually exclusive; pick one"
        )
    if not chosen:
        if getattr(args, "_layout_required", True):
            raise ShardLayoutError("no shard layout given; use --shards N, --shard-list or --shards-json")
        return generate_shard_layout(2, keyspace=args.keyspace)
    if args.shards_json:
        layout = load_layout_from_vtctld_json(args.shards_json)
        if args.keyspace:
            layout = ShardLayout(layout.shards, keyspace=args.keyspace)
        return layout
    if args.shard_list:
        return parse_shard_list(args.shard_list, keyspace=args.keyspace)
    return generate_shard_layout(args.shards, keyspace=args.keyspace)


def _resolve_vindexes(args: argparse.Namespace, candidates: Sequence[str]) -> list[str]:
    """Pair each candidate column with a vindex name."""
    selected = args.vindex or ["hash"]
    if len(selected) == 1:
        return [selected[0]] * len(candidates)
    if len(selected) != len(candidates):
        raise VindexError(
            f"got {len(selected)} --vindex values for {len(candidates)} candidates; "
            "give one --vindex for all candidates or exactly one per candidate"
        )
    return list(selected)


def _collect_samples(args: argparse.Namespace, columns: Sequence[str]) -> dict[str, ValueSample]:
    """Load samples for *columns* from a file or a live DSN."""
    if args.input and args.dsn:
        raise SourceError("--input and --dsn are mutually exclusive")
    if args.input:
        return load_samples(args.input, delimiter=args.delimiter)
    if args.dsn:
        if not args.table:
            raise SourceError("--dsn requires --table")
        if not columns:
            raise SourceError("--dsn requires at least one --candidate column")
        dsn = parse_dsn(args.dsn)
        with PyMySQLClient(dsn, connect_timeout=args.connect_timeout) as client:
            return sample_from_database(
                client, args.table, list(columns), args.limit, where=args.where, order_by=args.order_by
            )
    raise SourceError("no input given; use --input PATH or --dsn ...")


def _pick_sample(samples: dict[str, ValueSample], column: str | None) -> ValueSample:
    if column is None:
        if len(samples) == 1:
            return next(iter(samples.values()))
        raise SourceError(
            f"multiple columns available ({', '.join(sorted(samples))}); select one with --candidate"
        )
    if column not in samples:
        raise SourceError(
            f"column {column!r} not present in the sample; available: {', '.join(sorted(samples))}"
        )
    return samples[column]


def _build_fanout(
    args: argparse.Namespace,
    sample: ValueSample,
    samples: dict[str, ValueSample],
    vindex_name: str,
    layout: ShardLayout,
) -> FanoutReport | None:
    vindex = get_vindex(vindex_name)
    if args.query_log:
        path = Path(args.query_log)
        if not path.exists():
            raise SourceError(f"query log not found: {path}")
        queries = path.read_text(encoding="utf-8").splitlines()
        return fanout_from_query_log(queries, sample.column, vindex, layout)
    if args.co_access:
        if args.co_access not in samples:
            raise SourceError(
                f"co-access column {args.co_access!r} not present; available: {', '.join(sorted(samples))}"
            )
        group = samples[args.co_access]
        return fanout_from_co_access(
            sample.values, group.values, vindex, layout, group_column=args.co_access
        )
    return None


def _run_analyze(args: argparse.Namespace, stdout, stderr) -> int:
    layout = _resolve_layout(args)
    candidates: list[str | None] = list(args.candidate) or [None]
    samples = _collect_samples(args, [c for c in candidates if c])
    vindex_names = _resolve_vindexes(args, candidates)

    analyses: list[KeyAnalysis] = []
    for column, vindex_name in zip(candidates, vindex_names, strict=True):
        sample = _pick_sample(samples, column)
        vindex = get_vindex(vindex_name)
        fanout = _build_fanout(args, sample, samples, vindex_name, layout)
        analyses.append(
            analyse_key(
                sample,
                vindex,
                layout,
                hot_threshold=args.hot_threshold,
                top_n=args.top_n,
                fanout=fanout,
            )
        )

    if args.format == "json":
        print(render_json(analyses, layout), file=stdout)
    elif args.format == "markdown":
        print(render_markdown(analyses, layout), file=stdout)
    else:
        console = make_console(
            record=bool(args.save_svg), width=args.width, no_color=args.no_color
        )
        console.file = stdout
        render_console(analyses, layout, console, show_links=not args.no_links)
        if args.save_svg:
            console.save_svg(args.save_svg, title="shard-key-analyzer")

    if args.fail_over_skew is not None:
        worst = max(a.metrics.max_mean_ratio for a in analyses)
        if worst > args.fail_over_skew:
            print(
                f"skew gate failed: max/mean ratio {worst:.3f}x exceeds --fail-over-skew "
                f"{args.fail_over_skew:.3f}x",
                file=stderr,
            )
            return EXIT_SKEW
    return EXIT_OK


def _run_vindex(args: argparse.Namespace, stdout, stderr) -> int:  # noqa: ARG001
    layout = _resolve_layout(args)
    vindex = get_vindex(args.vindex)
    rows: list[dict[str, str]] = []
    for value in args.values:
        try:
            keyspace_id = vindex.map(value)
        except VindexError as exc:
            rows.append({"value": value, "keyspace_id": "", "shard": "", "error": str(exc)})
            continue
        rows.append(
            {
                "value": value,
                "keyspace_id": keyspace_id.hex(),
                "shard": layout.shard_for(keyspace_id).name,
                "error": "",
            }
        )
    if args.format == "json":
        import json

        print(
            json.dumps(
                {"vindex": vindex.name, "algorithm": vindex.algorithm, "shards": layout.names, "values": rows},
                indent=2,
            ),
            file=stdout,
        )
        return EXIT_OK

    print(f"vindex {vindex.name}: {vindex.algorithm}", file=stdout)
    print(f"layout: {layout.describe()}", file=stdout)
    width = max((len(row["value"]) for row in rows), default=5)
    for row in rows:
        if row["error"]:
            print(f"  {row['value']:<{width}}  !! {row['error']}", file=stdout)
        else:
            print(f"  {row['value']:<{width}}  {row['keyspace_id']}  -> {row['shard']}", file=stdout)
    return EXIT_OK


def _run_shards(args: argparse.Namespace, stdout, stderr) -> int:  # noqa: ARG001
    layout = _resolve_layout(args)
    if args.format == "json":
        import json

        print(
            json.dumps(
                {
                    "keyspace": layout.keyspace,
                    "shard_count": len(layout),
                    "shards": [
                        {
                            "name": kr.name,
                            "start": kr.start.hex(),
                            "end": kr.end.hex(),
                            "keyspace_fraction": round(kr.width(), 8),
                        }
                        for kr in layout
                    ],
                },
                indent=2,
            ),
            file=stdout,
        )
        return EXIT_OK
    print(layout.describe(), file=stdout)
    for kr in layout:
        print(f"  {kr.name:<20} {kr.width() * 100:8.4f}% of the keyspace", file=stdout)
    return EXIT_OK


def _run_links(args: argparse.Namespace, stdout, stderr) -> int:  # noqa: ARG001
    if args.format == "json":
        import json

        print(
            json.dumps([{"title": link.title, "url": link.url} for link in LINKS.values()], indent=2),
            file=stdout,
        )
        return EXIT_OK
    for link in LINKS.values():
        print(f"{link.title}\n  {link.url}", file=stdout)
    return EXIT_OK


def main(argv: Sequence[str] | None = None, stdout=None, stderr=None) -> int:
    """Run the CLI and return a process exit code."""
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    parser = build_parser()
    args = parser.parse_args(argv)

    handlers = {
        "analyze": _run_analyze,
        "vindex": _run_vindex,
        "shards": _run_shards,
        "links": _run_links,
    }
    try:
        return handlers[args.command](args, stdout, stderr)
    except (ShardLayoutError, SourceError, VindexError, AnalysisError) as exc:
        print(f"error: {exc}", file=stderr)
        return EXIT_USAGE
    except BrokenPipeError:  # pragma: no cover - depends on the consuming pipe
        return EXIT_OK
