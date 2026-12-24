"""Create the five runtime tables from ADR 0007 §4."""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    """Create admission, evidence, watermark, event and grant storage."""
    op.create_table(
        "action",
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("action_id", sa.Text(), primary_key=True),
        sa.Column("definition_name", sa.Text(), nullable=False),
        sa.Column("principal", sa.JSON(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False, comment="Canonical JSON text"),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("lifecycle", sa.Text(), nullable=False),
        sa.Column("state", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "tenant_watermark",
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("watermark", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "evidence",
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("watermark", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("evidence_id", sa.Text(), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
        sa.Column("correlation", sa.Text(), nullable=False),
        sa.Column("ingested_at", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint("tenant_id", "evidence_id", name="uq_evidence_tenant_id"),
        comment="Insert only; evidence is never updated or deleted by the runtime",
    )
    op.create_index("ix_evidence_correlation", "evidence", ["correlation"], postgresql_using="hash")
    op.create_table(
        "lifecycle_event",
        sa.Column("event_id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("action_id", sa.Text(), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("event", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ("tenant_id", "action_id"), ("action.tenant_id", "action.action_id")
        ),
        sa.UniqueConstraint(
            "tenant_id", "action_id", "sequence", name="uq_lifecycle_event_sequence"
        ),
        comment="Insert only; lifecycle events are never updated or deleted by the runtime",
    )
    op.create_table(
        "device_grant",
        sa.Column("tenant_id", sa.Text(), primary_key=True),
        sa.Column("principal_id", sa.Text(), primary_key=True),
        sa.Column("device_id", sa.Text(), primary_key=True),
        sa.Column("revoked_at", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    """Drop the runtime tables in dependency order."""
    op.drop_table("device_grant")
    op.drop_table("lifecycle_event")
    op.drop_index("ix_evidence_correlation", table_name="evidence")
    op.drop_table("evidence")
    op.drop_table("tenant_watermark")
    op.drop_table("action")
