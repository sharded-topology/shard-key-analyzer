"""Shard key-range parsing, generation and keyspace-ID routing.

A Vitess shard is named after the half-open key range it serves: ``-80`` covers
every keyspace ID strictly below ``0x80``, ``80-`` covers everything from ``0x80``
upwards, and ``-`` is the single shard of an unsharded keyspace.  Comparison is
plain lexicographic byte comparison, exactly as ``key.KeyRangeContains`` does it,
which is why a *shorter* keyspace ID sorts before a longer one sharing its prefix.
"""

from __future__ import annotations

import base64
import binascii
import bisect
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "KeyRange",
    "ShardLayout",
    "ShardLayoutError",
    "parse_key_range",
    "parse_shard_list",
    "generate_shard_layout",
    "load_layout_from_vtctld_json",
    "looks_like_key_range_token",
]

_MAX_GENERATED_SHARDS = 65536

#: One shard name: whole-byte hex bounds either side of a single ``-``.  Both
#: bounds may be empty, so the bare ``-`` of an unsharded keyspace matches.
#: Requiring *pairs* of hex digits is what keeps single-letter flags such as
#: ``-c`` and ``-f`` out -- they are odd-length and cannot be Vitess key ranges,
#: which are always whole bytes.
_KEY_RANGE_ELEMENT = re.compile(r"^(?:[0-9a-fA-F]{2})*-(?:[0-9a-fA-F]{2})*$")


def looks_like_key_range_token(token: str) -> bool:
    """True when *token* is a Vitess key range or key-range list.

    Used by the CLI to stop ``argparse`` mistaking a leading-``-`` shard list such
    as ``-80,80-`` for an option.  Matches ``-``, ``-80``, ``80-``, ``40-c0`` and
    comma/space separated lists of those; deliberately rejects anything with an
    odd number of hex digits in a bound (``-c``) or a non-hex character
    (``--shard-list``, ``--nope``), so real flags are never swallowed.
    """
    if not token or "-" not in token:
        return False
    parts = [part for part in token.replace(",", " ").split() if part]
    if not parts:
        return False
    return all(_KEY_RANGE_ELEMENT.match(part) for part in parts)


class ShardLayoutError(ValueError):
    """Raised when a shard layout is malformed, overlapping or incomplete."""


def _decode_hex(text: str, label: str) -> bytes:
    if text == "":
        return b""
    if len(text) % 2 != 0:
        raise ShardLayoutError(
            f"{label} boundary {text!r} has an odd number of hex digits; "
            "Vitess key ranges are whole bytes (use '80', not '8')"
        )
    try:
        return binascii.unhexlify(text)
    except binascii.Error as exc:
        raise ShardLayoutError(f"{label} boundary {text!r} is not valid hex") from exc


@dataclass(frozen=True, order=True)
class KeyRange:
    """A half-open ``[start, end)`` keyspace-ID range owned by one shard."""

    start: bytes = b""
    end: bytes = b""

    def __post_init__(self) -> None:
        if self.end and self.start and self.start >= self.end:
            raise ShardLayoutError(
                f"key range {self.name} is empty or inverted (start >= end)"
            )

    @property
    def name(self) -> str:
        """The canonical Vitess shard name, e.g. ``-80`` or ``40-80``."""
        return f"{self.start.hex()}-{self.end.hex()}"

    def contains(self, keyspace_id: bytes) -> bool:
        """True when *keyspace_id* falls inside this range."""
        if self.start and keyspace_id < self.start:
            return False
        return not (self.end and keyspace_id >= self.end)

    def width(self) -> float:
        """Fraction of the whole keyspace this range covers, in ``[0, 1]``."""
        return _boundary_fraction(self.end, 1.0) - _boundary_fraction(self.start, 0.0)


def _boundary_fraction(boundary: bytes, default: float) -> float:
    """Interpret a key-range boundary as a fraction of the full keyspace."""
    if not boundary:
        return default
    # Only the leading 8 bytes can meaningfully move the fraction at float precision.
    head = boundary[:8].ljust(8, b"\x00")
    return int.from_bytes(head, "big") / float(1 << 64)


def parse_key_range(text: str) -> KeyRange:
    """Parse a single shard name such as ``-80``, ``40-80``, ``80-`` or ``-``."""
    cleaned = text.strip().lower()
    if not cleaned:
        raise ShardLayoutError("empty shard name")
    if cleaned in {"-", "0"}:
        return KeyRange()
    if "-" not in cleaned:
        raise ShardLayoutError(
            f"shard name {text!r} is not a key range; expected something like '-80' or '80-c0'"
        )
    start_text, _, end_text = cleaned.partition("-")
    if "-" in end_text:
        raise ShardLayoutError(f"shard name {text!r} contains more than one '-' separator")
    return KeyRange(_decode_hex(start_text, "start"), _decode_hex(end_text, "end"))


@dataclass(frozen=True)
class ShardLayout:
    """An ordered, validated set of shards covering the whole keyspace."""

    shards: tuple[KeyRange, ...]
    keyspace: str | None = None

    def __post_init__(self) -> None:
        if not self.shards:
            raise ShardLayoutError("a shard layout needs at least one shard")
        object.__setattr__(
            self, "shards", tuple(sorted(self.shards, key=lambda kr: kr.start))
        )
        self._validate()
        object.__setattr__(self, "_starts", [kr.start for kr in self.shards])

    def _validate(self) -> None:
        first = self.shards[0]
        if first.start:
            raise ShardLayoutError(
                f"shard layout does not cover the bottom of the keyspace "
                f"(lowest shard is {first.name})"
            )
        for left, right in zip(self.shards, self.shards[1:], strict=False):
            if not left.end:
                raise ShardLayoutError(
                    f"shard {left.name} is open-ended but is followed by {right.name}"
                )
            if left.end != right.start:
                raise ShardLayoutError(
                    f"shards {left.name} and {right.name} are not contiguous "
                    f"({left.end.hex() or '<start>'} != {right.start.hex() or '<start>'})"
                )
        if self.shards[-1].end:
            raise ShardLayoutError(
                f"shard layout does not cover the top of the keyspace "
                f"(highest shard is {self.shards[-1].name})"
            )

    def __len__(self) -> int:
        return len(self.shards)

    def __iter__(self):
        return iter(self.shards)

    @property
    def names(self) -> list[str]:
        """Shard names in key-range order."""
        return [kr.name for kr in self.shards]

    def index_for(self, keyspace_id: bytes) -> int:
        """Return the index of the shard owning *keyspace_id*.

        Uses a binary search over shard start boundaries, so routing a large sample
        costs ``O(n log s)`` rather than ``O(n * s)``.
        """
        starts: list[bytes] = self._starts  # type: ignore[attr-defined]
        return max(0, bisect.bisect_right(starts, keyspace_id) - 1)

    def shard_for(self, keyspace_id: bytes) -> KeyRange:
        """Return the :class:`KeyRange` owning *keyspace_id*."""
        return self.shards[self.index_for(keyspace_id)]

    def expected_share(self) -> list[float]:
        """Per-shard fraction of the keyspace, i.e. the ideal load distribution."""
        return [kr.width() for kr in self.shards]

    def describe(self) -> str:
        """Compact one-line description, e.g. ``4 shards: -40, 40-80, 80-c0, c0-``."""
        return f"{len(self)} shards: {', '.join(self.names)}"


def parse_shard_list(text: str, keyspace: str | None = None) -> ShardLayout:
    """Parse a comma or whitespace separated shard list like ``-80,80-``."""
    parts = [part for part in text.replace(",", " ").split() if part]
    if not parts:
        raise ShardLayoutError("no shards found in shard list")
    return ShardLayout(tuple(parse_key_range(part) for part in parts), keyspace=keyspace)


def generate_shard_layout(count: int, keyspace: str | None = None) -> ShardLayout:
    """Generate an even *count*-way layout, mirroring ``vtctldclient GenerateShardRanges``.

    Boundaries are cut in the 64-bit keyspace and trailing zero bytes are trimmed,
    so ``2`` yields ``-80, 80-`` and ``4`` yields ``-40, 40-80, 80-c0, c0-``.
    Powers of two give byte-aligned boundaries; other counts still work but produce
    longer, less readable hex boundaries.
    """
    if count < 1:
        raise ShardLayoutError("shard count must be at least 1")
    if count > _MAX_GENERATED_SHARDS:
        raise ShardLayoutError(f"shard count must not exceed {_MAX_GENERATED_SHARDS}")
    if count == 1:
        return ShardLayout((KeyRange(),), keyspace=keyspace)

    span = 1 << 64
    boundaries: list[bytes] = [b""]
    for index in range(1, count):
        raw = (index * span // count).to_bytes(8, "big").rstrip(b"\x00")
        boundaries.append(raw or b"\x00")
    boundaries.append(b"")

    shards = tuple(
        KeyRange(boundaries[i], boundaries[i + 1]) for i in range(count)
    )
    return ShardLayout(shards, keyspace=keyspace)


def _decode_boundary(raw: Any, label: str) -> bytes:
    """Decode a protobuf-JSON key-range boundary (base64) or a hex string."""
    if raw in (None, "", b""):
        return b""
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, list):
        return bytes(raw)
    if not isinstance(raw, str):
        raise ShardLayoutError(f"unsupported {label} boundary type {type(raw).__name__}")
    try:
        return base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return _decode_hex(raw.lower(), label)


def _iter_shard_entries(document: Any) -> Iterable[tuple[str | None, Any]]:
    """Yield ``(name, entry)`` pairs from the several shapes vtctldclient emits."""
    if isinstance(document, dict):
        if "shards" in document and isinstance(document["shards"], dict):
            yield from document["shards"].items()
            return
        if "shards" in document and isinstance(document["shards"], list):
            for entry in document["shards"]:
                yield (entry.get("name") if isinstance(entry, dict) else None), entry
            return
        # A bare mapping of shard-name -> shard object.
        yield from document.items()
        return
    if isinstance(document, list):
        for entry in document:
            yield (entry.get("name") if isinstance(entry, dict) else None), entry
        return
    raise ShardLayoutError("vtctldclient JSON must be an object or an array")


def _extract_key_range(name: str | None, entry: Any) -> KeyRange:
    node = entry
    if isinstance(node, dict) and "shard" in node and isinstance(node["shard"], dict):
        node = node["shard"]
    if isinstance(node, dict):
        key_range = node.get("key_range") or node.get("keyRange")
        if isinstance(key_range, dict):
            return KeyRange(
                _decode_boundary(key_range.get("start"), "start"),
                _decode_boundary(key_range.get("end"), "end"),
            )
        if key_range in (None, {}) and name:
            # An unsharded keyspace serialises the full-range shard "0" with no key_range.
            return parse_key_range(name)
    if name:
        return parse_key_range(name)
    raise ShardLayoutError(f"cannot determine a key range from entry {entry!r}")


def load_layout_from_vtctld_json(source: str | Path | Sequence[str]) -> ShardLayout:
    """Build a layout from a ``vtctldclient ... --json`` dump.

    Accepts the output of ``FindAllShardsInKeyspace`` (``{"shards": {...}}``), a
    bare ``{"-80": {...}}`` mapping, or a JSON array of shard objects.  Key-range
    boundaries are read from the protobuf-JSON ``key_range`` field (base64-encoded
    bytes) and fall back to the shard *name* when the field is absent, which is how
    a full-range shard is serialised.
    """
    if isinstance(source, (str, Path)) and Path(source).exists():
        text = Path(source).read_text(encoding="utf-8")
    elif isinstance(source, (str, Path)):
        text = str(source)
    else:
        text = "".join(source)

    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ShardLayoutError(f"invalid JSON in vtctldclient dump: {exc}") from exc

    keyspace = document.get("keyspace") if isinstance(document, dict) else None
    ranges: list[KeyRange] = []
    for name, entry in _iter_shard_entries(document):
        if name in {"keyspace", "name"} and not isinstance(entry, (dict, list)):
            continue
        ranges.append(_extract_key_range(name, entry))
    if not ranges:
        raise ShardLayoutError("no shards found in vtctldclient dump")
    return ShardLayout(tuple(ranges), keyspace=keyspace if isinstance(keyspace, str) else None)
