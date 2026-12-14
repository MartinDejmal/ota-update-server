import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.cli import main
from app.config import Settings
from app.db import SchemaError
from app.main import create_app


def test_import_does_not_create_storage(tmp_path: Path):
    target = tmp_path / "absent"
    environment = dict(os.environ, DATA_DIR=str(target), PUBLIC_BASE_URL="https://ota.example.cz")
    subprocess.run([sys.executable, "-c", "import app.main"], env=environment, check=True)
    assert not target.exists()


def test_http_liveness_and_unfinished_routes(tmp_path: Path):
    app = create_app(Settings(data_dir=tmp_path, public_base_url="https://ota.example.cz"))
    app.state.database.upgrade()
    with TestClient(app) as client:
        response = client.get("/health/live")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert client.get("/health/ready").status_code == 200
        assert client.post("/api/v1/admin/releases", json={}).status_code in (401, 404)
        assert client.post("/api/v1/check-in", json={}).status_code in (401, 422)
        assert client.post("/api/v1/attempts", json={}).status_code == 404
        with patch.object(app.state.storage, "verify_ready", side_effect=OSError("secret/path")):
            response = client.get("/health/ready")
        assert response.status_code == 503
        assert "secret/path" not in response.text


def test_missing_schema_prevents_start(tmp_path: Path):
    app = create_app(Settings(data_dir=tmp_path, public_base_url="https://ota.example.cz"))
    with pytest.raises(SchemaError), TestClient(app):
        pass


def test_unhealthy_cli_exits_nonzero():
    with (
        patch("sys.argv", ["ota-server", "healthcheck", "--url", "http://localhost/health/ready"]),
        patch("app.cli.urlopen", side_effect=OSError("unavailable")),
        pytest.raises(SystemExit) as result,
    ):
        main()
    assert result.value.code == 1
