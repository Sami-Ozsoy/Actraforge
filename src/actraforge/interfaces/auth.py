"""Authenticate development bearer tokens and seed durable grants."""

import json
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from actraforge.domain import Principal, PrincipalKind
from actraforge.infrastructure.db import grant_device


@dataclass(frozen=True, slots=True)
class Grant:
    """Identify a principal's grant for one tenant and device."""

    tenant_id: str
    principal_id: str
    device_id: str


@dataclass(frozen=True, slots=True)
class AuthConfig:
    """Store token bindings and grant seeds."""

    tokens: tuple[tuple[bytes, Principal], ...] = field(repr=False)
    grants: tuple[Grant, ...]

    def authenticate(self, authorization: str | None) -> Principal | None:
        """Compare a supplied bearer token against every configured token."""
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        candidate = token.encode("utf-8")
        matched = None
        for configured, principal in self.tokens:
            if secrets.compare_digest(candidate, configured):
                matched = principal
        return matched

    def seed(self, session: Session) -> None:
        """Seed grant rows while preserving existing revocations."""
        for grant in self.grants:
            grant_device(session, grant.tenant_id, grant.principal_id, grant.device_id)


def load_auth(path: str | Path) -> AuthConfig:
    """Read the development auth file without including secrets in errors."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        match raw:
            case {"tokens": dict(tokens), "grants": list(grants)}:
                if len(raw) == 2:
                    return AuthConfig(
                        tuple(_token(value, fields) for value, fields in tokens.items()),
                        tuple(_grant(fields) for fields in grants),
                    )
    except (ValueError, RecursionError):
        pass
    raise ValueError("Invalid authentication configuration")


def _token(token: str, fields: object) -> tuple[bytes, Principal]:
    match fields:
        case {
            "kind": str(kind),
            "id": str(id_),
            "tenant": str(tenant),
            "subject": str(subject),
        } as binding:
            if isinstance(binding, dict) and len(binding) == 4 and token:
                return token.encode("utf-8"), Principal(
                    PrincipalKind(kind), id_, tenant, subject, None
                )
    raise ValueError("Invalid token binding")


def _grant(fields: object) -> Grant:
    match fields:
        case {
            "tenant_id": str(tenant),
            "principal_id": str(principal),
            "device_id": str(device),
        } as grant:
            if isinstance(grant, dict) and len(grant) == 3 and tenant and principal and device:
                return Grant(tenant, principal, device)
    raise ValueError("Invalid grant")
