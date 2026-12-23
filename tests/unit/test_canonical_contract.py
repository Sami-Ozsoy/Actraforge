"""Validate the canonical codec against the published golden and rejection vectors."""

import re
from pathlib import Path
from typing import cast

import pytest

from actraforge.domain import (
    UNREPRESENTABLE,
    ActionKind,
    CanonicalObject,
    CanonicalValue,
    CanonicalValueError,
    Principal,
    PrincipalError,
    PrincipalKind,
    StateObject,
    canonical_bytes,
    canonical_object,
    canonical_text,
    parse_json_text,
    to_canonical,
)
from actraforge.domain.canonical import (
    HashKind,
    canonical_hash,
    is_v1_hash,
)
from actraforge.domain.principal import (
    encode_principal,
)

PATH = Path(__file__).resolve().parents[2] / "docs/contracts/ACTION_CONTRACT.md"


def test_ac10_to_ac13_and_v1_golden_vectors() -> None:
    source = PATH.read_text(encoding="utf-8")
    golden = re.findall(r"^\| (GV-[1-7]) \| `([^`]+)` \| `([^`]+)` \| `([^`]+)` \|", source, re.M)
    assert [name for name, *_ in golden] == [f"GV-{number}" for number in range(1, 8)]
    for name, raw, expected, digest in golden:
        value = parse_json_text(raw)
        wrapped = canonical_object((("kind", "request_payload"), ("value", value)))
        assert canonical_bytes(wrapped) == expected.encode("utf-8"), name
        assert canonical_hash(HashKind.REQUEST_PAYLOAD, value) == digest, name
    rejected = re.findall(r"^\| (RV-[1-7]) \| `([^`]+)`[^|]*\| (AC-1[0-3]) \|", source, re.M)
    assert [name for name, *_ in rejected] == [f"RV-{number}" for number in range(1, 8)]
    for name, raw, rule in rejected:
        with pytest.raises(CanonicalValueError) as caught:
            parse_json_text(raw)
        assert caught.value.rule == rule, name
        assert rule in str(caught.value)


@pytest.mark.parametrize(
    ("raw", "rule"),
    [
        ("NaN", "AC-13"),
        ("Infinity", "AC-13"),
        ("-Infinity", "AC-13"),
        ("-0.0", "AC-10"),
        ("[1,]", "AC-13"),
        ('{"\\ud800":0}', "AC-13"),
        ('{"e\\u0301":0}', "AC-12"),
        ("9" * 5000, "AC-11"),
        ('{"a":1,"\\u0061":2}', "AC-13"),
    ],
)
def test_v1_parser_rejects_non_json_and_disallowed_tokens(raw: str, rule: str) -> None:
    with pytest.raises(CanonicalValueError) as caught:
        parse_json_text(raw)
    assert caught.value.rule == rule


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        ({"a": [1.0]}, "AC-10"),
        (2**53, "AC-11"),
        ({"e\u0301": None}, "AC-12"),
        ({"a": "\udfff"}, "AC-13"),
        ({1: "one"}, "AC-13"),
        (b"bytes", "AC-13"),
        (ActionKind.STATE, "AC-13"),
    ],
)
def test_ac10_to_ac13_python_boundary(value: object, rule: str) -> None:
    with pytest.raises(CanonicalValueError) as caught:
        to_canonical(value)
    assert caught.value.rule == rule


def test_v1_escapes_order_null_and_negative_zero() -> None:
    value = parse_json_text('{"s":"\\b\\t\\n\\f\\r\\u001b\\u0000\\\\\\"/🌿","a":[null,-0,true,1]}')
    assert (
        canonical_text(value)
        == '{"a":[null,0,true,1],"s":"\\b\\t\\n\\f\\r\\u001b\\u0000\\\\\\"/🌿"}'
    )
    obj = canonical_object((("z", 1), ("a", None)))
    assert obj.keys() == ("a", "z")
    assert "a" in obj
    assert "missing" not in obj
    assert obj.get("a") is obj.get("missing") is None
    with pytest.raises(CanonicalValueError, match="AC-13"):
        canonical_object((("a", True), ("a", 1)))
    with pytest.raises(CanonicalValueError, match="AC-13"):
        CanonicalObject((("z", 0), ("a", 0)))


def test_e6_state_markers_and_state_objects_are_never_hashed() -> None:
    for value in (
        UNREPRESENTABLE,
        (0, (UNREPRESENTABLE,)),
        StateObject((("a", UNREPRESENTABLE),)),
        StateObject((("a", 1),)),
    ):
        invalid = cast(CanonicalValue, value)
        with pytest.raises(TypeError):
            canonical_bytes(invalid)
        with pytest.raises(TypeError):
            canonical_hash(HashKind.EVIDENCE_CONTENT, invalid)


def test_ac20_validates_whole_versioned_hash() -> None:
    valid = "v1:sha256:" + "a0" * 32
    assert is_v1_hash(valid)
    for value in (
        valid + "\n",
        valid[:-1],
        valid + "0",
        valid.upper(),
        "v2" + valid[2:],
        valid[:-1] + "A",
    ):
        assert not is_v1_hash(value)
    with pytest.raises(TypeError):
        canonical_hash(cast(HashKind, "request_payload"), 1)


def test_adr0003_sv4_principal_encoding_and_delegation() -> None:
    source = PATH.read_text(encoding="utf-8")
    section = source.split("**SV-4**", 1)[1]
    expected = re.search(r"`(\{\"acting_for\".*\})`", section)
    assert expected is not None
    user = Principal(PrincipalKind.USER, "u-1", "t-1", "alice", None)
    agent = Principal(PrincipalKind.AGENT, "agent-7", "t-1", "svc-agent-7", user)
    assert canonical_text(encode_principal(agent)) == expected[1]
    other = Principal(PrincipalKind.USER, "u-1", "t-2", "alice", None)
    for forbidden in (
        other,
        Principal(PrincipalKind.SERVICE, "svc", "t-1", "service", None),
        Principal(PrincipalKind.OPERATOR, "op", "t-1", "operator", None),
    ):
        with pytest.raises(PrincipalError, match="ADR-0003") as caught:
            Principal(PrincipalKind.AGENT, "agent-7", "t-1", "svc-agent-7", forbidden)
        assert caught.value.rule == "ADR-0003"
    with pytest.raises(PrincipalError, match="ADR-0003"):
        Principal(PrincipalKind.USER, "", "t-1", "alice", None)
    with pytest.raises(TypeError):
        Principal(cast(PrincipalKind, "USER"), "u-1", "t-1", "alice", None)


def test_adr0003_rejects_self_delegation() -> None:
    agent = Principal(PrincipalKind.AGENT, "agent-7", "t-1", "svc-agent-7", None)
    with pytest.raises(PrincipalError, match="ADR-0003"):
        Principal(PrincipalKind.AGENT, "agent-7", "t-1", "svc-agent-7", agent)


def test_adr0003_rejects_an_identity_repeated_deeper_in_the_chain() -> None:
    agent = Principal(PrincipalKind.AGENT, "agent-7", "t-1", "svc-agent-7", None)
    user = Principal(PrincipalKind.USER, "u-1", "t-1", "alice", agent)
    with pytest.raises(PrincipalError, match="ADR-0003"):
        Principal(PrincipalKind.AGENT, "agent-7", "t-1", "new-subject", user)


def test_ac13_python_boundary_rejects_cycles_and_accepts_shared_values() -> None:
    obj: dict[str, object] = {}
    array = [obj]
    obj["cycle"] = array
    with pytest.raises(CanonicalValueError, match="AC-13"):
        to_canonical(obj)
    assert canonical_text(to_canonical([{}, {}])) == "[{},{}]"
    shared = {"a": True}
    assert canonical_text(to_canonical([shared, shared])) == '[{"a":true},{"a":true}]'
