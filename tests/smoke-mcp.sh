#!/usr/bin/env bash
set -euo pipefail
export MSYS_NO_PATHCONV=1
export COMPOSE_PROJECT_NAME="ota-mcp-${GITHUB_RUN_ID:-local}-$$-$RANDOM"
export OTA_DOMAIN=ota.localhost PUBLIC_BASE_URL=https://ota.localhost
export MCP_DOMAIN=mcp.localhost MCP_RESOURCE_URL=https://mcp.localhost/mcp
export MCP_AUTH_MODE=oauth
export MCP_ISSUER=https://issuer.localhost MCP_JWKS_URL=https://issuer.localhost/jwks.json
export MCP_ALLOWED_ORIGINS=https://mcp.localhost MCP_MODE=off
export MCP_CONFIG_DIR=. MCP_INBOX_DIR=.
export OTA_BACKEND_SUBNET=172.29.106.0/28 OTA_CADDY_IP=172.29.106.2 OTA_SERVER_IP=172.29.106.3
export MCP_MANAGEMENT_CIDRS=172.29.106.0/28
compose() { docker compose -f compose.yaml -f compose.caddy.yaml -f compose.mcp.yaml -f compose.mcp-inbox.yaml -f tests/compose.mcp.yaml "$@"; }
probe() { compose run --rm -T --no-deps --entrypoint python probe /tmp/mcp_probe.py "$@"; }
log_file=$(mktemp)
capture_logs() { compose logs --no-color ota-server caddy issuer >>"$log_file"; }
cleanup() { compose down --volumes --remove-orphans; rm -f "$log_file"; }
trap cleanup EXIT
compose config --quiet
compose build ota-server
# Exercise the preceding deployed schema before the explicit HEAD upgrade.
compose run --rm --entrypoint python ota-server /tmp/mcp_migration_probe.py previous
compose run --rm ota-server db upgrade
compose run --rm --entrypoint python ota-server /tmp/mcp_migration_probe.py verify
compose run --rm -T --no-deps --user 0:0 --entrypoint python probe /tmp/mcp_probe.py prepare
probe seed
compose up --detach --wait issuer caddy ota-server
# Export only the public CA certificate; Caddy keeps its private PKI unreadable.
compose exec -T caddy cat /data/caddy/pki/authorities/local/root.crt |
  compose run --rm -T --no-deps --entrypoint python probe -c 'import sys; from pathlib import Path; Path("/probe/ca.crt").write_text(sys.stdin.read())'
probe off
export MCP_MODE=read
capture_logs
compose up --detach --wait --force-recreate ota-server
compose exec -T ota-server ota-server mcp-preflight
probe read
compose run --rm -T --no-deps --entrypoint python outsider /tmp/mcp_probe.py outside
export MCP_MODE=propose
capture_logs
compose up --detach --wait --force-recreate ota-server
compose exec -T ota-server ota-server mcp-preflight
probe propose
probe audit
# A cold JWKS cache must fail closed while public device traffic continues.
compose stop issuer
compose restart ota-server
compose up --detach --wait ota-server
probe outage
compose up --detach --wait issuer
compose restart ota-server
# Quiesce every writer before archive, restore to a separate fresh volume.
compose stop ota-server caddy issuer
image=$(docker image inspect "$COMPOSE_PROJECT_NAME-ota-server" --format '{{.Id}}')
compose run --rm archive offline-backup /data/snapshot --server-version "$image" --offline
compose run --rm restore offline-restore /backup/snapshot --offline
compose run --rm restore recovery-verify
compose run --rm --entrypoint python restore /tmp/mcp_probe.py restored
compose run --rm archive recovery-verify
export MCP_MODE=off
capture_logs
compose up --detach --wait issuer caddy ota-server
probe off
capture_logs
compose stop issuer
probe prepare-bearer
export MCP_MODE=read MCP_AUTH_MODE=bearer MCP_ISSUER= MCP_JWKS_URL=
compose up --detach --wait --force-recreate ota-server
compose exec -T ota-server ota-server mcp-preflight
probe bearer
compose stop ota-server caddy issuer
capture_logs
probe check-logs <"$log_file"
echo 'MCP isolated TLS acceptance, migration, recovery and off passed (simulated device)'
