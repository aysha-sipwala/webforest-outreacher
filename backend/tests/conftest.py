import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture(autouse=True)
def _ignore_machine_environment(monkeypatch):
    """Tests must not depend on variables set on this machine."""
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)


@pytest.fixture
def settings():
    # _env_file=None: never read the real backend/.env.
    return Settings(_env_file=None, sender_name="Test Sender", app_name="TestApp")


@pytest.fixture
def app(settings, tmp_path):
    return create_app(settings, data_dir=tmp_path / "data")


@pytest.fixture
def client(app):
    with TestClient(app, base_url="http://127.0.0.1:8000", raise_server_exceptions=False) as client:
        yield client
