"""Faithful re-implementations of the Vitess vindex functions.

A *vindex* maps a column value to a **keyspace ID** -- an opaque byte string that
VTGate compares against shard key ranges to decide which shard owns the row.  The
functions here reproduce the algorithms used by ``go/vt/vtgate/vindexes`` so that a
distribution simulated offline lines up with what a real cluster would do.

Two important modelling notes:

``Value.ToBytes()``
    Vitess keeps every column value as a byte string in ``sqltypes.Value``.  An
    ``INT64`` of ``1`` is therefore the two bytes ``b"1"`` -- *not* a packed
    integer -- for every vindex that hashes raw bytes (``xxhash``, ``binary``,
    ``unicode_loose_md5``).  Only the vindexes that explicitly parse an unsigned
    integer (``hash``, ``numeric``, ``reverse_bits``) see a real ``uint64``.

Non-functional vindexes
    ``null``, ``lookup*`` and ``consistent_lookup*`` do not compute a keyspace ID
    from the value alone.  They are modelled explicitly -- see
    :class:`ScatterVindex` and :class:`NullVindex` -- so the report can say
    "this key forces a scatter" instead of silently inventing a distribution.
"""

from __future__ import annotations

import hashlib
import struct
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass

import xxhash
from Crypto.Cipher import DES

__all__ = [
    "Vindex",
    "VindexError",
    "HashVindex",
    "XXHashVindex",
    "NumericVindex",
    "BinaryVindex",
    "ReverseBitsVindex",
    "UnicodeLooseMD5Vindex",
    "NullVindex",
    "ScatterVindex",
    "VINDEX_TYPES",
    "get_vindex",
    "vhash",
    "vunhash",
]

_UINT64_MAX = (1 << 64) - 1

# Vitess builds its cipher as 3DES with a 24-byte all-zero key.  EDE with a single
# repeated key collapses to plain DES, so a null-key single-DES block is bit-for-bit
# identical and avoids depending on 3DES being available in the backing library.
_DES = DES.new(b"\x00" * 8, DES.MODE_ECB)


class VindexError(ValueError):
    """Raised when a value cannot be mapped by the selected vindex."""


def vhash(value: int) -> bytes:
    """Return the Vitess ``hash`` vindex keyspace ID for an unsigned 64-bit *value*.

    Encrypts the big-endian encoding of *value* with null-key DES in ECB mode.
    Verified against the keyspace IDs published in the Vitess documentation:
    ``1 -> 166b40b44aba4bd6``, ``2 -> 06e7ea22ce92708f``, ``3 -> 4eb190c9a2fa169c``.
    """
    if not 0 <= value <= _UINT64_MAX:
        raise VindexError(f"value {value} does not fit in an unsigned 64-bit integer")
    return _DES.encrypt(struct.pack(">Q", value))


def vunhash(keyspace_id: bytes) -> int:
    """Invert :func:`vhash`, recovering the original unsigned 64-bit value.

    This is the direction in which Vitess's ``vunhash`` performs its byte
    reversal-and-decrypt dance; the forward ``vhash`` does *not* reverse.
    """
    if len(keyspace_id) != 8:
        raise VindexError("hash keyspace IDs are exactly 8 bytes")
    return struct.unpack(">Q", _DES.decrypt(keyspace_id))[0]


def _as_uint64(value: object) -> int:
    """Coerce a sampled value to an unsigned 64-bit integer, or raise."""
    if isinstance(value, bool):
        raise VindexError("boolean values are not valid integral shard keys")
    if isinstance(value, int):
        candidate = value
    else:
        text = value.decode() if isinstance(value, bytes) else str(value)
        try:
            candidate = int(text.strip())
        except ValueError as exc:
            raise VindexError(f"{text!r} is not an integer") from exc
    if candidate < 0:
        # Vitess reads signed integers as their two's-complement uint64.
        candidate &= _UINT64_MAX
    if candidate > _UINT64_MAX:
        raise VindexError(f"value {candidate} overflows uint64")
    return candidate


def _as_bytes(value: object) -> bytes:
    """Reproduce ``sqltypes.Value.ToBytes()`` for a sampled Python value."""
    if isinstance(value, bytes):
        return value
    if isinstance(value, bool):
        raise VindexError("boolean values are not valid shard keys")
    return str(value).encode("utf-8")


@dataclass(frozen=True)
class Vindex(ABC):
    """Base class for a vindex: a value-to-keyspace-ID function."""

    name: str
    unique: bool = True
    #: True when the vindex cannot compute a destination from the value alone.
    scatters: bool = False

    @abstractmethod
    def map(self, value: object) -> bytes:
        """Return the keyspace ID for *value*.

        Raises :class:`VindexError` when the value is not mappable by this vindex.
        """

    @property
    @abstractmethod
    def algorithm(self) -> str:
        """One-line description of the exact algorithm implemented."""


@dataclass(frozen=True)
class HashVindex(Vindex):
    """Vitess ``hash``: null-key DES-ECB over the big-endian uint64 value."""

    name: str = "hash"

    def map(self, value: object) -> bytes:
        return vhash(_as_uint64(value))

    @property
    def algorithm(self) -> str:
        return "DES-ECB(key=0x00*8) over big-endian uint64 (3DES with a null key collapses to DES)"


@dataclass(frozen=True)
class XXHashVindex(Vindex):
    """Vitess ``xxhash``: XXH64 of the value bytes, little-endian encoded."""

    name: str = "xxhash"

    def map(self, value: object) -> bytes:
        digest = xxhash.xxh64_intdigest(_as_bytes(value))
        return struct.pack("<Q", digest)

    @property
    def algorithm(self) -> str:
        return "XXH64(seed=0) of Value.ToBytes(), packed little-endian into 8 bytes"


@dataclass(frozen=True)
class NumericVindex(Vindex):
    """Vitess ``numeric``: the identity map, big-endian uint64."""

    name: str = "numeric"

    def map(self, value: object) -> bytes:
        return struct.pack(">Q", _as_uint64(value))

    @property
    def algorithm(self) -> str:
        return "identity: big-endian uint64 encoding of the value"


@dataclass(frozen=True)
class BinaryVindex(Vindex):
    """Vitess ``binary``: the raw value bytes used directly as the keyspace ID."""

    name: str = "binary"

    def map(self, value: object) -> bytes:
        raw = _as_bytes(value)
        if not raw:
            raise VindexError("the binary vindex cannot map an empty value")
        return raw

    @property
    def algorithm(self) -> str:
        return "identity: Value.ToBytes() used verbatim as the keyspace ID"


@dataclass(frozen=True)
class ReverseBitsVindex(Vindex):
    """Vitess ``reverse_bits``: bit-reversed uint64, big-endian encoded."""

    name: str = "reverse_bits"

    def map(self, value: object) -> bytes:
        number = _as_uint64(value)
        reversed_bits = int(format(number, "064b")[::-1], 2)
        return struct.pack(">Q", reversed_bits)

    @property
    def algorithm(self) -> str:
        return "bits.Reverse64(uint64) packed big-endian (monotonic IDs become uniform)"


@dataclass(frozen=True)
class UnicodeLooseMD5Vindex(Vindex):
    """Vitess ``unicode_loose_md5``: MD5 over a case/accent-insensitive sort key.

    Vitess derives the sort key from ``x/text/collate`` with the ``en`` locale in
    loose mode, which is not reproducible outside Go.  This implementation
    approximates it with NFKD decomposition, combining-mark removal and case
    folding before the MD5.  Values that differ only by case or accent therefore
    collide exactly as they do in Vitess, but the resulting **byte value** of the
    keyspace ID is *not* guaranteed to match a live cluster.  See the README.
    """

    name: str = "unicode_loose_md5"

    def map(self, value: object) -> bytes:
        text = _as_bytes(value).decode("utf-8", errors="replace")
        decomposed = unicodedata.normalize("NFKD", text)
        stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
        collated = unicodedata.normalize("NFKC", stripped.casefold())
        return hashlib.md5(collated.encode("utf-8")).digest()  # noqa: S324 - Vitess uses MD5

    @property
    def algorithm(self) -> str:
        return "MD5(NFKD + accent-strip + casefold(value)) -- approximates the Go collation sort key"


@dataclass(frozen=True)
class NullVindex(Vindex):
    """Vitess ``null``: every row maps to keyspace ID ``0x00``.

    Useful for unsharded reference tables; catastrophic as a shard key, because
    100% of rows land on whichever shard owns the bottom of the key range.
    """

    name: str = "null"

    def map(self, value: object) -> bytes:  # noqa: ARG002 - constant by definition
        return b"\x00"

    @property
    def algorithm(self) -> str:
        return "constant keyspace ID 0x00 -- all rows land on the first shard"


@dataclass(frozen=True)
class ScatterVindex(Vindex):
    """Model for lookup-style vindexes (``lookup_unique``, ``consistent_lookup``).

    These resolve a destination through a lookup table rather than from the value,
    so no keyspace ID can be computed offline.  :meth:`map` always raises; the
    analyser treats such a key as a guaranteed scatter-gather.
    """

    name: str = "consistent_lookup"
    scatters: bool = True

    def map(self, value: object) -> bytes:  # noqa: ARG002 - never maps a value
        raise VindexError(
            f"{self.name} resolves destinations through a lookup table; "
            "no keyspace ID can be derived from the value alone"
        )

    @property
    def algorithm(self) -> str:
        return "lookup-table indirection -- modelled as an unconditional scatter"


VINDEX_TYPES: dict[str, Vindex] = {
    "hash": HashVindex(),
    "xxhash": XXHashVindex(),
    "numeric": NumericVindex(),
    "binary": BinaryVindex(),
    "reverse_bits": ReverseBitsVindex(),
    "unicode_loose_md5": UnicodeLooseMD5Vindex(),
    "null": NullVindex(),
    "lookup_unique": ScatterVindex(name="lookup_unique"),
    "consistent_lookup": ScatterVindex(name="consistent_lookup"),
    "consistent_lookup_unique": ScatterVindex(name="consistent_lookup_unique"),
}


def get_vindex(name: str) -> Vindex:
    """Look up a vindex by its VSchema type name.

    Raises :class:`VindexError` with the list of supported names when unknown.
    """
    try:
        return VINDEX_TYPES[name]
    except KeyError as exc:
        supported = ", ".join(sorted(VINDEX_TYPES))
        raise VindexError(f"unknown vindex type {name!r}; supported: {supported}") from exc
