"""Durable integrity results and expiring maintenance ownership."""

import sqlalchemy as sa
from alembic import op

revision = "0005_maintenance"
down_revision = "0004_history_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "releases",
        sa.Column("integrity_status", sa.String(24), nullable=False, server_default="unchecked"),
    )
    op.add_column("releases", sa.Column("integrity_checked_at", sa.String(32), nullable=True))
    op.add_column("releases", sa.Column("integrity_reason", sa.Text(), nullable=True))
    op.create_table(
        "maintenance_leases",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("owner", sa.String(36), nullable=False),
        sa.Column("expires_at", sa.String(32), nullable=False),
    )
    op.create_index("ix_check_ins_retention", "check_ins", ["received_at", "id"])
    op.create_index("ix_check_ins_offer_id", "check_ins", ["offer_id"])
    op.create_index("ix_offers_check_in_id", "offers", ["check_in_id"])
    op.create_index("ix_attempts_offer_id", "ota_attempts", ["offer_id"])
    op.create_index("ix_observations_check_in_id", "firmware_observations", ["check_in_id"])


def downgrade() -> None:
    raise RuntimeError("Restore a compatible backup to reverse maintenance migration.")
