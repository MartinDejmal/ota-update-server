"""Store the image metadata verified during firmware upload."""

import sqlalchemy as sa
from alembic import op

revision = "0002_release_image_metadata"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("releases", sa.Column("image_metadata", sa.Text(), nullable=True))
    op.create_index("ix_releases_created_at_id", "releases", ["created_at", "id"])


def downgrade() -> None:
    raise RuntimeError("Restore a compatible backup to reverse the release metadata migration.")
