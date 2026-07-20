"""Tests for the input-source layer."""

from __future__ import annotations

import json

import pytest

from shardkey.sources import (
    FakeClient,
    SourceError,
    build_sample_query,
    is_null,
    load_samples,
    load_values,
    parse_dsn,
    sample_from_database,
)


def test_load_newline_delimited_values(tmp_path) -> None:
    path = tmp_path / "ids.txt"
    path.write_text("1\n2\n3\n\n4\n", encoding="utf-8")
    sample = load_values(path)
    assert sample.values == [1, 2, 3, 4]
    assert sample.column == "value"


def test_load_csv_with_header(tmp_path) -> None:
    path = tmp_path / "orders.csv"
    path.write_text("user_id,tenant_id\n1,acme\n2,initech\n", encoding="utf-8")
    samples = load_samples(path)
    assert set(samples) == {"user_id", "tenant_id"}
    assert samples["user_id"].values == [1, 2]
    assert samples["tenant_id"].values == ["acme", "initech"]


def test_load_tsv(tmp_path) -> None:
    path = tmp_path / "orders.tsv"
    path.write_text("user_id\ttenant\n1\tacme\n2\thooli\n", encoding="utf-8")
    samples = load_samples(path)
    assert samples["tenant"].values == ["acme", "hooli"]


def test_load_csv_without_header(tmp_path) -> None:
    path = tmp_path / "raw.csv"
    path.write_text("1,2\n3,4\n", encoding="utf-8")
    samples = load_samples(path)
    assert samples["value"].values == [1, 3]


def test_load_json_array_of_scalars(tmp_path) -> None:
    path = tmp_path / "ids.json"
    path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert load_values(path).values == [1, 2, 3]


def test_load_json_array_of_objects(tmp_path) -> None:
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]), encoding="utf-8")
    samples = load_samples(path)
    assert samples["a"].values == [1, 2]
    assert samples["b"].values == ["x", "y"]


def test_load_json_object_of_arrays(tmp_path) -> None:
    path = tmp_path / "cols.json"
    path.write_text(json.dumps({"a": [1, 2], "b": [3, 4]}), encoding="utf-8")
    assert load_samples(path)["b"].values == [3, 4]


def test_load_json_rejects_bad_shape(tmp_path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"a": 1}), encoding="utf-8")
    with pytest.raises(SourceError, match="map column names to arrays"):
        load_samples(path)


def test_load_json_rejects_invalid_json(tmp_path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("{oops", encoding="utf-8")
    with pytest.raises(SourceError, match="invalid JSON"):
        load_samples(path)


def test_load_values_requires_column_for_multicolumn_files(tmp_path) -> None:
    path = tmp_path / "orders.csv"
    path.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(SourceError, match="multiple columns"):
        load_values(path)


def test_load_values_reports_unknown_column(tmp_path) -> None:
    path = tmp_path / "orders.csv"
    path.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(SourceError, match="not found"):
        load_values(path, column="c")


def test_missing_file_raises_source_error(tmp_path) -> None:
    with pytest.raises(SourceError, match="not found"):
        load_values(tmp_path / "nope.txt")


def test_null_detection() -> None:
    assert is_null(None)
    assert is_null("")
    assert is_null("  NULL ")
    assert is_null(b"  ")
    assert not is_null(0)
    assert not is_null("acme")


def test_sample_counts_nulls(tmp_path) -> None:
    path = tmp_path / "ids.csv"
    path.write_text("user_id\n1\nNULL\n3\n", encoding="utf-8")
    sample = load_values(path, column="user_id")
    assert sample.null_count == 1
    assert sample.non_null == [1, 3]
    assert len(sample) == 3


def test_parse_dsn_url_form() -> None:
    dsn = parse_dsn("mysql://vt_app:secret@10.0.0.5:15306/commerce")
    assert (dsn.host, dsn.port, dsn.user, dsn.database) == ("10.0.0.5", 15306, "vt_app", "commerce")
    assert "secret" not in dsn.redacted()


def test_parse_dsn_go_driver_form() -> None:
    dsn = parse_dsn("vt_app:secret@tcp(vtgate:15306)/commerce?charset=utf8mb4")
    assert (dsn.host, dsn.port, dsn.database) == ("vtgate", 15306, "commerce")
    assert dsn.options["charset"] == "utf8mb4"


def test_parse_dsn_defaults_port() -> None:
    assert parse_dsn("mysql://root@localhost/commerce").port == 3306


def test_parse_dsn_rejects_bad_scheme() -> None:
    with pytest.raises(SourceError, match="unsupported DSN scheme"):
        parse_dsn("postgres://x@y/z")


def test_parse_dsn_rejects_empty() -> None:
    with pytest.raises(SourceError):
        parse_dsn("")


def test_build_sample_query_quotes_identifiers() -> None:
    sql = build_sample_query("orders", ["user_id", "tenant_id"], 500)
    assert sql == "SELECT `user_id`, `tenant_id` FROM `orders` LIMIT 500"


def test_build_sample_query_supports_schema_qualified_tables() -> None:
    sql = build_sample_query("commerce.orders", ["id"], 10)
    assert sql.startswith("SELECT `id` FROM `commerce`.`orders`")


def test_build_sample_query_appends_where_and_order() -> None:
    sql = build_sample_query("orders", ["id"], 5, where="created_at > NOW() - INTERVAL 1 DAY", order_by="RAND()")
    assert "WHERE created_at > NOW() - INTERVAL 1 DAY" in sql
    assert "ORDER BY RAND()" in sql
    assert sql.endswith("LIMIT 5")


def test_build_sample_query_rejects_injection_in_identifiers() -> None:
    with pytest.raises(SourceError, match="refusing to build"):
        build_sample_query("orders; DROP TABLE users", ["id"], 5)
    with pytest.raises(SourceError, match="refusing to build"):
        build_sample_query("orders", ["id`, (SELECT 1)"], 5)


def test_build_sample_query_rejects_bad_limit() -> None:
    with pytest.raises(SourceError):
        build_sample_query("orders", ["id"], 0)


def test_sample_from_database_uses_the_fake_client() -> None:
    client = FakeClient([(1, "acme"), (2, "hooli"), (3, "acme")])
    samples = sample_from_database(client, "orders", ["user_id", "tenant_id"], 1000)
    assert samples["user_id"].values == [1, 2, 3]
    assert samples["tenant_id"].values == ["acme", "hooli", "acme"]
    assert client.queries == ["SELECT `user_id`, `tenant_id` FROM `orders` LIMIT 1000"]
    assert "live sample" in samples["user_id"].origin


def test_sample_from_database_requires_columns() -> None:
    with pytest.raises(SourceError, match="at least one column"):
        sample_from_database(FakeClient(), "orders", [], 10)


def test_fake_client_context_manager_closes() -> None:
    with FakeClient([(1,)]) as client:
        assert client.query("SELECT 1") == [(1,)]
    assert client.closed is True
    with pytest.raises(SourceError, match="closed"):
        client.query("SELECT 1")
