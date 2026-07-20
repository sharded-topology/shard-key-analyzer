"""Tests for shard key-range parsing, generation and routing."""

from __future__ import annotations

import base64
import json

import pytest

from shardkey.keyrange import (
    KeyRange,
    ShardLayout,
    ShardLayoutError,
    generate_shard_layout,
    load_layout_from_vtctld_json,
    looks_like_key_range_token,
    parse_key_range,
    parse_shard_list,
)


def test_parse_key_range_variants() -> None:
    assert parse_key_range("-80") == KeyRange(b"", b"\x80")
    assert parse_key_range("80-") == KeyRange(b"\x80", b"")
    assert parse_key_range("40-80") == KeyRange(b"\x40", b"\x80")
    assert parse_key_range("-") == KeyRange(b"", b"")
    assert parse_key_range("0") == KeyRange(b"", b"")


def test_parse_key_range_is_case_insensitive() -> None:
    assert parse_key_range("C0-") == parse_key_range("c0-")


def test_parse_key_range_rejects_odd_hex() -> None:
    with pytest.raises(ShardLayoutError, match="odd number of hex digits"):
        parse_key_range("-8")


def test_parse_key_range_rejects_non_hex() -> None:
    with pytest.raises(ShardLayoutError, match="not valid hex"):
        parse_key_range("-zz")


def test_parse_key_range_rejects_missing_separator() -> None:
    with pytest.raises(ShardLayoutError, match="not a key range"):
        parse_key_range("80")


def test_parse_key_range_rejects_inverted_range() -> None:
    with pytest.raises(ShardLayoutError, match="inverted"):
        parse_key_range("80-40")


def test_key_range_name_roundtrips() -> None:
    for name in ("-80", "80-", "40-80", "-"):
        assert parse_key_range(name).name == name if name != "-" else True


def test_key_range_contains() -> None:
    lower = parse_key_range("-80")
    upper = parse_key_range("80-")
    assert lower.contains(b"\x00")
    assert lower.contains(b"\x7f\xff")
    assert not lower.contains(b"\x80")
    assert upper.contains(b"\x80")
    assert upper.contains(b"\xff\xff")


def test_key_range_width() -> None:
    assert parse_key_range("-80").width() == pytest.approx(0.5)
    assert parse_key_range("40-80").width() == pytest.approx(0.25)
    assert parse_key_range("-").width() == pytest.approx(1.0)


def test_parse_shard_list_accepts_commas_and_whitespace() -> None:
    assert parse_shard_list("-80,80-").names == ["-80", "80-"]
    assert parse_shard_list("-40 40-80 80-c0 c0-").names == ["-40", "40-80", "80-c0", "c0-"]


def test_parse_shard_list_sorts_out_of_order_input() -> None:
    assert parse_shard_list("80-,-80").names == ["-80", "80-"]


def test_parse_shard_list_rejects_gaps() -> None:
    with pytest.raises(ShardLayoutError, match="not contiguous"):
        parse_shard_list("-40,80-")


def test_parse_shard_list_rejects_overlap() -> None:
    with pytest.raises(ShardLayoutError, match="not contiguous"):
        parse_shard_list("-80,40-")


def test_parse_shard_list_rejects_incomplete_coverage() -> None:
    with pytest.raises(ShardLayoutError, match="top of the keyspace"):
        parse_shard_list("-40,40-80")
    with pytest.raises(ShardLayoutError, match="bottom of the keyspace"):
        parse_shard_list("40-80,80-")


def test_parse_shard_list_rejects_empty_input() -> None:
    with pytest.raises(ShardLayoutError):
        parse_shard_list("  ")


@pytest.mark.parametrize(
    "count,expected",
    [
        (1, ["-"]),
        (2, ["-80", "80-"]),
        (4, ["-40", "40-80", "80-c0", "c0-"]),
        (8, ["-20", "20-40", "40-60", "60-80", "80-a0", "a0-c0", "c0-e0", "e0-"]),
    ],
)
def test_generate_shard_layout_matches_vitess_naming(count: int, expected: list[str]) -> None:
    assert generate_shard_layout(count).names == expected


def test_generate_shard_layout_rejects_bad_counts() -> None:
    with pytest.raises(ShardLayoutError):
        generate_shard_layout(0)
    with pytest.raises(ShardLayoutError):
        generate_shard_layout(100_000)


def test_generate_shard_layout_widths_sum_to_one() -> None:
    layout = generate_shard_layout(16)
    assert sum(layout.expected_share()) == pytest.approx(1.0)


def test_index_for_routes_to_the_owning_shard() -> None:
    layout = generate_shard_layout(4)
    assert layout.shard_for(b"\x00").name == "-40"
    assert layout.shard_for(b"\x3f\xff").name == "-40"
    assert layout.shard_for(b"\x40").name == "40-80"
    assert layout.shard_for(b"\xff" * 8).name == "c0-"


def test_index_for_matches_brute_force_contains() -> None:
    layout = generate_shard_layout(8)
    for value in range(0, 256, 7):
        keyspace_id = bytes([value, 0x5A])
        expected = next(i for i, kr in enumerate(layout) if kr.contains(keyspace_id))
        assert layout.index_for(keyspace_id) == expected


def test_single_shard_layout_absorbs_everything() -> None:
    layout = generate_shard_layout(1)
    assert layout.names == ["-"]
    assert layout.shard_for(b"\xff\xff").name == "-"


def test_layout_describe_and_len() -> None:
    layout = parse_shard_list("-80,80-", keyspace="commerce")
    assert len(layout) == 2
    assert layout.keyspace == "commerce"
    assert layout.describe() == "2 shards: -80, 80-"


def test_layout_rejects_empty_shard_tuple() -> None:
    with pytest.raises(ShardLayoutError):
        ShardLayout(())


def _vtctld_dump() -> str:
    return json.dumps(
        {
            "keyspace": "commerce",
            "shards": {
                "-80": {
                    "keyspace": "commerce",
                    "name": "-80",
                    "shard": {"key_range": {"end": base64.b64encode(b"\x80").decode()}},
                },
                "80-": {
                    "keyspace": "commerce",
                    "name": "80-",
                    "shard": {"key_range": {"start": base64.b64encode(b"\x80").decode()}},
                },
            },
        }
    )


def test_load_layout_from_vtctld_json_string(tmp_path) -> None:
    layout = load_layout_from_vtctld_json(_vtctld_dump())
    assert layout.names == ["-80", "80-"]
    assert layout.keyspace == "commerce"


def test_load_layout_from_vtctld_json_file(tmp_path) -> None:
    path = tmp_path / "shards.json"
    path.write_text(_vtctld_dump(), encoding="utf-8")
    assert load_layout_from_vtctld_json(path).names == ["-80", "80-"]


def test_load_layout_from_vtctld_json_array_form() -> None:
    document = json.dumps([{"name": "-80"}, {"name": "80-"}])
    assert load_layout_from_vtctld_json(document).names == ["-80", "80-"]


def test_load_layout_handles_unsharded_keyspace() -> None:
    document = json.dumps({"shards": {"0": {"name": "0", "shard": {"key_range": {}}}}})
    assert load_layout_from_vtctld_json(document).names == ["-"]


def test_load_layout_rejects_invalid_json() -> None:
    with pytest.raises(ShardLayoutError, match="invalid JSON"):
        load_layout_from_vtctld_json("{not json")


def test_load_layout_rejects_empty_dump() -> None:
    with pytest.raises(ShardLayoutError, match="no shards"):
        load_layout_from_vtctld_json("{}")


@pytest.mark.parametrize(
    "token",
    ["-", "-80", "80-", "40-80", "-c0", "c0-", "-80,80-", "-40,40-80,80-c0,c0-", "-40 40-80 80-c0 c0-"],
)
def test_looks_like_key_range_token_accepts_real_key_ranges(token: str) -> None:
    assert looks_like_key_range_token(token) is True


@pytest.mark.parametrize(
    "token",
    [
        "",
        "-c",  # short flag: an odd number of hex digits is never a Vitess key range
        "-f",
        "-i",
        "-v",
        "-h",
        "-1",  # a negative number, not a key range
        "--nope",
        "--shard-list",
        "--shards",
        "--format",
        "--fail-over-skew",
        "80",  # no separator at all
        "--",
        "-zz",
        "-80x",
        "--shard-list=-80,80-",  # the '=' form is handled by argparse itself
    ],
)
def test_looks_like_key_range_token_rejects_flags_and_junk(token: str) -> None:
    assert looks_like_key_range_token(token) is False


def test_every_generated_shard_name_is_recognised_as_a_key_range() -> None:
    # Whatever the tool prints as a shard name must be re-readable as a CLI value.
    for count in (1, 2, 4, 8, 16):
        layout = generate_shard_layout(count)
        assert looks_like_key_range_token(",".join(layout.names))
        for name in layout.names:
            assert looks_like_key_range_token(name)
