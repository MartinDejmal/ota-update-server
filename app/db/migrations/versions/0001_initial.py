"""Create the frozen initial SQLite OTA schema."""

from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE admin_audit (
	actor VARCHAR(128) NOT NULL,
	action VARCHAR(64) NOT NULL,
	object_type VARCHAR(64) NOT NULL,
	object_id VARCHAR(128) NOT NULL,
	received_at VARCHAR(32) NOT NULL,
	change_json TEXT NOT NULL,
	reason TEXT,
	id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id)
)

""")
    op.execute("""
CREATE TABLE admin_credentials (
	id INTEGER NOT NULL,
	username VARCHAR(128) NOT NULL,
	password_hash TEXT NOT NULL,
	created_at VARCHAR(32) NOT NULL,
	PRIMARY KEY (id),
	CHECK (id = 1),
	UNIQUE (username)
)

""")
    op.execute("""
CREATE TABLE releases (
	build INTEGER NOT NULL,
	version VARCHAR(64) NOT NULL,
	artifact_sha256 VARCHAR(64) NOT NULL,
	size INTEGER NOT NULL,
	storage_key VARCHAR(128) NOT NULL,
	notes TEXT NOT NULL,
	state VARCHAR(16) NOT NULL,
	created_at VARCHAR(32) NOT NULL,
	withdrawn_at VARCHAR(32),
	id VARCHAR(36) NOT NULL,
	product VARCHAR(64) NOT NULL,
	hardware_revision VARCHAR(64) NOT NULL,
	chip VARCHAR(64) NOT NULL,
	ota_layout VARCHAR(64) NOT NULL,
	signing_profile VARCHAR(64) NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (product, build),
	CHECK (build > 0),
	CHECK (size > 0)
)

""")
    op.execute("""
CREATE TABLE admin_sessions (
	id VARCHAR(64) NOT NULL,
	credential_id INTEGER NOT NULL,
	csrf_digest VARCHAR(64) NOT NULL,
	created_at VARCHAR(32) NOT NULL,
	expires_at VARCHAR(32) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(credential_id) REFERENCES admin_credentials (id) ON DELETE RESTRICT
)

""")
    op.execute("""
CREATE TABLE devices (
	name VARCHAR(128) NOT NULL,
	token_digest VARCHAR(64),
	created_at VARCHAR(32) NOT NULL,
	last_seen_at VARCHAR(32),
	observed_build INTEGER,
	observed_artifact_sha256 VARCHAR(64),
	last_confirmed_release_id VARCHAR(36),
	last_confirmed_at VARCHAR(32),
	battery_mv INTEGER,
	rssi INTEGER,
	min_ota_battery_mv INTEGER,
	id VARCHAR(36) NOT NULL,
	product VARCHAR(64) NOT NULL,
	hardware_revision VARCHAR(64) NOT NULL,
	chip VARCHAR(64) NOT NULL,
	ota_layout VARCHAR(64) NOT NULL,
	signing_profile VARCHAR(64) NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (token_digest),
	FOREIGN KEY(last_confirmed_release_id) REFERENCES releases (id) ON DELETE RESTRICT
)

""")
    op.execute("""
CREATE TABLE deployments (
	device_id VARCHAR(36) NOT NULL,
	release_id VARCHAR(36) NOT NULL,
	control_state VARCHAR(16) NOT NULL,
	result_state VARCHAR(24) NOT NULL,
	retry_generation INTEGER NOT NULL,
	generation_started_at VARCHAR(32) NOT NULL,
	created_at VARCHAR(32) NOT NULL,
	cancelled_at VARCHAR(32),
	confirmed_at VARCHAR(32),
	reason TEXT,
	id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE RESTRICT,
	FOREIGN KEY(release_id) REFERENCES releases (id) ON DELETE RESTRICT
)

""")
    op.execute("""
CREATE TABLE request_dedup (
	device_id VARCHAR(36) NOT NULL,
	request_id VARCHAR(36) NOT NULL,
	body_digest VARCHAR(64) NOT NULL,
	response TEXT NOT NULL,
	created_at VARCHAR(32) NOT NULL,
	expires_at VARCHAR(32) NOT NULL,
	PRIMARY KEY (device_id, request_id),
	FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE RESTRICT
)

""")
    op.execute("""
CREATE TABLE check_ins (
	device_id VARCHAR(36) NOT NULL,
	request_id VARCHAR(36) NOT NULL,
	received_at VARCHAR(32) NOT NULL,
	firmware TEXT NOT NULL,
	battery_mv INTEGER,
	rssi INTEGER,
	decision VARCHAR(64) NOT NULL,
	deployment_id VARCHAR(36),
	offer_id VARCHAR(36),
	id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE RESTRICT,
	FOREIGN KEY(deployment_id) REFERENCES deployments (id) ON DELETE RESTRICT
)

""")
    op.execute("""
CREATE TABLE firmware_observations (
	device_id VARCHAR(36) NOT NULL,
	check_in_id VARCHAR(36),
	received_at VARCHAR(32) NOT NULL,
	previous_firmware TEXT NOT NULL,
	firmware TEXT NOT NULL,
	id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE RESTRICT,
	FOREIGN KEY(check_in_id) REFERENCES check_ins (id) ON DELETE SET NULL
)

""")
    op.execute("""
CREATE TABLE offers (
	deployment_id VARCHAR(36) NOT NULL,
	check_in_id VARCHAR(36),
	created_at VARCHAR(32) NOT NULL,
	expires_at VARCHAR(32) NOT NULL,
	manifest TEXT NOT NULL,
	id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(deployment_id) REFERENCES deployments (id) ON DELETE RESTRICT,
	FOREIGN KEY(check_in_id) REFERENCES check_ins (id) ON DELETE SET NULL
)

""")
    op.execute("""
CREATE TABLE ota_attempts (
	offer_id VARCHAR(36) NOT NULL,
	device_id VARCHAR(36) NOT NULL,
	deployment_id VARCHAR(36) NOT NULL,
	body_digest VARCHAR(64) NOT NULL,
	from_firmware TEXT NOT NULL,
	to_firmware TEXT NOT NULL,
	retry_generation INTEGER NOT NULL,
	status VARCHAR(24) NOT NULL,
	started_at VARCHAR(32) NOT NULL,
	last_activity_at VARCHAR(32) NOT NULL,
	closed_at VARCHAR(32),
	max_sequence INTEGER NOT NULL,
	error_code VARCHAR(64),
	id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(offer_id) REFERENCES offers (id) ON DELETE RESTRICT,
	FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE RESTRICT,
	FOREIGN KEY(deployment_id) REFERENCES deployments (id) ON DELETE RESTRICT
)

""")
    op.execute("""
CREATE TABLE download_requests (
	attempt_id VARCHAR(36) NOT NULL,
	requested_at VARCHAR(32) NOT NULL,
	finished_at VARCHAR(32),
	http_status INTEGER,
	bytes_sent INTEGER NOT NULL,
	id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(attempt_id) REFERENCES ota_attempts (id) ON DELETE RESTRICT
)

""")
    op.execute("""
CREATE TABLE ota_events (
	attempt_id VARCHAR(36) NOT NULL,
	sequence INTEGER NOT NULL,
	body_digest VARCHAR(64) NOT NULL,
	status VARCHAR(24) NOT NULL,
	running_firmware TEXT NOT NULL,
	occurred_at VARCHAR(32),
	received_at VARCHAR(32) NOT NULL,
	error_code VARCHAR(64),
	diagnostic VARCHAR(256),
	id VARCHAR(36) NOT NULL,
	PRIMARY KEY (id),
	UNIQUE (attempt_id, sequence),
	CHECK (sequence > 0),
	FOREIGN KEY(attempt_id) REFERENCES ota_attempts (id) ON DELETE RESTRICT
)

""")
    op.execute("""CREATE INDEX ix_admin_sessions_expires_at ON admin_sessions (expires_at)""")
    op.execute(
        """CREATE UNIQUE INDEX uq_active_deployment ON deployments (device_id) WHERE control_state = 'active'"""
    )
    op.execute("""CREATE INDEX ix_request_dedup_expires_at ON request_dedup (expires_at)""")
    op.execute(
        """CREATE INDEX ix_check_ins_device_time ON check_ins (device_id, received_at, id)"""
    )
    op.execute("""CREATE INDEX ix_offers_expires_at ON offers (expires_at)""")
    op.execute(
        """CREATE UNIQUE INDEX uq_open_attempt ON ota_attempts (device_id) WHERE status IN ('started', 'image_verified')"""
    )


def downgrade() -> None:
    raise RuntimeError("Restore a backup to reverse the initial schema.")
