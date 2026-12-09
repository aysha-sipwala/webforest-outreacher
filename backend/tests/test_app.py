import contextlib
import logging
import runpy
import threading
import time

import pytest
import uvicorn
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import preflight
from app.config import ConfigError, Settings
from app.main import create_app

FRONTEND = "http://localhost:3000"
FOREIGN = "http://evil.example"


def test_app_starts_and_creates_its_database(client, tmp_path):
    assert (tmp_path / "data" / "app.db").is_file()


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "gmail_connected": False,
        "last_optout_check_at": None,
    }


def test_app_name_comes_from_config(tmp_path):
    app = create_app(Settings(_env_file=None, app_name="from-config"), data_dir=tmp_path)
    assert app.title == "from-config"


@pytest.mark.filterwarnings("ignore:.*found in sys.modules:RuntimeWarning")
def test_server_binds_to_loopback_only(settings, tmp_path, monkeypatch):
    """Runs `python -m app.main`, then really starts the server it configured."""
    # Startup checks against a temporary database, not the real backend/.env and data.
    checked = preflight.run_preflight(settings, tmp_path / "data")
    monkeypatch.setattr(preflight, "run_preflight", lambda: checked)
    captured = []
    real_run = uvicorn.Server.run
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, sockets=None: captured.append(self))
    # uvicorn.run exits if its server didn't start, which the stand-in never does.
    with contextlib.suppress(SystemExit):
        runpy.run_module("app.main", run_name="__main__")
    [server] = captured
    assert server.config.port == 8000

    server.config.app = create_app(checked=checked)  # temporary database and test settings
    server.config.port = 0  # any free port, so a running dev server doesn't clash
    thread = threading.Thread(target=real_run, args=(server,), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        addresses = {
            sock.getsockname()[0] for listener in server.servers for sock in listener.sockets
        }
        assert addresses == {"127.0.0.1"}
    finally:
        server.should_exit = True
        thread.join(10)


def test_unknown_default_region_stops_startup(tmp_path):
    settings = Settings(
        _env_file=None, sender_name="Test Sender", app_name="TestApp", default_region="nowhere"
    )
    with pytest.raises(ConfigError, match="nowhere"):
        with TestClient(create_app(settings, data_dir=tmp_path)):
            pass


@pytest.mark.parametrize("env_file_text", ["", "SENDER_NAME=\n", 'SENDER_NAME="   "\n'])
def test_missing_or_empty_sender_name_stops_startup(tmp_path, env_file_text):
    env_file = tmp_path / ".env"
    env_file.write_text(env_file_text, encoding="utf-8")
    app = create_app(Settings(_env_file=env_file), data_dir=tmp_path / "data")
    with pytest.raises(ConfigError, match="SENDER_NAME is missing or empty"):
        with TestClient(app):
            pass
    assert not (tmp_path / "data").exists()


SENDER = 'SENDER_NAME="Test Sender"\n'


@pytest.mark.parametrize(
    "env_file_text",
    [SENDER, SENDER + "APP_NAME=\n", SENDER + 'APP_NAME="   "\n', SENDER + "APP_NAME=[APP_NAME]\n",
     SENDER + "APP_NAME=   # your app name\n"],
    ids=["missing", "empty", "blank", "placeholder", "commented_blank"],
)
def test_missing_empty_or_placeholder_app_name_stops_startup(tmp_path, env_file_text):
    env_file = tmp_path / ".env"
    env_file.write_text(env_file_text, encoding="utf-8")
    app = create_app(Settings(_env_file=env_file), data_dir=tmp_path / "data")
    with pytest.raises(ConfigError, match=r"APP_NAME is missing, empty or still \[APP_NAME\]\. "
                                          r"Set it in backend/\.env"):
        with TestClient(app):
            pass
    assert not (tmp_path / "data").exists()


def test_a_chosen_app_name_starts_the_app_and_prefixes_the_log(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(SENDER + "APP_NAME=TestApp\n", encoding="utf-8")
    app = create_app(Settings(_env_file=env_file), data_dir=tmp_path / "data")
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.get("/health").status_code == 200
        assert client.app.title == "TestApp"
        assert logging.getLogger("app").handlers[0].formatter._fmt.startswith("TestApp ")


def _add_crashing_route(app):
    @app.get("/_test/crash")
    def crash():
        raise RuntimeError("private detail")


def _cors_headers(response):
    return {
        name: value
        for name, value in response.headers.items()
        if name.startswith("access-control-") or name == "vary"
    }


def test_crash_response_has_the_same_cors_headers_as_a_normal_one(app, client):
    _add_crashing_route(app)
    normal = client.get("/health", headers={"Origin": FRONTEND})
    crashed = client.get("/_test/crash", headers={"Origin": FRONTEND})

    assert crashed.status_code == 500
    assert crashed.json()["error"]["code"] == "internal_error"
    assert crashed.headers["access-control-allow-origin"] == FRONTEND
    assert _cors_headers(crashed) == _cors_headers(normal)

    foreign = client.get("/_test/crash", headers={"Origin": FOREIGN})
    assert "access-control-allow-origin" not in foreign.headers


def test_crash_still_reaches_the_server_log(app):
    _add_crashing_route(app)
    with TestClient(app, base_url="http://127.0.0.1:8000") as raising_client:
        with pytest.raises(RuntimeError, match="private detail"):
            raising_client.get("/_test/crash")


def test_cors_allows_the_frontend(client):
    response = client.options(
        "/health", headers={"Origin": FRONTEND, "Access-Control-Request-Method": "GET"}
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == FRONTEND
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize("origin", [FOREIGN, "http://localhost:8001", "http://127.0.0.1:3000"])
def test_cors_does_not_allow_other_origins(client, origin):
    response = client.get("/health", headers={"Origin": origin})
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("origin", [FOREIGN, "null"])
def test_foreign_origin_cannot_change_anything(client, method, origin):
    response = client.request(method, "/health", headers={"Origin": origin})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "origin_not_allowed"


@pytest.mark.parametrize("headers", [{"Origin": FRONTEND}, {}])
def test_frontend_and_non_browser_requests_reach_routing(client, headers):
    response = client.post("/health", headers=headers)
    assert response.status_code == 405  # there is no POST /health
    assert response.json()["error"]["code"] == "method_not_allowed"


@pytest.mark.parametrize("host", ["evil.example", "192.168.1.20:8000", "localhost.evil.example"])
def test_foreign_host_is_rejected(client, host):
    response = client.get("/health", headers={"Host": host})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "host_not_allowed"


def test_localhost_host_is_accepted(client):
    assert client.get("/health", headers={"Host": "localhost:8000"}).status_code == 200


def test_errors_use_one_shape(app, client):
    @app.get("/_test/number")
    def number(value: int):
        return value

    @app.get("/_test/refused")
    def refused():
        raise HTTPException(429, detail={"code": "too_soon", "message": "Wait", "seconds": 5})

    @app.get("/_test/crash")
    def crash():
        raise RuntimeError("private detail")

    assert client.get("/missing").json() == {"error": {"code": "not_found", "message": "Not Found"}}

    invalid = client.get("/_test/number", params={"value": "abc"})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "validation_error"
    assert invalid.json()["error"]["details"][0]["field"] == "query.value"

    assert client.get("/_test/refused").json() == {
        "error": {"code": "too_soon", "message": "Wait", "seconds": 5}
    }

    crashed = client.get("/_test/crash")
    assert crashed.status_code == 500
    assert crashed.json()["error"]["code"] == "internal_error"
    assert "private detail" not in crashed.text
