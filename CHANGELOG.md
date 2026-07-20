# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-07-20

Initial release.

### Added

- **Vindex simulation** — faithful implementations of the Vitess keyspace-ID functions:
  `hash` (null-key DES-ECB over the big-endian uint64, verified against the keyspace IDs
  published in the Vitess documentation), `xxhash`, `numeric`, `binary`, `reverse_bits`,
  `unicode_loose_md5` (approximated — documented as such), `null`, and scatter modelling for
  `lookup_unique` / `consistent_lookup` / `consistent_lookup_unique`.
- **Shard layouts** — `-80,80-` style key-range lists, generated even N-way splits mirroring
  `GenerateShardRanges`, and parsing of `vtctldclient FindAllShardsInKeyspace --json` dumps
  including base64-encoded protobuf key-range boundaries. Layouts are validated for
  contiguity and full keyspace coverage.
- **Input sources** — CSV, TSV, JSON (array of scalars, array of row objects, or object of
  arrays), newline-delimited values, and live sampling over a MySQL/VTGate DSN behind the
  `DatabaseClient` abstraction with a `FakeClient` used throughout the tests.
- **Analysis** — per-shard row counts and shares measured against each shard's own fraction
  of the keyspace, max/mean ratio, Gini coefficient, coefficient of variation, normalised
  entropy, configurable hot-shard detection, cardinality, null/empty rate, and heavy-hitter
  detection that flags values whose own frequency exceeds a shard's fair share.
- **Cross-shard query risk** — fanout estimation from a query log (`--query-log`) or from a
  co-access grouping column (`--co-access`), reported as a fanout distribution.
- **Compare mode** — multiple `--candidate` columns scored, ranked and explained.
- **Output** — rich terminal report with a per-shard bar chart, `--format json`,
  `--format markdown`, SVG capture via `--save-svg`, and a `--fail-over-skew` gate that
  exits `1` so the tool can run in CI.
- **Subcommands** — `analyze`, `vindex`, `shards` and `links`.
- **Key-range-aware argument parsing** — Vitess shard names normally start with `-`, which
  stock `argparse` reads as an option, so `--shard-list -80,80-` would fail with "expected
  one argument" on Python 3.13 and earlier. `KeyRangeArgumentParser` overrides
  `_parse_optional` to treat key-range tokens as values while leaving real flags and unknown
  options untouched, so ranges can be passed bare on every supported Python.
- **Examples** — deterministic sample datasets (well-distributed `user_id`, whale-tenant
  `tenant_id`, monotonic `order_id`, a query log and a shard dump) with a generator script.

[0.1.0]: https://github.com/sharded-topology/shard-key-analyzer/releases/tag/v0.1.0
