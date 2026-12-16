#!/usr/bin/env bash
set -euo pipefail
export MSYS_NO_PATHCONV=1
export COMPOSE_PROJECT_NAME="ota-smoke-${GITHUB_RUN_ID:-local}-$$"
export OTA_PORT=0
export PUBLIC_BASE_URL=https://ota.example.cz
inbox_volume="${COMPOSE_PROJECT_NAME}-inbox"
trap 'docker compose down --volumes --remove-orphans; docker volume rm "$inbox_volume"' EXIT
docker volume create "$inbox_volume"
docker compose config --quiet
docker compose build
docker compose run --rm -w /tmp ota-server db upgrade
docker compose run --rm -w /tmp ota-server expire-attempts
# Producer and OTA consume the same volume with different mount permissions.
docker compose run --rm -T --user 0:0 -v "$inbox_volume:/inbox" --entrypoint python ota-server - <<PY
$(cat tests/firmware_fixture.py)
from pathlib import Path
from app.config import Settings
from app.firmware.inbox import available
assert not available(Settings(mcp_inbox_dir="/inbox"))
part = Path("/inbox/firmware.part")
part.write_bytes(image_bytes())
part.rename("/inbox/14477363-e0bf-4bed-940b-fbfb6a848e98.bin")
PY
docker compose run --rm -T -v "$inbox_volume:/inbox:ro" --entrypoint python ota-server - <<'PY'
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from app.config import Settings
from app.firmware.inbox import available, prepare_import
from app.storage import Storage
settings = Settings(mcp_inbox_dir="/inbox")
assert available(settings) and not available(Settings(mcp_inbox_dir="/app"))
state = SimpleNamespace(settings=settings, storage=Storage(settings.data_dir))
artifact = next(Path("/inbox").glob("*.bin"))
data = artifact.read_bytes()
payload = dict(artifact_id=artifact.stem, expected_size=len(data), expected_sha256=sha256(data).hexdigest(),
               metadata=dict(product="meteo", hardware_revision="v1", chip="esp32",
                             ota_layout="ab", signing_profile="test", build=1, version="1.0"))
with prepare_import(state, payload) as prepared:
    result = state.storage.firmware_dir / prepared.storage_key
assert result.read_bytes() == data and not result.samefile(artifact)
assert not list(state.storage.tmp_dir.iterdir())
PY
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
