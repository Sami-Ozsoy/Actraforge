"""Exercise canonical serialization injectivity and round trips with strict JSON types."""

from itertools import combinations
from typing import cast
from unicodedata import is_normalized

from hypothesis import given
from hypothesis import strategies as st

from actraforge.domain import (
    CanonicalObject,
    CanonicalValue,
    canonical_bytes,
    canonical_object,
    canonical_text,
    parse_json_text,
    to_canonical,
)
from actraforge.domain.canonical import (
    HashKind,
    canonical_hash,
)

STRINGS = st.text(st.characters(codec="utf-8"), max_size=20).filter(
    lambda value: is_normalized("NFC", value)
)
VALUES: st.SearchStrategy[object] = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-(2**53 - 1), max_value=2**53 - 1),
        STRINGS,
    ),
    lambda leaves: st.one_of(
        st.lists(leaves, max_size=4),
        st.dictionaries(STRINGS, leaves, max_size=4),
    ),
    max_leaves=12,
)


def _equal(left: CanonicalValue, right: CanonicalValue) -> bool:
    if type(left) is not type(right):
        return False
    if type(left) is bool:
        return left is right
    if isinstance(left, CanonicalObject) and isinstance(right, CanonicalObject):
        return left.keys() == right.keys() and all(
            _equal(value, right.get(key)) for key, value in left.items
        )
    if isinstance(left, tuple) and isinstance(right, tuple):
        return len(left) == len(right) and all(
            _equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _reverse_keys(value: object) -> object:
    if isinstance(value, dict):
        members = cast(dict[str, object], value)
        return {key: _reverse_keys(members[key]) for key in reversed(members)}
    if isinstance(value, list):
        return [_reverse_keys(item) for item in cast(list[object], value)]
    return value


@given(VALUES)
def test_v1_determinism_key_order_independence_and_type_strict_round_trip(raw: object) -> None:
    value = to_canonical(raw)
    serialized = canonical_bytes(value)
    assert serialized == canonical_bytes(to_canonical(_reverse_keys(raw)))
    assert serialized == canonical_text(value).encode("utf-8")
    assert _equal(parse_json_text(serialized.decode("utf-8")), value)


@given(VALUES, VALUES)
def test_v1_distinct_values_have_distinct_bytes(first: object, second: object) -> None:
    left, right = to_canonical(first), to_canonical(second)
    assert (canonical_bytes(left) == canonical_bytes(right)) is _equal(left, right)


@given(VALUES, st.sampled_from(tuple(combinations(HashKind, 2))))
def test_v1_hash_domain_separation(raw: object, kinds: tuple[HashKind, HashKind]) -> None:
    value = to_canonical(raw)
    assert canonical_hash(kinds[0], value) != canonical_hash(kinds[1], value)


def test_canonical_boolean_integer_and_null_absence_are_distinct() -> None:
    assert canonical_bytes(True) != canonical_bytes(1)
    assert canonical_bytes(canonical_object((("x", None),))) != canonical_bytes(
        canonical_object(())
    )
