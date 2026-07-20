"""End-to-end tests for the CLI, rendering and the shipped examples."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path

import pytest

from shardkey.analysis import analyse_key
from shardkey.cli import EXIT_OK, EXIT_SKEW, EXIT_USAGE, main
from shardkey.keyrange import generate_shard_layout
from shardkey.links import LINKS, select_links
from shardkey.render import make_console, render_console, render_json, render_markdown
from shardkey.sources import ValueSample
from shardkey.vindexes import get_vindex

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def run(*argv: str) -> tuple[int, str, str]:
    """Run the CLI with *argv*, capturing stdout and stderr."""
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def ids_file(tmp_path) -> Path:
    path = tmp_path / "ids.txt"
    path.write_text("\n".join(str(i) for i in range(1, 5001)) + "\n", encoding="utf-8")
    return path


def test_shards_command_prints_layout() -> None:
    code, out, _ = run("shards", "--shards", "4")
    assert code == EXIT_OK
    assert "4 shards: -40, 40-80, 80-c0, c0-" in out


def test_shards_command_json() -> None:
    code, out, _ = run("shards", "--shard-list", "-80,80-", "--format", "json")
    assert code == EXIT_OK
    document = json.loads(out)
    assert [s["name"] for s in document["shards"]] == ["-80", "80-"]
    assert document["shards"][0]["keyspace_fraction"] == 0.5


def test_shards_command_reads_vtctld_dump() -> None:
    code, out, _ = run("shards", "--shards-json", str(EXAMPLES / "shards.json"))
    assert code == EXIT_OK
    assert "-40, 40-80, 80-c0, c0-" in out


def test_layout_flags_are_mutually_exclusive() -> None:
    code, _, err = run("shards", "--shards", "4", "--shard-list", "-80,80-")
    assert code == EXIT_USAGE
    assert "mutually exclusive" in err


def test_missing_layout_is_a_usage_error(ids_file: Path) -> None:
    code, _, err = run("analyze", "--input", str(ids_file))
    assert code == EXIT_USAGE
    assert "no shard layout" in err


def test_vindex_command_maps_known_values() -> None:
    code, out, _ = run("vindex", "1", "2", "3", "--shards", "4", "-v", "hash")
    assert code == EXIT_OK
    assert "166b40b44aba4bd6" in out
    assert "-> -40" in out


def test_vindex_command_json_output() -> None:
    code, out, _ = run("vindex", "1", "--shards", "2", "-v", "xxhash", "--format", "json")
    document = json.loads(out)
    assert code == EXIT_OK
    assert document["vindex"] == "xxhash"
    assert document["values"][0]["keyspace_id"] == "d46405367612b4b7"


def test_vindex_command_reports_unmappable_values() -> None:
    code, out, _ = run("vindex", "acme", "--shards", "2", "-v", "hash")
    assert code == EXIT_OK
    assert "!!" in out


def test_links_command_lists_every_reference() -> None:
    code, out, _ = run("links")
    assert code == EXIT_OK
    for link in LINKS.values():
        assert link.url in out


def test_links_command_json() -> None:
    code, out, _ = run("links", "--format", "json")
    assert code == EXIT_OK
    assert len(json.loads(out)) == len(LINKS)


def test_analyze_text_report(ids_file: Path) -> None:
    code, out, _ = run("analyze", "--input", str(ids_file), "--shards", "4", "--width", "100")
    assert code == EXIT_OK
    assert "Per-shard load" in out
    assert "EXCELLENT" in out
    assert "Further reading" in out


def test_analyze_no_links_omits_footer(ids_file: Path) -> None:
    code, out, _ = run("analyze", "--input", str(ids_file), "--shards", "2", "--no-links", "--width", "100")
    assert code == EXIT_OK
    assert "Further reading" not in out


def test_analyze_json_report(ids_file: Path) -> None:
    code, out, _ = run("analyze", "--input", str(ids_file), "--shards", "4", "--format", "json")
    assert code == EXIT_OK
    document = json.loads(out)
    assert document["tool"] == "shard-key-analyzer"
    assert document["shard_layout"] == ["-40", "40-80", "80-c0", "c0-"]
    assert len(document["candidates"][0]["shards"]) == 4
    assert document["recommendation"] == "value"
    assert document["further_reading"]


def test_analyze_markdown_report(ids_file: Path) -> None:
    code, out, _ = run("analyze", "--input", str(ids_file), "--shards", "4", "--format", "markdown")
    assert code == EXIT_OK
    assert out.startswith("# Shard key analysis")
    assert "| shard | rows |" in out
    assert "## Further reading" in out
    assert "](https://www.shardedtopology.org/" in out


def test_fail_over_skew_gate_passes_for_good_key(ids_file: Path) -> None:
    code, _, _ = run(
        "analyze", "--input", str(ids_file), "--shards", "4", "--format", "json", "--fail-over-skew", "1.2"
    )
    assert code == EXIT_OK


def test_fail_over_skew_gate_fails_for_bad_key(ids_file: Path) -> None:
    code, _, err = run(
        "analyze",
        "--input",
        str(ids_file),
        "--shards",
        "4",
        "-v",
        "numeric",
        "--format",
        "json",
        "--fail-over-skew",
        "1.2",
    )
    assert code == EXIT_SKEW
    assert "skew gate failed" in err


def test_analyze_compare_mode_ranks_candidates() -> None:
    code, out, _ = run(
        "analyze",
        "--input",
        str(EXAMPLES / "orders.csv"),
        "-c",
        "user_id",
        "-c",
        "tenant_id",
        "--vindex",
        "hash",
        "--vindex",
        "xxhash",
        "--shards",
        "4",
        "--format",
        "json",
    )
    assert code == EXIT_OK
    document = json.loads(out)
    assert document["recommendation"] == "user_id"
    assert [r["column"] for r in document["ranking"]] == ["user_id", "tenant_id"]


def test_vindex_count_must_match_candidates() -> None:
    code, _, err = run(
        "analyze",
        "--input",
        str(EXAMPLES / "orders.csv"),
        "-c",
        "user_id",
        "-c",
        "tenant_id",
        "-c",
        "order_id",
        "-v",
        "hash",
        "-v",
        "xxhash",
        "--shards",
        "4",
    )
    assert code == EXIT_USAGE
    assert "--vindex" in err


def test_analyze_with_query_log_reports_fanout() -> None:
    code, out, _ = run(
        "analyze",
        "--input",
        str(EXAMPLES / "orders.csv"),
        "-c",
        "user_id",
        "--shards",
        "4",
        "--query-log",
        str(EXAMPLES / "queries.log"),
        "--format",
        "json",
    )
    assert code == EXIT_OK
    fanout = json.loads(out)["candidates"][0]["fanout"]
    assert fanout["queries"] == 2000
    assert 0 < fanout["single_shard_pct"] < 100


def test_analyze_with_co_access_reports_fanout() -> None:
    code, out, _ = run(
        "analyze",
        "--input",
        str(EXAMPLES / "orders.csv"),
        "-c",
        "user_id",
        "--co-access",
        "cart_id",
        "--shards",
        "4",
        "--format",
        "json",
    )
    assert code == EXIT_OK
    fanout = json.loads(out)["candidates"][0]["fanout"]
    assert fanout["source"] == "co-access on cart_id"
    assert fanout["queries"] > 0


def test_co_access_unknown_column_is_a_usage_error() -> None:
    code, _, err = run(
        "analyze", "--input", str(EXAMPLES / "orders.csv"), "-c", "user_id", "--co-access", "nope", "--shards", "2"
    )
    assert code == EXIT_USAGE
    assert "not present" in err


def test_missing_query_log_is_a_usage_error(ids_file: Path) -> None:
    code, _, err = run("analyze", "--input", str(ids_file), "--shards", "2", "--query-log", "/nonexistent.log")
    assert code == EXIT_USAGE
    assert "query log not found" in err


def test_input_and_dsn_are_mutually_exclusive(ids_file: Path) -> None:
    code, _, err = run("analyze", "--input", str(ids_file), "--dsn", "mysql://x@y/z", "--shards", "2")
    assert code == EXIT_USAGE
    assert "mutually exclusive" in err


def test_dsn_requires_table() -> None:
    code, _, err = run("analyze", "--dsn", "mysql://x@y/z", "--shards", "2", "-c", "id")
    assert code == EXIT_USAGE
    assert "--dsn requires --table" in err


def test_no_input_is_a_usage_error() -> None:
    code, _, err = run("analyze", "--shards", "2")
    assert code == EXIT_USAGE
    assert "no input given" in err


def test_multicolumn_input_requires_candidate() -> None:
    code, _, err = run("analyze", "--input", str(EXAMPLES / "orders.csv"), "--shards", "2")
    assert code == EXIT_USAGE
    assert "multiple columns available" in err


def test_unknown_candidate_column_is_a_usage_error() -> None:
    code, _, err = run("analyze", "--input", str(EXAMPLES / "orders.csv"), "-c", "nope", "--shards", "2")
    assert code == EXIT_USAGE
    assert "not present in the sample" in err


def test_save_svg_writes_a_real_svg(ids_file: Path, tmp_path) -> None:
    target = tmp_path / "demo.svg"
    code, _, _ = run(
        "analyze", "--input", str(ids_file), "--shards", "4", "--width", "100", "--save-svg", str(target)
    )
    assert code == EXIT_OK
    content = target.read_text(encoding="utf-8")
    assert content.startswith("<svg")
    # rich emits one <text> element per styled run, so assert on structure not prose.
    assert 'class="rich-terminal"' in content
    assert content.count("<text") > 100


def test_render_markdown_contains_heavy_hitters() -> None:
    layout = generate_shard_layout(4)
    sample = ValueSample("tenant_id", ["whale"] * 80 + [f"t{i}" for i in range(20)], "test")
    analysis = analyse_key(sample, get_vindex("xxhash"), layout)
    markdown = render_markdown([analysis], layout)
    assert "### Heavy hitters" in markdown
    assert "**yes**" in markdown


def test_render_json_is_valid_for_multiple_candidates() -> None:
    layout = generate_shard_layout(2)
    analyses = [
        analyse_key(ValueSample("a", list(range(100)), "t"), get_vindex("hash"), layout),
        analyse_key(ValueSample("b", list(range(100)), "t"), get_vindex("numeric"), layout),
    ]
    document = json.loads(render_json(analyses, layout))
    assert len(document["candidates"]) == 2
    assert document["recommendation"] == "a"


def test_render_console_does_not_crash_on_scatter_vindex() -> None:
    layout = generate_shard_layout(4)
    analysis = analyse_key(
        ValueSample("email", ["a@b.com"] * 10, "t"), get_vindex("lookup_unique"), layout
    )
    console = make_console(width=100)
    console.file = io.StringIO()
    render_console([analysis], layout, console)
    assert "lookup table" in console.file.getvalue()


def test_select_links_prefers_relevant_pages() -> None:
    layout = generate_shard_layout(4)
    analysis = analyse_key(
        ValueSample("tenant_id", ["whale"] * 90 + ["t"] * 10, "t"), get_vindex("xxhash"), layout
    )
    titles = [link.title for link in select_links(analysis)]
    assert "Securing multi-tenant sharded databases" in titles


def test_select_links_defaults_without_analysis() -> None:
    links = select_links(None, limit=2)
    assert len(links) == 2
    assert all(link.url.startswith("https://www.shardedtopology.org/") for link in links)


def test_examples_are_present_and_loadable() -> None:
    for name in ("orders.csv", "user_ids.txt", "tenant_ids.json", "order_ids.txt", "queries.log", "shards.json"):
        assert (EXAMPLES / name).exists(), f"missing example file {name}"


def test_version_flag() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0


# --------------------------------------------------------------------------- #
# Leading-dash key ranges on the command line.
#
# Vitess shard names start with '-' far more often than not ('-80', '-40', and
# the bare '-'), which stock argparse reads as an option.  These are regression
# tests for KeyRangeArgumentParser; they must hold on every supported Python,
# not just the one that happens to be installed locally.
# --------------------------------------------------------------------------- #


def test_shard_list_accepts_a_bare_leading_dash_range() -> None:
    code, out, err = run("shards", "--shard-list", "-80,80-")
    assert code == EXIT_OK, err
    assert "2 shards: -80, 80-" in out


def test_shard_list_accepts_the_full_range_shard() -> None:
    code, out, err = run("shards", "--shard-list", "-")
    assert code == EXIT_OK, err
    assert "1 shards: -" in out


def test_shard_list_accepts_a_four_way_leading_dash_layout() -> None:
    code, out, err = run("shards", "--shard-list", "-40,40-80,80-c0,c0-")
    assert code == EXIT_OK, err
    assert "4 shards: -40, 40-80, 80-c0, c0-" in out


def test_shard_list_accepts_a_single_leading_dash_range() -> None:
    code, out, err = run("shards", "--shard-list", "-c0,c0-")
    assert code == EXIT_OK, err
    assert "2 shards: -c0, c0-" in out


def test_shard_list_still_accepts_the_equals_form() -> None:
    code, out, err = run("shards", "--shard-list=-80,80-")
    assert code == EXIT_OK, err
    assert "2 shards: -80, 80-" in out


def test_key_range_works_as_a_positional_argument() -> None:
    # The `vindex` values are positional; '-80' must reach the vindex as a value.
    code, out, err = run("vindex", "-80", "--vindex", "binary", "--shard-list", "-80,80-")
    assert code == EXIT_OK, err
    assert "2d3830" in out  # b"-80" used verbatim by the binary vindex


def test_analyze_accepts_a_leading_dash_shard_list(ids_file: Path) -> None:
    code, out, err = run(
        "analyze", "--input", str(ids_file), "--shard-list", "-80,80-", "--format", "json"
    )
    assert code == EXIT_OK, err
    assert json.loads(out)["shard_layout"] == ["-80", "80-"]


def test_short_candidate_flag_still_parses_as_a_flag() -> None:
    code, out, err = run(
        "analyze",
        "--input",
        str(EXAMPLES / "orders.csv"),
        "-c",
        "tenant_id",
        "--shard-list",
        "-80,80-",
        "--format",
        "json",
    )
    assert code == EXIT_OK, err
    assert json.loads(out)["candidates"][0]["column"] == "tenant_id"


def test_short_vindex_flag_still_parses_as_a_flag() -> None:
    code, out, err = run("vindex", "1", "-v", "xxhash", "--shard-list", "-80,80-", "--format", "json")
    assert code == EXIT_OK, err
    assert json.loads(out)["vindex"] == "xxhash"


def test_unknown_long_option_still_errors() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["shards", "--shards", "2", "--nope"])
    assert excinfo.value.code == EXIT_USAGE


def test_unknown_short_option_still_errors() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["shards", "--shards", "2", "-Z"])
    assert excinfo.value.code == EXIT_USAGE


def test_missing_value_after_a_flag_still_errors() -> None:
    # '-c' is an odd-length hex string, so it must remain a flag, not a key range.
    with pytest.raises(SystemExit) as excinfo:
        main(["shards", "--shard-list", "-c"])
    assert excinfo.value.code == EXIT_USAGE


def test_subparsers_inherit_the_key_range_aware_parser() -> None:
    from shardkey.cli import KeyRangeArgumentParser, build_parser

    parser = build_parser()
    assert isinstance(parser, KeyRangeArgumentParser)
    subparsers = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    for sub in subparsers.choices.values():
        assert isinstance(sub, KeyRangeArgumentParser), "every subcommand must accept key ranges"
