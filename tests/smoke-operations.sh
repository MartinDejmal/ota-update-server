#!/usr/bin/env bash
set -euo pipefail
export MSYS_NO_PATHCONV=1
export COMPOSE_PROJECT_NAME="ota-ops-${GITHUB_RUN_ID:-local}-$$-$RANDOM"
export OTA_DOMAIN=caddy.localhost PUBLIC_BASE_URL=https://caddy.localhost
compose() { docker compose -f compose.yaml -f compose.caddy.yaml -f tests/compose.operations.yaml "$@"; }
trap 'compose down --volumes --remove-orphans' EXIT
compose config --quiet
compose build ota-server
compose run --rm ota-server db upgrade
compose run --rm --entrypoint python ota-server /tmp/probe.py seed
compose up --detach --wait ota-server caddy
compose exec -T caddy cat /data/caddy/pki/authorities/local/root.crt |
  compose exec -T ota-server python /tmp/probe.py tls
compose stop caddy ota-server
logs=$(compose logs --no-color ota-server caddy)
if grep -Fq 'secret-canary-do-not-log' <<<"$logs"; then
  echo "Secret canary present in logs" >&2
  exit 1
fi
grep -Fq '"trace_id"' <<<"$logs"
compose run --rm ota-server maintenance run --audit
image=$(docker image inspect "$COMPOSE_PROJECT_NAME-ota-server" --format '{{.Id}}')
compose run --rm --entrypoint python archive -c 'import sys,sqlite3; print(sys.version,sqlite3.sqlite_version)'
compose run --rm archive offline-backup /data/snapshot --server-version "$image" --offline
time compose run --rm restore offline-restore /backup/snapshot --offline
compose run --rm restore recovery-verify
compose run --rm --entrypoint python restore /tmp/probe.py restored
compose run --rm archive recovery-verify
compose run --rm --entrypoint python archive -c 'from pathlib import Path; import json,hashlib; expected=json.loads(Path("/data/snapshot/manifest.json").read_text())["files"]; assert {str(p.relative_to("/source")):hashlib.sha256(p.read_bytes()).hexdigest() for p in Path("/source").rglob("*") if p.is_file()} == {k:v["sha256"] for k,v in expected.items()}; print("Source hashes unchanged")'
