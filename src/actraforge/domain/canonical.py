"""Canonical JSON values, state values, and domain-separated v1 hashes."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from json import JSONDecodeError, loads
from re import fullmatch
from typing import cast
from unicodedata import is_normalized

from .declared import _require_type, _RuleError

_MAX_INTEGER = (1 << 53) - 1


class CanonicalValueError(_RuleError):
    """Report a violation of the v1 value model."""


class HashKind(StrEnum):
    """Select a distinct v1 hash domain."""

    REQUEST_PAYLOAD = "request_payload"
    PAYLOAD_SCHEMA = "payload_schema"
    ACTION_DEFINITION = "action_definition"
    TARGET_PROFILE = "target_profile"
    ADMITTED_REQUEST = "admitted_request"
    TARGET_REQUEST = "target_request"
    EVIDENCE_CONTENT = "evidence_content"
    APPROVAL_SCOPE = "approval_scope"


class Unrepresentable(StrEnum):
    """Mark a state leaf that could not be represented by the v1 value model."""

    UNREPRESENTABLE = "UNREPRESENTABLE"


UNREPRESENTABLE = Unrepresentable.UNREPRESENTABLE
"""State leaf that must never contribute to a verified or hashed value."""


type CanonicalValue = bool | int | str | tuple[CanonicalValue, ...] | CanonicalObject | None
"""A value in the canonical JSON model."""

type StateValue = (
    bool
    | int
    | str
    | tuple[StateValue, ...]
    | CanonicalObject
    | StateObject
    | Unrepresentable
    | None
)
"""A canonical-shaped observation with optional unrepresentable leaves."""


def _check_string(value: str) -> None:
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise CanonicalValueError("AC-13", "lone surrogate in string")
    if not is_normalized("NFC", value):
        raise CanonicalValueError("AC-12", "string is outside NFC")


def _check_integer(value: int) -> None:
    if not -_MAX_INTEGER <= value <= _MAX_INTEGER:
        raise CanonicalValueError("AC-11", "integer is outside the v1 range")


def _validate_value(value: object, *, state: bool = False) -> None:
    if type(value) is str:
        _check_string(value)
    elif type(value) is int:
        _check_integer(value)
    elif type(value) is tuple:
        for item in cast(tuple[object, ...], value):
            _validate_value(item, state=state)
    elif (
        value is None
        or type(value) in (bool, CanonicalObject)
        or (state and (type(value) is StateObject or value is UNREPRESENTABLE))
    ):
        return
    else:
        raise TypeError("value is outside the declared canonical or state representation")


def _key_bytes(key: str) -> bytes:
    return key.encode("utf-16-be")


def _check_member[Value](pair: tuple[str, Value], seen: set[str]) -> tuple[str, Value]:
    _require_type(pair, tuple, "object member")
    if len(pair) != 2:
        raise CanonicalValueError("AC-13", "object member must have two elements")
    key, value = pair
    _require_type(key, str, "object key")
    _check_string(key)
    if key in seen:
        raise CanonicalValueError("AC-13", "duplicate object key")
    seen.add(key)
    return key, value


def _validate_items(items: tuple[tuple[str, StateValue], ...], *, state: bool = False) -> None:
    _require_type(items, tuple, "items")
    seen: set[str] = set()
    previous: bytes | None = None
    for pair in items:
        key, value = _check_member(pair, seen)
        sort_key = _key_bytes(key)
        if previous is not None and sort_key < previous:
            raise CanonicalValueError("AC-13", "object items must be in UTF-16 key order")
        _validate_value(value, state=state)
        previous = sort_key


@dataclass(frozen=True, slots=True)
class CanonicalObject:
    """An immutable object with unique members in UTF-16 key order."""

    items: tuple[tuple[str, CanonicalValue], ...]

    def __post_init__(self) -> None:
        """Validate the sorted representation; use canonical_object for unordered inputs."""
        _validate_items(self.items)

    def get(self, key: str) -> CanonicalValue:
        """Return the member or None; use membership to distinguish absent from null."""
        _require_type(key, str, "key")
        for member, value in self.items:
            if member == key:
                return value
        return None

    def keys(self) -> tuple[str, ...]:
        """Return the keys in UTF-16 order."""
        return tuple(key for key, _ in self.items)

    def __contains__(self, key: str) -> bool:
        """Test whether the object has the given key."""
        _require_type(key, str, "key")
        return any(member == key for member, _ in self.items)


@dataclass(frozen=True, slots=True)
class StateObject:
    """An immutable state object that can contain unrepresentable leaves."""

    items: tuple[tuple[str, StateValue], ...]

    def __post_init__(self) -> None:
        """Validate unique ordered keys and the state value representation."""
        _validate_items(self.items, state=True)


def canonical_object(pairs: Iterable[tuple[str, CanonicalValue]]) -> CanonicalObject:
    """Build a canonical object from pairs without discarding duplicate keys."""
    seen: set[str] = set()
    members = []
    for pair in pairs:
        key, value = _check_member(pair, seen)
        _validate_value(value)
        members.append((key, value))
    return CanonicalObject(tuple(sorted(members, key=lambda member: _key_bytes(member[0]))))


def _reject_float(_: str) -> None:
    raise CanonicalValueError("AC-10", "fractions and exponents are unsupported")


def _parse_integer(token: str) -> int:
    if len(token.removeprefix("-")) > 16:
        raise CanonicalValueError("AC-11", "integer is outside the v1 range")
    value = int(token)
    _check_integer(value)
    return value


def _reject_constant(_: str) -> None:
    raise CanonicalValueError("AC-13", "non-JSON number literal")


def _from_python(
    value: object, *, parsed: bool = False, ancestors: tuple[object, ...] = ()
) -> CanonicalValue:
    if value is None or type(value) is bool:
        return value
    if type(value) is int:
        _check_integer(value)
        return value
    if type(value) is str:
        _check_string(value)
        return value
    if type(value) is float:
        raise CanonicalValueError("AC-10", "floating-point numbers are unsupported")
    if type(value) in (list, tuple, dict):
        if any(value is ancestor for ancestor in ancestors):
            raise CanonicalValueError("AC-13", "cyclic JSON container")
        parents = () if parsed else (*ancestors, value)
        if type(value) is dict:
            return _from_pairs(
                cast(dict[object, object], value).items(), parsed=parsed, ancestors=parents
            )
        return tuple(
            _from_python(item, parsed=parsed, ancestors=parents)
            for item in cast(Iterable[object], value)
        )
    if parsed and type(value) is CanonicalObject:
        return value
    raise CanonicalValueError("AC-13", "value is outside the JSON model")


def _from_pairs(
    pairs: Iterable[tuple[object, object]], *, parsed: bool, ancestors: tuple[object, ...] = ()
) -> CanonicalObject:
    seen: set[str] = set()
    members = []
    for key, value in pairs:
        if type(key) is not str:
            raise CanonicalValueError("AC-13", "object key is not a string")
        _check_member((key, value), seen)
        members.append((key, _from_python(value, parsed=parsed, ancestors=ancestors)))
    return CanonicalObject(tuple(sorted(members, key=lambda member: _key_bytes(member[0]))))


def _parse_pairs(pairs: list[tuple[str, object]]) -> CanonicalObject:
    return _from_pairs(pairs, parsed=True)


def parse_json_text(text: str) -> CanonicalValue:
    """Parse JSON text while rejecting noncanonical types, strings, and duplicate keys."""
    _require_type(text, str, "text")
    try:
        value: object = loads(
            text,
            parse_float=_reject_float,
            parse_int=_parse_integer,
            parse_constant=_reject_constant,
            object_pairs_hook=_parse_pairs,
        )
    except JSONDecodeError as error:
        raise CanonicalValueError("AC-13", "malformed JSON") from error
    return _from_python(value, parsed=True)


def to_canonical(value: object) -> CanonicalValue:
    """Validate and freeze a value built from Python's JSON container and scalar types."""
    return _from_python(value)


def _string_text(value: str) -> str:
    _check_string(value)
    escapes = {
        '"': r"\"",
        "\\": r"\\",
        "\b": r"\b",
        "\t": r"\t",
        "\n": r"\n",
        "\f": r"\f",
        "\r": r"\r",
    }
    parts = ['"']
    for char in value:
        if char in escapes:
            parts.append(escapes[char])
        elif ord(char) < 0x20:
            parts.append(f"\\u{ord(char):04x}")
        else:
            parts.append(char)
    parts.append('"')
    return "".join(parts)


def canonical_text(value: CanonicalValue) -> str:
    """Write canonical JSON text exactly as specified by §6.1."""
    if value is None:
        return "null"
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        _check_integer(value)
        return str(value)
    if type(value) is str:
        return _string_text(value)
    if type(value) is tuple:
        return "[" + ",".join(canonical_text(item) for item in value) + "]"
    if type(value) is CanonicalObject:
        return (
            "{"
            + ",".join(_string_text(key) + ":" + canonical_text(item) for key, item in value.items)
            + "}"
        )
    raise TypeError("canonical serialization requires a CanonicalValue")


def canonical_bytes(value: CanonicalValue) -> bytes:
    """Return the UTF-8 bytes used by v1 hashes."""
    return canonical_text(value).encode("utf-8")


def canonical_hash(kind: HashKind, value: CanonicalValue) -> str:
    """Hash a canonical value in its v1 domain."""
    _require_type(kind, HashKind, "kind")
    wrapped = canonical_object((("kind", kind.value), ("value", value)))
    return "v1:sha256:" + sha256(canonical_bytes(wrapped)).hexdigest()


def is_v1_hash(value: str) -> bool:
    """Recognize a whole v1 SHA-256 hash with lowercase hex digits."""
    return type(value) is str and fullmatch(r"v1:sha256:[0-9a-f]{64}", value) is not None
