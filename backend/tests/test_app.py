import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import ConfigError, Settings
from app.main import HOST, create_app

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


def test_default_host_is_loopback():
    assert HOST == "127.0.0.1"


def test_unknown_default_region_stops_startup(tmp_path):
    app = create_app(Settings(_env_file=None, default_region="nowhere"), data_dir=tmp_path)
    with pytest.raises(ConfigError, match="nowhere"):
        with TestClient(app):
            pass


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
