"""Tests for the analysis layer: metrics, hot shards, heavy hitters and fanout."""

from __future__ import annotations

import pytest

from shardkey.analysis import (
    AnalysisError,
    analyse_key,
    coefficient_of_variation,
    compare_candidates,
    extract_predicate_values,
    fanout_from_co_access,
    fanout_from_query_log,
    gini,
    normalised_entropy,
)
from shardkey.keyrange import generate_shard_layout
from shardkey.sources import ValueSample
from shardkey.vindexes import get_vindex


def _sample(values, column="user_id"):
    return ValueSample(column=column, values=list(values), origin="test")


def test_gini_of_even_distribution_is_zero() -> None:
    assert gini([10, 10, 10, 10]) == pytest.approx(0.0, abs=1e-9)


def test_gini_of_maximally_skewed_distribution_approaches_one() -> None:
    assert gini([0, 0, 0, 100]) == pytest.approx(0.75)


def test_gini_of_empty_input_is_zero() -> None:
    assert gini([]) == 0.0
    assert gini([0, 0]) == 0.0


def test_coefficient_of_variation() -> None:
    assert coefficient_of_variation([5, 5, 5]) == pytest.approx(0.0)
    assert coefficient_of_variation([0, 10]) == pytest.approx(1.0)
    assert coefficient_of_variation([]) == 0.0


def test_normalised_entropy_bounds() -> None:
    assert normalised_entropy([25, 25, 25, 25]) == pytest.approx(1.0)
    assert normalised_entropy([100, 0, 0, 0]) == pytest.approx(0.0)
    assert normalised_entropy([7]) == 1.0
    assert normalised_entropy([0, 0]) == 0.0
    assert 0.0 < normalised_entropy([50, 30, 15, 5]) < 1.0


def test_hash_over_sequential_ids_is_balanced() -> None:
    layout = generate_shard_layout(4)
    analysis = analyse_key(_sample(range(1, 20_001)), get_vindex("hash"), layout)
    assert analysis.mapped_rows == 20_000
    assert analysis.metrics.max_mean_ratio < 1.05
    assert analysis.metrics.verdict() in {"excellent", "good"}
    assert analysis.hot_shards == ()
    assert sum(load.rows for load in analysis.loads) == 20_000


def test_numeric_vindex_over_monotonic_ids_pins_one_shard() -> None:
    layout = generate_shard_layout(4)
    analysis = analyse_key(_sample(range(1, 5_001)), get_vindex("numeric"), layout)
    # Big-endian identity: every small integer has a leading zero byte.
    assert analysis.loads[0].rows == 5_000
    assert analysis.metrics.max_mean_ratio == pytest.approx(4.0)
    assert analysis.metrics.verdict() == "poor"
    assert [load.name for load in analysis.hot_shards] == ["-40"]


def test_null_vindex_sends_everything_to_the_first_shard() -> None:
    layout = generate_shard_layout(8)
    analysis = analyse_key(_sample(range(100)), get_vindex("null"), layout)
    assert analysis.loads[0].rows == 100
    assert analysis.metrics.normalised_entropy == pytest.approx(0.0)
    assert analysis.score() < 40


def test_heavy_hitter_is_flagged_as_unbalanceable() -> None:
    layout = generate_shard_layout(4)
    values = ["whale"] * 600 + [f"t{i}" for i in range(400)]
    analysis = analyse_key(_sample(values, column="tenant_id"), get_vindex("xxhash"), layout)
    whale = next(h for h in analysis.heavy_hitters if h.value == "whale")
    assert whale.rows == 600
    assert whale.unbalanceable is True
    assert whale.share == pytest.approx(0.6)
    assert any("fair share" in reason for reason in analysis.reasons())


def test_evenly_spread_values_have_no_unbalanceable_hitters() -> None:
    layout = generate_shard_layout(4)
    analysis = analyse_key(_sample([f"t{i}" for i in range(1000)]), get_vindex("xxhash"), layout)
    assert not any(h.unbalanceable for h in analysis.heavy_hitters)


def test_null_rows_are_counted_and_excluded() -> None:
    layout = generate_shard_layout(2)
    analysis = analyse_key(_sample([1, None, 2, "", 3]), get_vindex("hash"), layout)
    assert analysis.total_rows == 5
    assert analysis.null_rows == 2
    assert analysis.mapped_rows == 3
    assert analysis.null_rate == pytest.approx(40.0)


def test_unmappable_rows_are_reported_not_fatal() -> None:
    layout = generate_shard_layout(2)
    analysis = analyse_key(_sample([1, "acme", 3]), get_vindex("hash"), layout)
    assert analysis.unmappable_rows == 1
    assert analysis.mapped_rows == 2
    assert analysis.warnings


def test_lookup_vindex_warns_about_scatter() -> None:
    layout = generate_shard_layout(4)
    analysis = analyse_key(_sample([1, 2, 3]), get_vindex("consistent_lookup"), layout)
    assert analysis.mapped_rows == 0
    assert any("lookup table" in warning for warning in analysis.warnings)


def test_hot_threshold_is_configurable() -> None:
    layout = generate_shard_layout(2)
    values = list(range(1, 1001))
    strict = analyse_key(_sample(values), get_vindex("numeric"), layout, hot_threshold=1.1)
    lax = analyse_key(_sample(values), get_vindex("numeric"), layout, hot_threshold=10.0)
    assert len(strict.hot_shards) == 1
    assert lax.hot_shards == ()


def test_hot_threshold_must_be_positive() -> None:
    with pytest.raises(AnalysisError):
        analyse_key(_sample([1]), get_vindex("hash"), generate_shard_layout(2), hot_threshold=0)


def test_top_n_bounds_heavy_hitters() -> None:
    layout = generate_shard_layout(2)
    analysis = analyse_key(_sample(range(100)), get_vindex("hash"), layout, top_n=3)
    assert len(analysis.heavy_hitters) == 3


def test_uneven_layout_uses_keyspace_width_as_fair_share() -> None:
    from shardkey.keyrange import parse_shard_list

    layout = parse_shard_list("-c0,c0-")
    analysis = analyse_key(_sample(range(1, 4001)), get_vindex("hash"), layout)
    assert analysis.loads[0].expected_share == pytest.approx(0.75)
    assert analysis.loads[0].ratio == pytest.approx(1.0, abs=0.05)


def test_extract_predicate_values_equality() -> None:
    assert extract_predicate_values("SELECT * FROM t WHERE user_id = 42", "user_id") == ["42"]
    assert extract_predicate_values("select * from t where TENANT_ID = 'acme'", "tenant_id") == ["acme"]


def test_extract_predicate_values_in_list() -> None:
    values = extract_predicate_values("SELECT 1 FROM t WHERE user_id IN (1, 2, 3)", "user_id")
    assert values == ["1", "2", "3"]


def test_extract_predicate_values_absent_column_returns_none() -> None:
    assert extract_predicate_values("SELECT * FROM t WHERE region = 'eu'", "user_id") is None


def test_extract_predicate_values_unconstrained_column_returns_empty() -> None:
    assert extract_predicate_values("SELECT user_id FROM t ORDER BY user_id", "user_id") == []


def test_extract_predicate_values_does_not_match_substrings() -> None:
    assert extract_predicate_values("SELECT * FROM t WHERE parent_user_id = 1", "user_id") is None


def test_fanout_from_query_log() -> None:
    layout = generate_shard_layout(4)
    vindex = get_vindex("hash")
    queries = [
        "-- a comment",
        "",
        "SELECT * FROM orders WHERE user_id = 1",
        "SELECT * FROM orders WHERE user_id = 2",
        "SELECT * FROM orders WHERE region = 'eu'",
    ]
    report = fanout_from_query_log(queries, "user_id", vindex, layout)
    assert report.queries == 3
    assert report.single_shard == 2
    assert report.scatter == 1
    assert report.single_shard_pct == pytest.approx(200 / 3)
    assert report.distribution == {1: 2, 4: 1}
    assert report.mean_fanout == pytest.approx(2.0)


def test_fanout_in_list_can_touch_several_shards() -> None:
    layout = generate_shard_layout(4)
    report = fanout_from_query_log(
        ["SELECT * FROM t WHERE user_id IN (1, 2, 3, 4, 5, 6)"], "user_id", get_vindex("hash"), layout
    )
    assert max(report.distribution) > 1


def test_fanout_from_co_access_groups_rows() -> None:
    layout = generate_shard_layout(4)
    keys = [1, 1, 2, 3]
    groups = ["cart-a", "cart-a", "cart-b", "cart-b"]
    report = fanout_from_co_access(keys, groups, get_vindex("hash"), layout, group_column="cart_id")
    assert report.queries == 2
    assert report.single_shard == 1
    assert "cart_id" in report.source


def test_fanout_from_co_access_ignores_null_groups() -> None:
    layout = generate_shard_layout(2)
    report = fanout_from_co_access([1, 2], [None, "g"], get_vindex("hash"), layout)
    assert report.queries == 1


def test_fanout_from_co_access_rejects_mismatched_lengths() -> None:
    with pytest.raises(AnalysisError, match="co-access column"):
        fanout_from_co_access([1, 2], ["a"], get_vindex("hash"), generate_shard_layout(2))


def test_empty_fanout_report_is_safe() -> None:
    layout = generate_shard_layout(2)
    report = fanout_from_query_log([], "user_id", get_vindex("hash"), layout)
    assert report.queries == 0
    assert report.single_shard_pct == 0.0
    assert report.mean_fanout == 0.0


def test_score_prefers_the_balanced_key() -> None:
    layout = generate_shard_layout(4)
    good = analyse_key(_sample(range(1, 5001), "user_id"), get_vindex("hash"), layout)
    bad = analyse_key(
        _sample(["whale"] * 4000 + [f"t{i}" for i in range(1000)], "tenant_id"),
        get_vindex("xxhash"),
        layout,
    )
    assert good.score() > bad.score()
    assert compare_candidates([bad, good])[0].column == "user_id"


def test_compare_candidates_rejects_empty_input() -> None:
    with pytest.raises(AnalysisError):
        compare_candidates([])


def test_score_is_bounded() -> None:
    layout = generate_shard_layout(4)
    analysis = analyse_key(_sample(range(1, 20001)), get_vindex("hash"), layout)
    assert 0.0 <= analysis.score() <= 100.0


def test_reasons_mentions_low_cardinality() -> None:
    layout = generate_shard_layout(8)
    analysis = analyse_key(_sample(["a", "b", "c"] * 10), get_vindex("xxhash"), layout)
    assert any("distinct values per shard" in reason for reason in analysis.reasons())


def test_empty_sample_does_not_crash() -> None:
    layout = generate_shard_layout(4)
    analysis = analyse_key(_sample([]), get_vindex("hash"), layout)
    assert analysis.total_rows == 0
    assert analysis.metrics.max_mean_ratio == 0.0
    assert analysis.null_rate == 0.0


def test_unbalanceable_is_independent_of_top_n() -> None:
    layout = generate_shard_layout(4)
    values = ["whale"] * 600 + [f"t{i}" for i in range(400)]
    shown = analyse_key(_sample(values, "tenant_id"), get_vindex("xxhash"), layout, top_n=10)
    hidden = analyse_key(_sample(values, "tenant_id"), get_vindex("xxhash"), layout, top_n=0)
    assert hidden.heavy_hitters == ()
    assert [h.value for h in hidden.unbalanceable] == ["whale"]
    assert hidden.score() == shown.score()


def test_unbalanceable_is_empty_for_a_uniform_key() -> None:
    layout = generate_shard_layout(4)
    analysis = analyse_key(_sample(range(1, 4001)), get_vindex("hash"), layout)
    assert analysis.unbalanceable == ()
