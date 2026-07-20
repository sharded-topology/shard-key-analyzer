#!/usr/bin/env python3
"""Regenerate the sample datasets under ``examples/``.

Everything is driven by a fixed seed, so re-running this script reproduces the
committed files byte for byte and keeps the README's captured output honest.

    .venv/bin/python examples/generate.py
"""

from __future__ import annotations

import csv
import json
import random
from pathlib import Path

SEED = 20260720
HERE = Path(__file__).resolve().parent

# One whale tenant plus a long tail -- the classic multi-tenant failure mode.
TENANTS = [
    ("acme-global", 0.42),
    ("northwind", 0.11),
    ("initech", 0.08),
    ("umbrella", 0.06),
    ("hooli", 0.05),
    ("stark-industries", 0.04),
    ("wayne-enterprises", 0.03),
    ("cyberdyne", 0.03),
]
ROWS = 20_000
REGIONS = ["eu-west", "us-east", "us-west", "ap-south"]


def _tenant_pool(rng: random.Random) -> list[str]:
    pool: list[str] = []
    for name, weight in TENANTS:
        pool += [name] * int(weight * 1000)
    tail = 1000 - len(pool)
    pool += [f"tenant-{rng.randrange(1000, 9999)}" for _ in range(max(tail, 0))]
    return pool


def build_orders(rng: random.Random) -> list[dict[str, object]]:
    """Build the main ``orders`` sample: well-distributed, skewed and monotonic keys."""
    pool = _tenant_pool(rng)
    rows: list[dict[str, object]] = []
    for index in range(ROWS):
        tenant = rng.choice(pool)
        rows.append(
            {
                "order_id": 900_000_000 + index,
                "user_id": rng.randrange(1, 4_000_000),
                "tenant_id": tenant,
                "customer_email": f"user{rng.randrange(1, 4_000_000)}@example.com",
                "region": rng.choice(REGIONS),
                "cart_id": 500_000 + index // 3,
            }
        )
    return rows


def build_queries(rng: random.Random, rows: list[dict[str, object]]) -> list[str]:
    """Build a representative query log mixing point lookups and scatters."""
    queries = [
        "-- Sample application query log for shard-key-analyzer.",
        "-- Each line is one query as VTGate would receive it.",
    ]
    for _ in range(2_000):
        row = rng.choice(rows)
        roll = rng.random()
        if roll < 0.55:
            queries.append(f"SELECT * FROM orders WHERE user_id = {row['user_id']}")
        elif roll < 0.70:
            queries.append(f"SELECT * FROM orders WHERE order_id = {row['order_id']}")
        elif roll < 0.82:
            others = [rng.choice(rows)["user_id"] for _ in range(3)]
            ids = ", ".join(str(v) for v in [row["user_id"], *others])
            queries.append(f"SELECT * FROM orders WHERE user_id IN ({ids})")
        elif roll < 0.92:
            queries.append(f"SELECT * FROM orders WHERE tenant_id = '{row['tenant_id']}'")
        else:
            queries.append(f"SELECT count(*) FROM orders WHERE region = '{row['region']}'")
    return queries


def build_shards_json() -> dict[str, object]:
    """Build a stand-in for ``vtctldclient FindAllShardsInKeyspace commerce --json``."""
    import base64

    boundaries = [b"", b"\x40", b"\x80", b"\xc0", b""]
    shards = {}
    for index in range(4):
        start, end = boundaries[index], boundaries[index + 1]
        name = f"{start.hex()}-{end.hex()}"
        key_range: dict[str, str] = {}
        if start:
            key_range["start"] = base64.b64encode(start).decode()
        if end:
            key_range["end"] = base64.b64encode(end).decode()
        shards[name] = {
            "keyspace": "commerce",
            "name": name,
            "shard": {
                "primary_alias": {"cell": "zone1", "uid": 100 + index},
                "key_range": key_range,
                "is_primary_serving": True,
            },
        }
    return {"keyspace": "commerce", "shards": shards}


def main() -> None:
    """Write every example dataset into ``examples/``."""
    rng = random.Random(SEED)
    rows = build_orders(rng)

    with (HERE / "orders.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    (HERE / "user_ids.txt").write_text(
        "\n".join(str(row["user_id"]) for row in rows) + "\n", encoding="utf-8"
    )
    (HERE / "tenant_ids.json").write_text(
        json.dumps([row["tenant_id"] for row in rows], indent=0), encoding="utf-8"
    )
    (HERE / "order_ids.txt").write_text(
        "\n".join(str(row["order_id"]) for row in rows) + "\n", encoding="utf-8"
    )
    (HERE / "queries.log").write_text(
        "\n".join(build_queries(rng, rows)) + "\n", encoding="utf-8"
    )
    (HERE / "shards.json").write_text(
        json.dumps(build_shards_json(), indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {ROWS:,} rows of sample data to {HERE}")


if __name__ == "__main__":
    main()
