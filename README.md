# shard-key-analyzer

Simulate a Vitess vindex over a shard layout and see the skew, the hot shards and the
scatter-gather risk **before** you commit to a shard key.

[![CI](https://github.com/sharded-topology/shard-key-analyzer/actions/workflows/ci.yml/badge.svg)](https://github.com/sharded-topology/shard-key-analyzer/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)

---

## What it does

Picking a shard key is the one decision in a Vitess migration you cannot cheaply undo.
Once a keyspace is sharded on `tenant_id`, changing to `user_id` means a full
[MoveTables/Reshard](https://vitess.io/docs/reference/vreplication/reshard/) cycle across
every table that references it. The cost of getting it wrong is measured in weeks.

`shard-key-analyzer` lets you answer the question offline, from a sample of real values:

- **Faithful vindex simulation.** It reimplements the actual Vitess keyspace-ID functions
  (`hash`, `xxhash`, `numeric`, `binary`, `reverse_bits`, `unicode_loose_md5`, `null`, and
  lookup-style vindexes), so the shard each row lands on is the shard it would really land on.
- **Real shard layouts.** `-80,80-` style key-range lists, a generated even N-way split, or a
  `vtctldclient FindAllShardsInKeyspace --json` dump straight from your cluster.
- **Skew metrics that mean something.** Per-shard counts, max/mean ratio, Gini coefficient,
  coefficient of variation and normalised entropy — each shard measured against *its own*
  fair share of the keyspace, so uneven layouts like `-c0,c0-` are scored correctly.
- **Heavy-hitter detection.** The insight most tools miss: if one value's own frequency
  exceeds a shard's fair share, **no vindex can balance it**. A vindex maps one value to
  exactly one shard. A whale tenant at 42% of rows will pin 42% of your traffic to one
  shard whether you pick `hash`, `xxhash` or anything else. The tool says so, loudly.
- **Cross-shard query risk.** Feed it a query log or a co-access grouping column and it
  estimates what fraction of your reads stay single-shard versus fanning out.
- **Compare mode.** Score several candidate keys side by side, ranked, with reasoning.

Output is a rich terminal report, `--format json` for automation, or `--format markdown`
to paste into a design doc. It exits non-zero when skew crosses `--fail-over-skew`, so it
works as a CI gate on a periodically refreshed sample.

## Demo

A badly chosen key — `tenant_id` on a multi-tenant e-commerce dataset with one whale
tenant — analysed against the four-shard `commerce` keyspace:

![Terminal report showing tenant_id distributing 50% of rows onto shard 80-c0, with acme-global flagged as exceeding a shard's fair share](docs/demo.svg)

Comparing three candidate keys against the same shard layout and a 2,000-query sample log:

![Terminal report ranking user_id, order_id and tenant_id as candidate shard keys](docs/compare.svg)

Both images are real output captured with `--save-svg`. Reproduce them with the commands in
[Worked examples](#worked-examples).

## Install and quickstart

```bash
git clone https://github.com/sharded-topology/shard-key-analyzer.git
cd shard-key-analyzer
python -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Then run it against the bundled sample data:

```bash
.venv/bin/python -m shardkey analyze \
  --input examples/orders.csv \
  --candidate user_id \
  --shards 4
```

Everything works offline. The only feature that touches a network is `--dsn`.

## Worked examples

All output below is captured verbatim from this repository. The sample datasets are
generated deterministically by `examples/generate.py`, so these commands reproduce exactly.

### Inspect a shard layout

```console
$ .venv/bin/python -m shardkey shards --shards 8
8 shards: -20, 20-40, 40-60, 60-80, 80-a0, a0-c0, c0-e0, e0-
  -20                   12.5000% of the keyspace
  20-40                 12.5000% of the keyspace
  40-60                 12.5000% of the keyspace
  60-80                 12.5000% of the keyspace
  80-a0                 12.5000% of the keyspace
  a0-c0                 12.5000% of the keyspace
  c0-e0                 12.5000% of the keyspace
  e0-                   12.5000% of the keyspace
```

Key ranges can be passed bare, exactly as Vitess spells them — no quoting, no `=`, and no
escaping needed even though they start with `-`:

```console
$ .venv/bin/python -m shardkey shards --shard-list -40,40-80,80-c0,c0-
4 shards: -40, 40-80, 80-c0, c0-
  -40                   25.0000% of the keyspace
  40-80                 25.0000% of the keyspace
  80-c0                 25.0000% of the keyspace
  c0-                   25.0000% of the keyspace
```

Uneven layouts work too, and each shard is scored against its own share of the keyspace
rather than a flat `1/N`:

```console
$ .venv/bin/python -m shardkey shards --shard-list -c0,c0-
2 shards: -c0, c0-
  -c0                   75.0000% of the keyspace
  c0-                   25.0000% of the keyspace
```

### Map individual values to keyspace IDs

The `vindex` subcommand is the debugging escape hatch: it shows exactly what keyspace ID a
value produces and which shard owns it.

```console
$ .venv/bin/python -m shardkey vindex 1 2 3 42 acme-global --shards 4 --vindex hash
vindex hash: DES-ECB(key=0x00*8) over big-endian uint64 (3DES with a null key collapses to DES)
layout: 4 shards: -40, 40-80, 80-c0, c0-
  1            166b40b44aba4bd6  -> -40
  2            06e7ea22ce92708f  -> -40
  3            4eb190c9a2fa169c  -> 40-80
  42           61f0f4f610d0a79a  -> 40-80
  acme-global  !! 'acme-global' is not an integer
```

Those first three keyspace IDs are the values published in the Vitess documentation for the
`hash` vindex — see [How it works](#how-it-works) for how that is verified in the test suite.

For string keys, `xxhash` is the usual choice:

```console
$ .venv/bin/python -m shardkey vindex acme-global northwind --shards 4 --vindex xxhash
vindex xxhash: XXH64(seed=0) of Value.ToBytes(), packed little-endian into 8 bytes
layout: 4 shards: -40, 40-80, 80-c0, c0-
  acme-global  a19472e574d3f3a6  -> 80-c0
  northwind    4641e4ac12e0adab  -> 40-80
```

### Analyse a candidate key against a live layout

Reading the shard layout from a `vtctldclient` dump (`examples/shards.json` is a captured
sample of that JSON shape), with `cart_id` as the co-access column:

```bash
.venv/bin/python -m shardkey analyze \
  --input examples/orders.csv \
  --candidate tenant_id --vindex xxhash \
  --shards-json examples/shards.json \
  --co-access cart_id \
  --top-n 6 --width 104
```

That is the first demo image above. The headline: `acme-global` is 42% of all rows, lands on
shard `80-c0`, and drags that shard to **2.01x** its fair share. No vindex fixes that — the
options are a composite key, a dedicated keyspace for the whale tenant, or accepting the
imbalance. See
[Securing multi-tenant sharded databases](https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/securing-multi-tenant-sharded-databases/)
for how that trade-off is usually resolved.

### Compare candidate keys

```bash
.venv/bin/python -m shardkey analyze \
  --input examples/orders.csv \
  -c user_id -c tenant_id -c order_id \
  -v hash -v xxhash -v hash \
  --shards 4 \
  --query-log examples/queries.log \
  --top-n 0 --no-links --width 104
```

```
                                Candidate ranking
┏━━━┳━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━┳━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━━━━┓
┃ # ┃ candidate ┃ vindex ┃ score ┃ max/mean ┃  gini ┃ hot shards ┃ single-shard ┃
┡━━━╇━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━╇━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━━━━┩
│ 1 │ user_id   │ hash   │  93.2 │    1.02x │ 0.008 │          0 │        54.4% │
│ 2 │ order_id  │ hash   │  87.1 │    1.01x │ 0.003 │          0 │        13.9% │
│ 3 │ tenant_id │ xxhash │  54.0 │    2.01x │ 0.329 │          1 │        10.8% │
└───┴───────────┴────────┴───────┴──────────┴───────┴────────────┴──────────────┘
```

`order_id` distributes beautifully but scores below `user_id`, because only 13.9% of the
sampled queries filter on it — the rest become scatter-gathers. That trade-off between
*even distribution* and *routable queries* is the whole game;
[Reducing scatter-gather query fanout](https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/vtgate-routing-architecture-deep-dive/reducing-scatter-gather-query-fanout/)
covers what it costs at VTGate.

### Why `numeric` on a monotonic ID is a trap

`order_id` here is a monotonically increasing integer starting at 900,000,000. Under the
`numeric` vindex (the identity map), every one of those values has a leading zero byte:

```console
$ .venv/bin/python -m shardkey analyze --input examples/order_ids.txt --shards 4 --vindex numeric --format json --top-n 0 \
    | python3 -c "import json,sys; d=json.load(sys.stdin)['candidates'][0]; print([s['rows'] for s in d['shards']], d['metrics']['max_mean_ratio'], d['score'])"
[20000, 0, 0, 0] 4.0 40.0
```

All 20,000 rows on one shard. `reverse_bits` takes the same monotonic IDs and spreads them
perfectly, which is exactly what it exists for:

```console
$ .venv/bin/python -m shardkey analyze --input examples/order_ids.txt --shards 4 --vindex reverse_bits --format json --top-n 0 \
    | python3 -c "import json,sys; d=json.load(sys.stdin)['candidates'][0]; print([s['rows'] for s in d['shards']], d['metrics']['max_mean_ratio'], d['score'])"
[5000, 5000, 5000, 5000] 1.0 100.0
```

[Range vs hash vindex selection](https://www.shardedtopology.org/vschema-configuration-routing-rule-management/vindex-selection-and-tuning/range-vs-hash-vindex-selection/)
explains when each of those is the right answer.

### Markdown output for a design doc

```bash
.venv/bin/python -m shardkey analyze --input examples/orders.csv \
  -c tenant_id -v xxhash --shards 4 --top-n 3 --format markdown
```

```markdown
# Shard key analysis

Keyspace (unnamed) — 4 shards: -40, 40-80, 80-c0, c0-

## `tenant_id` via `xxhash`

*Algorithm:* XXH64(seed=0) of Value.ToBytes(), packed little-endian into 8 bytes

| metric | value |
|---|---|
| rows sampled | 20,000 |
| rows mapped | 20,000 |
| distinct values | 187 |
| null / empty | 0 (0.00%) |
| max/mean ratio | 2.009x |
| Gini coefficient | 0.3285 |
| coefficient of variation | 0.6220 |
| normalised entropy | 0.8664 |
| verdict | **poor** |
| score | 65.4/100 |
```

(truncated — the full document also carries the per-shard table, heavy hitters, findings and
further-reading links.)

### Use it as a CI gate

```bash
.venv/bin/python -m shardkey analyze --input examples/orders.csv \
  --candidate tenant_id --vindex xxhash --shards 4 \
  --format json --fail-over-skew 1.25
# exits 1: skew gate failed: max/mean ratio 2.009x exceeds --fail-over-skew 1.250x
```

### Sampling from a live cluster

VTGate speaks the MySQL protocol, so the same DSN works against VTGate or a backing MySQL:

```bash
.venv/bin/python -m shardkey analyze \
  --dsn 'mysql://vt_app:secret@vtgate.internal:15306/commerce' \
  --table orders \
  --candidate user_id --candidate tenant_id \
  --limit 200000 --where 'created_at > NOW() - INTERVAL 30 DAY' \
  --shards-json <(vtctldclient FindAllShardsInKeyspace commerce --format=json)
```

Sampling is strictly read-only: one `SELECT <columns> FROM <table> [WHERE ...] [ORDER BY ...]
LIMIT <n>`. Table and column identifiers are validated against `[A-Za-z_][A-Za-z0-9_$]*` and
backtick-quoted; `--where` and `--order-by` are passed through verbatim and are your
responsibility. For a randomised sample rather than a prefix scan, add `--order-by 'RAND()'`
— but be aware of what a full sort costs on a large table.

## CLI reference

```
python -m shardkey [--version] {analyze,vindex,shards,links} ...
```

### `analyze`

Analyse one or more candidate shard keys.

**Shard layout** (exactly one required)

| Flag | Description |
|---|---|
| `--shards N` | Generate an even N-way layout. Powers of two give byte-aligned boundaries. |
| `--shard-list RANGES` | Explicit list, e.g. `-80,80-` or `-40 40-80 80-c0 c0-`. Leading-`-` ranges may be passed bare — see [Key ranges on the command line](#key-ranges-on-the-command-line). |
| `--shards-json PATH` | A `vtctldclient ... --json` dump. |
| `--keyspace NAME` | Keyspace name, used for report labelling only. |

**Input**

| Flag | Description |
|---|---|
| `--input PATH`, `-i PATH` | CSV/TSV/JSON/newline-delimited file of sampled values. |
| `--delimiter CHAR` | Force a delimiter instead of sniffing it. |
| `--dsn DSN` | Live MySQL/VTGate DSN. Mutually exclusive with `--input`. |
| `--table NAME` | Table to sample from. Required with `--dsn`. |
| `--limit N` | Row limit for the live sample (default: `100000`). |
| `--where CLAUSE` | Raw `WHERE` clause appended to the sampling query. |
| `--order-by CLAUSE` | Raw `ORDER BY` clause appended to the sampling query. |
| `--connect-timeout SECONDS` | Live connect timeout (default: `10`). |

**Candidates**

| Flag | Description |
|---|---|
| `--candidate COLUMN`, `-c` | Candidate column. Repeat to compare candidates side by side. |
| `--vindex NAME`, `-v` | Vindex to simulate. Give once for all candidates, or once per candidate. Default `hash`. |

**Analysis tuning**

| Flag | Description |
|---|---|
| `--hot-threshold RATIO` | Hot-shard cutoff as a multiple of fair share (default: `1.5`). |
| `--top-n N` | Heavy-hitter values to display (default: `10`). Does not affect scoring. |
| `--query-log PATH` | File of sample queries used to estimate fanout. |
| `--co-access COLUMN` | Grouping column: rows sharing a value are assumed to be fetched together. |
| `--fail-over-skew RATIO` | Exit `1` when the max/mean shard ratio exceeds `RATIO`. |

**Output**

| Flag | Description |
|---|---|
| `--format {text,json,markdown}`, `-f` | Output format (default: `text`). |
| `--width N` | Force the rendering width. |
| `--no-color` | Disable ANSI colour. |
| `--no-links` | Omit the further-reading footer. |
| `--save-svg PATH` | Also write the rendered report to an SVG file. |

### `vindex`

`python -m shardkey vindex VALUE [VALUE ...] [--vindex NAME] [--format {text,json}]`
plus the shard-layout flags. Maps values to keyspace IDs and shards.

### `shards`

`python -m shardkey shards [--format {text,json}]` plus the shard-layout flags. Prints or
converts a layout — useful for turning a `vtctldclient` dump into a readable range list.

### `links`

`python -m shardkey links [--format {text,json}]`. Lists the further-reading references the
reports draw from.

## How it works

### Vindex algorithms

Every vindex maps a value to a **keyspace ID**, a byte string VTGate compares against shard
key ranges using plain lexicographic byte comparison (`key.KeyRangeContains`). What each one
implements, precisely:

| Vindex | Algorithm | Verified? |
|---|---|---|
| `hash` | DES-ECB with an all-zero 8-byte key over the big-endian `uint64`. Vitess builds a 3DES cipher from a 24-byte zero key; EDE with one repeated key collapses to single DES, so this is bit-for-bit identical. | **Yes** — matches the keyspace IDs published in the Vitess docs (`1 → 166b40b44aba4bd6`, `2 → 06e7ea22ce92708f`, `3 → 4eb190c9a2fa169c`, `4 → d2fd8867d50d2dfe`, `5 → 70bb023c810ca87a`, `6 → f098480ac4c4be71`), asserted in `tests/test_vindexes.py`. |
| `xxhash` | XXH64 (seed 0) of the value's byte representation, packed **little-endian** into 8 bytes. | Algorithm implemented as documented; **not** verified against a live cluster. See the caveat below. |
| `numeric` | Identity — the big-endian `uint64` encoding of the value. | Trivially exact. |
| `binary` | Identity — the raw value bytes used verbatim. | Trivially exact. |
| `reverse_bits` | `bits.Reverse64` of the `uint64`, packed big-endian. | Trivially exact. |
| `unicode_loose_md5` | MD5 over a case- and accent-insensitive normalisation of the string. | **Approximate** — see the caveat below. |
| `null` | Constant keyspace ID `0x00`; everything lands on the lowest shard. | Trivially exact. |
| `lookup_unique`, `consistent_lookup`, `consistent_lookup_unique` | Modelled as an unconditional scatter — the destination comes from a lookup table, not the value. | Modelled, not computed. |

An important detail that trips people up: Vitess stores every column value as a byte string
in `sqltypes.Value`. An `INT64` of `1` is the *two bytes* `b"1"`, not a packed integer. So
`xxhash`, `binary` and `unicode_loose_md5` hash the decimal text; only `hash`, `numeric` and
`reverse_bits` parse a real `uint64`. This tool reproduces that.

**Honest caveats.** The `hash` vindex is verified against published keyspace IDs and you can
rely on it. For `xxhash` this implementation follows the documented algorithm and the
little-endian packing that Vitess uses, but it has **not** been cross-checked against a
running cluster, so treat the exact byte values as unverified — the *distribution* is
correct either way, since XXH64 is uniform regardless of byte order. `unicode_loose_md5` is
explicitly an **approximation**: Vitess derives its sort key from Go's `x/text/collate`
package, which cannot be reproduced outside Go. This implementation uses NFKD decomposition,
combining-mark stripping and case folding before the MD5. Values that differ only by case or
accent collide exactly as they do in Vitess, and the distribution is sound, but individual
keyspace-ID bytes will not match a live cluster. Do not use this tool to predict which shard
a *specific* string lands on under `unicode_loose_md5`.

### Key ranges on the command line

Vitess shard names usually start with `-` (`-80`, `-40`, and the bare `-` of an unsharded
keyspace), and stock `argparse` reads any token starting with a prefix character as an
option — so `--shard-list -80,80-` fails with *"expected one argument"* on every Python up
to and including 3.13. (`-80` on its own survives only by accident, because it matches
argparse's negative-number pattern; add a second range and it breaks.)

`KeyRangeArgumentParser` in `shardkey/cli.py` overrides `_parse_optional` and returns `None`
— "this token is a value, not an option" — for anything that looks like a key range.
Returning `None` is the one part of that private API whose meaning is stable across
versions; every other case is delegated to `super()`, so the version-specific return shape
(a 3-tuple up to 3.12, a 4-tuple from 3.13) is never constructed and the fix is
version-independent.

Real flags are never swallowed. Registered option strings are checked first, and a key-range
bound must be a *whole number of bytes* — which is true of Vitess key ranges and false of
every short flag, since `-c`, `-f`, `-i` and `-v` all have an odd number of hex digits after
the dash. `--nope` and `-Z` still produce the normal unknown-option error, and
`--shard-list -c` still correctly reports a missing value. All of that is covered by
regression tests in `tests/test_cli.py` and `tests/test_keyrange.py`.

### Skew metrics

Each shard's **fair share** is the fraction of the 64-bit keyspace its key range covers, not
simply `1/N`. That matters for uneven layouts: in `-c0,c0-`, the first shard should hold 75%
of rows, and holding exactly 75% scores as perfect.

- **max/mean ratio** — the hottest shard divided by the mean. `1.0` is perfect. The verdict
  bands are `≤1.10` excellent, `≤1.25` good, `≤2.0` marginal, above that poor.
- **Gini coefficient** — `0.0` perfectly even, approaching `1.0` maximally concentrated.
- **Coefficient of variation** — population standard deviation over the mean.
- **Normalised entropy** — Shannon entropy divided by `log(N)`. `1.0` means every shard
  carries its share; `0.0` means one shard has everything.

### Heavy hitters

A value's share of the sample is compared against `1/N`. If one value exceeds it, that value
alone would overload a shard, and it is flagged `unbalanceable` — because a vindex is a
function, and a function maps one input to exactly one output shard. This detection runs over
the complete frequency table regardless of `--top-n`, so lowering the display count cannot
flatter a bad key.

### Query fanout

Two independent models, both estimates:

- **`--query-log`** — for each query, a regex looks for `column = literal` or
  `column IN (...)`. Matched literals are routed through the vindex and the distinct shard
  count is the fanout. A query with *no* predicate on the column is counted as a full
  scatter across every shard, which is what VTGate must do.
- **`--co-access COLUMN`** — rows sharing a value in the grouping column are assumed to be
  fetched together (an order and its line items, a cart and its entries). The fanout of that
  access is the number of distinct shards the group's key values land on.

The regex approach is deliberately simple and is *not* a SQL parser. See
[Limitations](#limitations).

### Scoring

The 0–100 score weights: 45 points for balance (normalised entropy), 25 for the absence of
unbalanceable heavy hitters, 15 for single-shard query routing (falling back to balance when
no query data is supplied), 10 for cardinality headroom, and 5 for a low null rate. It is a
heuristic for ranking candidates against each other, not an absolute grade — always read the
findings underneath it.

## Configuration

There is no config file. Every knob is a CLI flag, so runs are reproducible from shell
history and from CI definitions. `pyproject.toml` carries only ruff and pytest settings.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success. |
| `1` | The `--fail-over-skew` gate failed. |
| `2` | Usage or input error — bad layout, missing column, unreadable file, connection failure. |

## Limitations

Be aware of these before you make a decision on this tool's output.

- **A sample is not the future.** The distribution of today's rows predicts tomorrow's only
  if growth is proportional. A tenant onboarding next quarter can invalidate the analysis.
- **Rows are not load.** This measures where *rows* land, not where *queries* land. A shard
  with 25% of rows can still carry 60% of QPS. Combine with `--query-log` and with real
  per-shard query metrics.
- **The query-log parser is regex-based**, not a SQL parser. It handles `col = literal` and
  `col IN (...)`, including quoted strings, but not subqueries, joins where the predicate
  sits on another table, prepared-statement placeholders, `BETWEEN`, or `OR` chains. Queries
  it cannot resolve are counted as scatters, which biases the estimate *pessimistic* — a
  deliberate choice, since underestimating fanout is the dangerous error.
- **`unicode_loose_md5` keyspace IDs are approximate** and `xxhash` byte values are
  unverified against a live cluster, as described in [How it works](#how-it-works).
- **Lookup vindexes cannot be simulated.** `lookup_unique` and the `consistent_lookup` family
  resolve destinations through a lookup table, so the tool reports them as an unconditional
  scatter rather than inventing a distribution.
- **Only the primary vindex is modelled.** Multi-column vindexes, `region_json`, and the
  interaction between a primary vindex and secondary lookup vindexes are out of scope.
- **Sequence tables and auto-increment behaviour are not modelled**, and neither is the
  effect of an in-flight Reshard on the serving layout.
- **`--dsn` sampling reads a prefix** unless you supply `--order-by 'RAND()'`, and a prefix
  of a table clustered on the shard-key candidate is not a representative sample.

## Development and testing

```bash
.venv/bin/python -m pytest -q     # 204 tests, all offline
.venv/bin/ruff check .
.venv/bin/python examples/generate.py   # regenerate the sample datasets deterministically
```

The test suite runs entirely offline. Live database access goes through the `DatabaseClient`
abstraction in `shardkey/sources.py`; tests use `FakeClient`, which replays canned rows.
CI runs pytest and ruff on Python 3.11, 3.12 and 3.13, verifies that `examples/generate.py`
reproduces the committed datasets byte for byte, and smoke-tests the documented commands.

The code is layered: `vindexes` (keyspace IDs) → `keyrange` (routing) → `sources` (input) →
`analysis` (metrics) → `render` (output) → `cli`. Each layer depends only on the ones above
it. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Further reading

This tool was built alongside the **Sharded Topology** field guide, and its reports link back
to the relevant chapters.

- [Vitess sharding architecture and topology design](https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/) — the umbrella guide.
- [Understanding Vitess keyspace partitioning models](https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/understanding-vitess-keyspace-partitioning-models/) — what a keyspace ID actually is and how ranges divide it.
- [How to calculate optimal shard count for MySQL](https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/understanding-vitess-keyspace-partitioning-models/how-to-calculate-optimal-shard-count-for-mysql/) — pairs with `--shards N`.
- [Designing horizontal shard topologies](https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/designing-horizontal-shard-topologies/) — layout choices beyond an even power-of-two split.
- [Shard key selection best practices for e-commerce](https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/designing-horizontal-shard-topologies/shard-key-selection-best-practices-for-e-commerce/) — the decision this tool informs.
- [Range vs hash vindex selection](https://www.shardedtopology.org/vschema-configuration-routing-rule-management/vindex-selection-and-tuning/range-vs-hash-vindex-selection/) — choosing between the vindex types simulated here.
- [Reducing scatter-gather query fanout](https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/vtgate-routing-architecture-deep-dive/reducing-scatter-gather-query-fanout/) — what the fanout numbers cost at VTGate.
- [Securing multi-tenant sharded databases](https://www.shardedtopology.org/vitess-sharding-architecture-topology-design/securing-multi-tenant-sharded-databases/) — when a whale tenant needs its own keyspace.

Upstream: the [Vitess documentation](https://vitess.io/docs/) is the authority on vindex
semantics; where this tool and Vitess disagree, Vitess is right — please open an issue.

## Licence

MIT — see [LICENSE](LICENSE).
