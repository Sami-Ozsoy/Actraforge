"""Tenant-bound principals and their canonical encoding."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .canonical import CanonicalValue, canonical_object
from .declared import _require_optional_type, _require_type


class PrincipalKind(StrEnum):
    """Identify the role of a principal in the identity model."""

    AGENT = "AGENT"
    USER = "USER"
    SERVICE = "SERVICE"
    OPERATOR = "OPERATOR"


class PrincipalError(ValueError):
    """Report an invalid identity or delegation under ADR 0003."""

    rule = "ADR-0003"

    def __str__(self) -> str:
        return ": ".join((self.rule, *map(str, self.args)))


@dataclass(frozen=True, slots=True)
class Principal:
    """A principal with one tenant and an optional same-tenant delegation."""

    kind: PrincipalKind
    id: str
    tenant: str
    subject: str
    acting_for: Principal | None

    def __post_init__(self) -> None:
        """Validate identity fields and extend the delegation chain without cycles."""
        _require_type(self.kind, PrincipalKind, "kind")
        _require_type(self.id, str, "id")
        _require_type(self.tenant, str, "tenant")
        _require_type(self.subject, str, "subject")
        _require_optional_type(self.acting_for, Principal, "acting_for")
        if not (self.id and self.tenant and self.subject):
            raise PrincipalError("id, tenant and subject must be non-empty")
        if self.acting_for is not None and (
            self.acting_for.tenant != self.tenant
            or self.acting_for.kind not in (PrincipalKind.USER, PrincipalKind.AGENT)
        ):
            raise PrincipalError("delegation requires a user or agent in the same tenant")
        identity = (self.kind, self.id, self.tenant)
        delegate = self.acting_for
        while delegate is not None:
            if (delegate.kind, delegate.id, delegate.tenant) == identity:
                raise PrincipalError("delegation chain must not repeat a principal identity")
            delegate = delegate.acting_for


def encode_principal(principal: Principal) -> CanonicalValue:
    """Encode a principal and its full delegation chain under §6.3."""
    _require_type(principal, Principal, "principal")
    members: list[tuple[str, CanonicalValue]] = [
        ("kind", principal.kind.name),
        ("id", principal.id),
        ("tenant", principal.tenant),
        ("subject", principal.subject),
    ]
    if principal.acting_for is not None:
        members.append(("acting_for", encode_principal(principal.acting_for)))
    return canonical_object(members)
