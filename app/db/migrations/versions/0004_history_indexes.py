"""Index retained evidence for bounded device history queries."""

from alembic import op

revision = "0004_history_indexes"
down_revision = "0003_device_check_in"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name, table, columns in (
        ("ix_deployments_device_time", "deployments", ["device_id", "created_at", "id"]),
        ("ix_offers_deployment_time", "offers", ["deployment_id", "created_at", "id"]),
        ("ix_attempts_device_time", "ota_attempts", ["device_id", "started_at", "id"]),
        ("ix_events_attempt_time", "ota_events", ["attempt_id", "received_at", "id"]),
        ("ix_downloads_attempt_time", "download_requests", ["attempt_id", "requested_at", "id"]),
        (
            "ix_observations_device_time",
            "firmware_observations",
            ["device_id", "received_at", "id"],
        ),
    ):
        op.create_index(name, table, columns)


def downgrade() -> None:
    raise RuntimeError("Restore a compatible backup to reverse the history migration.")
