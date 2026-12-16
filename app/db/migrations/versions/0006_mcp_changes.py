"""Durable MCP proposals, idempotency and human approval outcomes."""

import sqlalchemy as sa
from alembic import op

revision = "0006_mcp_changes"
down_revision = "0005_maintenance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mcp_changes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("principal_key", sa.String(64), nullable=False),
        sa.Column("client_key", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("product", sa.String(64), nullable=False),
        sa.Column("device_id", sa.String(36), nullable=True),
        sa.Column("request_id", sa.String(36), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("required_scopes", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("precondition_hash", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("expires_at", sa.String(32), nullable=False),
        sa.Column("decided_at", sa.String(32), nullable=True),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("result_json", sa.Text(), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("trace_id", sa.String(64), nullable=False),
        sa.UniqueConstraint(
            "principal_key", "client_key", "request_id", name="uq_mcp_changes_request"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'applied', 'rejected', 'expired', 'stale', 'failed')",
            name="ck_mcp_changes_status",
        ),
    )
    op.create_index("ix_mcp_changes_status_expires_at", "mcp_changes", ["status", "expires_at"])
    op.create_index("ix_mcp_changes_created_at_id", "mcp_changes", ["created_at", "id"])
    op.create_index("ix_mcp_changes_client_status", "mcp_changes", ["client_key", "status"])


def downgrade() -> None:
    op.drop_table("mcp_changes")
