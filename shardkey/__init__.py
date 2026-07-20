"""shard-key-analyzer: simulate Vitess vindexes over a shard layout before you commit.

The package is deliberately layered:

* :mod:`shardkey.vindexes`  -- faithful vindex (keyspace-ID) implementations
* :mod:`shardkey.keyrange`  -- shard key-range parsing and keyspace-ID routing
* :mod:`shardkey.sources`   -- value sampling from files or a live MySQL/VTGate DSN
* :mod:`shardkey.analysis`  -- distribution, skew and cross-shard risk metrics
* :mod:`shardkey.render`    -- human / JSON / markdown reporting
* :mod:`shardkey.cli`       -- argparse front end
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
