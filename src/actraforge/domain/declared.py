"""Declared action and target axes shared by the domain contracts."""

from enum import StrEnum


class ActionKind(StrEnum):
    """Distinguish a target state from an effect caused by this action."""

    STATE = "STATE"
    EFFECT = "EFFECT"


class TargetCapability(StrEnum):
    """Assumptions declared about the behavior of a target."""

    OPERATION_KEY_DEDUP = "OPERATION_KEY_DEDUP"
    OPERATION_STATUS_QUERY = "OPERATION_STATUS_QUERY"
    DEFINITIVE_REJECTION = "DEFINITIVE_REJECTION"
    TARGET_CANCELLATION = "TARGET_CANCELLATION"
    COMMAND_EXPIRY = "COMMAND_EXPIRY"
    STATE_READ = "STATE_READ"
    EFFECT_EVENTS = "EFFECT_EVENTS"
    FENCING_ENFORCED = "FENCING_ENFORCED"


class EvidenceKind(StrEnum):
    """Select the evidence channels and assertions allowed for a signal."""

    TARGET_RESPONSE = "TARGET_RESPONSE"
    DELIVERY_SIGNAL = "DELIVERY_SIGNAL"
    OPERATION_STATUS = "OPERATION_STATUS"
    EFFECT_EVENT = "EFFECT_EVENT"
    STATE_READ = "STATE_READ"


def _require_type(value: object, expected: type[object], field: str) -> None:
    if type(value) is not expected:
        raise TypeError(f"{field} must be exactly {expected}")


def _require_optional_type(value: object, expected: type[object], field: str) -> None:
    if value is not None:
        _require_type(value, expected, field)


def _require_collection(
    values: tuple[object, ...] | frozenset[object],
    container: type[tuple[object, ...]] | type[frozenset[object]],
    member: type[object],
    field: str,
) -> None:
    _require_type(values, container, field)
    for value in values:
        _require_type(value, member, f"{field} member")


class _RuleError(ValueError):
    def __init__(self, rule: str, detail: str = "") -> None:
        self.rule = rule
        self.detail = detail
        self.args = (rule, detail)

    def __str__(self) -> str:
        return f"{self.rule}: {self.detail}" if self.detail else self.rule
