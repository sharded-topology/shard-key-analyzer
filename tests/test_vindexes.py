"""Tests for the vindex implementations."""

from __future__ import annotations

import struct

import pytest

from shardkey.vindexes import (
    VINDEX_TYPES,
    BinaryVindex,
    HashVindex,
    NullVindex,
    NumericVindex,
    ReverseBitsVindex,
    ScatterVindex,
    UnicodeLooseMD5Vindex,
    VindexError,
    XXHashVindex,
    get_vindex,
    vhash,
    vunhash,
)

# Keyspace IDs published in the Vitess documentation for the `hash` vindex.
VITESS_HASH_VECTORS = {
    1: "166b40b44aba4bd6",
    2: "06e7ea22ce92708f",
    3: "4eb190c9a2fa169c",
    4: "d2fd8867d50d2dfe",
    5: "70bb023c810ca87a",
    6: "f098480ac4c4be71",
}


@pytest.mark.parametrize("value,expected", sorted(VITESS_HASH_VECTORS.items()))
def test_hash_matches_documented_vitess_keyspace_ids(value: int, expected: str) -> None:
    assert vhash(value).hex() == expected


def test_hash_vindex_map_matches_vhash() -> None:
    vindex = HashVindex()
    assert vindex.map(1) == vhash(1)
    assert vindex.map("1") == vhash(1)


def test_hash_roundtrips_through_vunhash() -> None:
    for value in (0, 1, 42, 2**63, 2**64 - 1):
        assert vunhash(vhash(value)) == value


def test_vunhash_rejects_wrong_length() -> None:
    with pytest.raises(VindexError):
        vunhash(b"\x00" * 7)


def test_hash_rejects_non_integers() -> None:
    with pytest.raises(VindexError):
        HashVindex().map("acme-global")


def test_hash_rejects_overflow() -> None:
    with pytest.raises(VindexError):
        vhash(2**64)


def test_negative_integers_wrap_to_twos_complement() -> None:
    assert HashVindex().map(-1) == vhash(2**64 - 1)


def test_booleans_are_rejected() -> None:
    with pytest.raises(VindexError):
        HashVindex().map(True)


def test_xxhash_is_little_endian_xxh64_of_the_value_bytes() -> None:
    import xxhash as _xxhash

    mapped = XXHashVindex().map(1)
    assert mapped == struct.pack("<Q", _xxhash.xxh64_intdigest(b"1"))
    assert mapped.hex() == "d46405367612b4b7"


def test_xxhash_hashes_string_representation_like_sqltypes() -> None:
    assert XXHashVindex().map(1) == XXHashVindex().map("1")
    assert XXHashVindex().map("acme") == XXHashVindex().map(b"acme")


def test_numeric_is_identity_big_endian() -> None:
    assert NumericVindex().map(1) == b"\x00" * 7 + b"\x01"
    assert NumericVindex().map(256).hex() == "0000000000000100"


def test_binary_uses_raw_bytes() -> None:
    assert BinaryVindex().map("ab") == b"ab"
    with pytest.raises(VindexError):
        BinaryVindex().map("")


def test_reverse_bits_reverses_the_uint64() -> None:
    # 1 == ...0001 -> 1000... == 0x8000000000000000
    assert ReverseBitsVindex().map(1).hex() == "8000000000000000"
    assert ReverseBitsVindex().map(2).hex() == "4000000000000000"
    assert ReverseBitsVindex().map(0).hex() == "0000000000000000"


def test_reverse_bits_spreads_monotonic_ids() -> None:
    mapped = [ReverseBitsVindex().map(v)[0] for v in range(1, 9)]
    assert len(set(mapped)) > 4, "consecutive IDs must not share a leading byte"


def test_unicode_loose_md5_is_case_and_accent_insensitive() -> None:
    vindex = UnicodeLooseMD5Vindex()
    assert vindex.map("Müller") == vindex.map("muller")
    assert vindex.map("ABC") == vindex.map("abc")
    assert vindex.map("abc") != vindex.map("abd")
    assert len(vindex.map("abc")) == 16


def test_null_vindex_always_returns_the_same_keyspace_id() -> None:
    vindex = NullVindex()
    assert vindex.map("anything") == vindex.map(12345) == b"\x00"


def test_scatter_vindex_refuses_to_map() -> None:
    vindex = ScatterVindex(name="consistent_lookup_unique")
    assert vindex.scatters is True
    with pytest.raises(VindexError, match="lookup table"):
        vindex.map(1)


def test_get_vindex_returns_registered_types() -> None:
    assert get_vindex("hash").name == "hash"
    assert get_vindex("xxhash").name == "xxhash"


def test_get_vindex_rejects_unknown_names() -> None:
    with pytest.raises(VindexError, match="unknown vindex type"):
        get_vindex("murmur3")


@pytest.mark.parametrize("name", sorted(VINDEX_TYPES))
def test_every_registered_vindex_documents_its_algorithm(name: str) -> None:
    vindex = VINDEX_TYPES[name]
    assert vindex.algorithm
    assert vindex.name == name


def test_hash_distribution_is_uniform_over_the_leading_byte() -> None:
    buckets = [0] * 4
    for value in range(1, 20_001):
        buckets[vhash(value)[0] >> 6] += 1
    assert max(buckets) / (sum(buckets) / 4) < 1.1
