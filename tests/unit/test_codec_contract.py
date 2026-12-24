"""ADR 0007 §4 codec representations preserve domain and JSON distinctions."""

from dataclasses import dataclass

import pytest

from actraforge.domain import (
    MISSING,
    UNREPRESENTABLE,
    CanonicalValueError,
    EvidenceAssertion,
    GoalVerification,
    Principal,
    PrincipalKind,
    StateObject,
    canonical_object,
)
from actraforge.infrastructure import codec


def test_primitive_enum_and_collection_encodings_are_distinct() -> None:
    values: tuple[object, ...] = (
        True,
        1,
        "APPLIED",
        EvidenceAssertion.APPLIED,
        UNREPRESENTABLE,
        UNREPRESENTABLE.value,
        MISSING,
        MISSING.value,
        None,
        (),
        frozenset(),
        (1, True),
        (True, 1),
        canonical_object(()),
        StateObject(()),
    )
    assert len({codec.dumps(value) for value in values}) == len(values)
    for value in values:
        decoded = codec.loads(codec.dumps(value))
        assert type(decoded) is type(value)
        assert decoded == value


def test_sets_have_deterministic_encoding() -> None:
    values = (GoalVerification.VERIFIED, GoalVerification.NOT_CHECKED)
    assert codec.dumps(frozenset(values)) == codec.dumps(frozenset(reversed(values)))


def test_canonical_objects_can_use_codec_tag_names_and_null_characters() -> None:
    value = canonical_object((("enum", ("value",)), ("type", "Principal"), ("\x00", "\x00")))
    assert codec.loads(codec.dumps(value)) == value
    assert codec.decode_payload(codec.encode_payload(value)) == value


@pytest.mark.parametrize(
    "value",
    [
        {"type": "Unregistered", "fields": {}},
        {"type": "Principal", "fields": {"kind": "AGENT"}},
        {"enum": "EvidenceAssertion", "member": "Unregistered"},
        {"enum": "EvidenceAssertion", "member": "APPLIED", "extra": None},
        {"frozenset": ["same", "same"]},
        {"plain": []},
        1.0,
    ],
)
def test_malformed_or_unregistered_codec_data_is_rejected(value: object) -> None:
    with pytest.raises(codec.CodecError, match="Invalid codec JSON"):
        codec.decode(value)


@pytest.mark.parametrize(
    ("field", "change", "cause"),
    [
        ("kind", {"kind": "AGENT"}, TypeError),
        ("subject", {}, ValueError),
        ("subject", {"subject": "subject", "extra": None}, ValueError),
    ],
    ids=["wrong-enum-type", "missing-field", "unknown-field"],
)
def test_malformed_record_fields_are_wrapped(
    field: str, change: dict[str, object], cause: type[Exception]
) -> None:
    fields = {
        "kind": codec.encode(PrincipalKind.AGENT),
        "id": "agent",
        "tenant": "tenant",
        "subject": "subject",
        "acting_for": None,
    }
    del fields[field]
    with pytest.raises(codec.CodecError) as exc:
        codec.decode({"type": "Principal", "fields": fields | change})
    assert isinstance(exc.value.__cause__, cause)


def test_decode_wraps_excessive_nesting() -> None:
    value: object = None
    for _ in range(10_000):
        value = [value]
    with pytest.raises(codec.CodecError) as exc:
        codec.decode(value)
    assert isinstance(exc.value.__cause__, RecursionError)


def test_decode_wraps_noncanonical_constructor_values() -> None:
    with pytest.raises(codec.CodecError) as exc:
        codec.decode({"type": "CanonicalObject", "fields": {"items": [["key", 1], ["key", 2]]}})
    assert isinstance(exc.value.__cause__, CanonicalValueError)


def test_text_decoders_wrap_malformed_json() -> None:
    with pytest.raises(codec.CodecError) as exc:
        codec.loads("[")
    assert isinstance(exc.value.__cause__, ValueError)
    with pytest.raises(codec.CodecError) as exc:
        codec.decode_payload('{"key":1,"key":2}')
    assert isinstance(exc.value.__cause__, CanonicalValueError)


def test_expected_root_type_prevents_misreading_persisted_data() -> None:
    value = codec.encode(Principal(PrincipalKind.AGENT, "agent", "tenant", "subject", None))
    with pytest.raises(codec.CodecError, match="Expected codec value of type EvidenceAssertion"):
        codec.decode(value, EvidenceAssertion)


def test_arbitrary_dataclasses_are_outside_the_codec() -> None:
    @dataclass(frozen=True)
    class Unregistered:
        value: str

    with pytest.raises(TypeError, match="Unsupported codec type: Unregistered"):
        codec.encode(Unregistered("value"))
