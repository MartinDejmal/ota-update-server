#!/usr/bin/env bash
set -euo pipefail
export MSYS_NO_PATHCONV=1
export COMPOSE_PROJECT_NAME="ota-smoke-${GITHUB_RUN_ID:-local}-$$"
export OTA_PORT=0
export PUBLIC_BASE_URL=https://ota.example.cz
trap 'docker compose down --volumes --remove-orphans' EXIT
docker compose config --quiet
docker compose build
docker compose run --rm -w /tmp ota-server db upgrade
docker compose run --rm -w /tmp ota-server expire-attempts
docker compose up --detach --wait
docker compose exec -T ota-server python -c 'import os; assert os.getuid() == 10001'
docker compose exec -T ota-server ota-server healthcheck --url http://127.0.0.1:8000/health/ready
docker compose exec -T -w /tmp ota-server python -c 'from urllib.request import urlopen; assert urlopen("http://127.0.0.1:8000/admin/login").status == 200'
docker compose exec -T -w /tmp ota-server python -c 'from urllib.request import urlopen; assert b"function api(" in urlopen("http://127.0.0.1:8000/admin/static/admin.js").read()'
docker compose exec -T ota-server python -c 'from pathlib import Path; Path("/data/persistence-probe").write_text("persistent")'
docker compose up --detach --force-recreate --wait
docker compose exec -T -w /tmp ota-server python -c 'from urllib.request import urlopen; assert b"function api(" in urlopen("http://127.0.0.1:8000/admin/static/admin.js").read()'
docker compose exec -T ota-server python -c 'from pathlib import Path; assert Path("/data/persistence-probe").read_text() == "persistent"'
docker compose exec -T ota-server ota-server healthcheck --url http://127.0.0.1:8000/health/ready
