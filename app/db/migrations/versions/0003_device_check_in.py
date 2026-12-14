"""Persist device observations and offer context for future attempt starts."""

import sqlalchemy as sa
from alembic import op

revision = "0003_device_check_in"
down_revision = "0002_release_image_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("devices", sa.Column("ota_slot_size", sa.Integer(), nullable=True))
    op.add_column("check_ins", sa.Column("ota_slot_size", sa.Integer(), nullable=True))
    op.add_column("check_ins", sa.Column("reset_reason", sa.String(64), nullable=True))
    op.add_column("offers", sa.Column("from_firmware", sa.Text(), nullable=True))
    op.add_column(
        "offers", sa.Column("retry_generation", sa.Integer(), nullable=False, server_default="0")
    )
    op.create_index("ix_devices_created_at_id", "devices", ["created_at", "id"])
    op.create_index("ix_deployments_created_at_id", "deployments", ["created_at", "id"])


def downgrade() -> None:
    raise RuntimeError("Restore a compatible backup to reverse the device check-in migration.")
