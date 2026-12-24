"""SQLAlchemy mappings for the five tables in ADR 0007 §4."""

from sqlalchemy import JSON, BigInteger, ForeignKeyConstraint, Index, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from actraforge.infrastructure.codec import JsonValue


class Base(DeclarativeBase):
    """Metadata for the runtime tables."""


class ActionRow(Base):
    """An immutable admission and the latest state of the admitted action."""

    __tablename__ = "action"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    action_id: Mapped[str] = mapped_column(Text, primary_key=True)
    definition_name: Mapped[str] = mapped_column(Text)
    principal: Mapped[JsonValue] = mapped_column(JSON, nullable=False)
    payload: Mapped[str] = mapped_column(Text, comment="Canonical JSON text")
    sequence: Mapped[int] = mapped_column(BigInteger)
    lifecycle: Mapped[str] = mapped_column(Text)
    state: Mapped[JsonValue] = mapped_column(JSON, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger)


class TenantWatermarkRow(Base):
    """The highest committed evidence watermark of a tenant."""

    __tablename__ = "tenant_watermark"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    watermark: Mapped[int] = mapped_column(BigInteger)


class EvidenceRow(Base):
    """Insert-only evidence in per-tenant ingestion order."""

    __tablename__ = "evidence"
    __table_args__ = (
        UniqueConstraint("tenant_id", "evidence_id", name="uq_evidence_tenant_id"),
        Index("ix_evidence_correlation", "correlation", postgresql_using="hash"),
        {"comment": "Insert only; evidence is never updated or deleted by the runtime"},
    )

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    watermark: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    evidence_id: Mapped[str] = mapped_column(Text)
    record: Mapped[JsonValue] = mapped_column(JSON, nullable=False)
    correlation: Mapped[str] = mapped_column(Text)
    ingested_at: Mapped[int] = mapped_column(BigInteger)


class LifecycleEventRow(Base):
    """Insert-only lifecycle events ordered by sequence per action."""

    __tablename__ = "lifecycle_event"
    __table_args__ = (
        ForeignKeyConstraint(("tenant_id", "action_id"), ("action.tenant_id", "action.action_id")),
        UniqueConstraint("tenant_id", "action_id", "sequence", name="uq_lifecycle_event_sequence"),
        {"comment": "Insert only; lifecycle events are never updated or deleted by the runtime"},
    )

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text)
    action_id: Mapped[str] = mapped_column(Text)
    sequence: Mapped[int] = mapped_column(BigInteger)
    event: Mapped[JsonValue] = mapped_column(JSON, nullable=False)


class DeviceGrantRow(Base):
    """The durable authorization record for a principal and one device."""

    __tablename__ = "device_grant"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    principal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    device_id: Mapped[str] = mapped_column(Text, primary_key=True)
    revoked_at: Mapped[int | None] = mapped_column(BigInteger)
