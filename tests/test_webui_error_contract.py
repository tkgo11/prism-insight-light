"""In-process coverage of the WebUI's HTTP failure contract."""

import logging

import pytest
from fastapi.testclient import TestClient

from webui.app import WebUISettings, create_app

USERNAME = "operator"
PASSWORD = "test-password-123456"
CSRF = {"X-WebUI-CSRF": "test-csrf"}
ROUTES = [
    ("GET", "/"), ("GET", "/activity"), ("GET", "/activity/api"),
    ("GET", "/dry-run"), ("POST", "/dry-run/simulate-form"),
    ("POST", "/dry-run/simulate"), ("GET", "/logs"), ("GET", "/logs/api"),
    ("GET", "/logs/download"), ("GET", "/queue"), ("GET", "/queue/api"),
    ("GET", "/readiness"), ("GET", "/readiness/api"),
    ("GET", "/readiness/config/api"), ("POST", "/readiness/config"),
    ("POST", "/readiness/probe"), ("POST", "/readiness/probe-form"),
    ("GET", "/signals"), ("POST", "/signals/validate"),
    ("POST", "/signals/validate-form"), ("GET", "/telegram"),
    ("POST", "/telegram/api"), ("POST", "/telegram/preview"),
    ("GET", "/trading"), ("GET", "/trading/accounts/api"),
    ("GET", "/trading/guard/api"), ("POST", "/trading/order"),
    ("POST", "/trading/config"),
]


def make_client():
    app = create_app(WebUISettings(auth_username=USERNAME, auth_password=PASSWORD, csrf_token="test-csrf"))
    return app, TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=False)


def assert_error(response, status):
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/json")
    assert isinstance(response.json()["error"], str)
    assert "Traceback" not in response.text


def test_inventory_is_complete():
    app, _ = make_client()
    assert {(method.upper(), path) for path, operations in app.openapi()["paths"].items() for method in operations} == set(ROUTES)


@pytest.mark.parametrize("method,path", ROUTES)
def test_auth_and_method_errors(method, path):
    _, client = make_client()
    response = client.request(method, path)
    assert_error(response, 401)
    assert response.headers["www-authenticate"].startswith("Basic ")
    response = client.request("DELETE", path, auth=(USERNAME, PASSWORD))
    assert_error(response, 405)
    assert "allow" in response.headers


@pytest.mark.parametrize("method,path", ROUTES)
def test_internal_errors_are_logged(method, path, caplog):
    app, client = make_client()
    async def fail(scope, receive, send):
        raise RuntimeError("private traceback marker")
    app.router = fail
    with caplog.at_level(logging.ERROR, logger="webui.errors"):
        response = client.request(method, path, auth=(USERNAME, PASSWORD), headers=CSRF)
    assert_error(response, 500)
    assert response.json()["error"] == "Internal server error"
    assert response.json()["correlation_id"] in caplog.text
    assert "private traceback marker" in caplog.text
    assert "private traceback marker" not in response.text


@pytest.mark.parametrize("path", ["/logs", "/logs/api", "/logs/download"])
def test_unknown_log_is_404(path):
    _, client = make_client()
    assert_error(client.get(path, params={"name": "unknown"}, auth=(USERNAME, PASSWORD)), 404)


def test_unknown_route_is_404():
    _, client = make_client()
    assert_error(client.get('/missing', auth=(USERNAME, PASSWORD)), 404)


@pytest.mark.parametrize("path", ["/signals/validate", "/dry-run/simulate"])
def test_invalid_json_and_field_are_400(path):
    _, client = make_client()
    for body in (b'{"payload":', b'{"payload": 123}'):
        response = client.post(path, content=body, headers={**CSRF, "content-type": "application/json"}, auth=(USERNAME, PASSWORD))
        assert_error(response, 400)
        assert response.json()["field"] == ("body" if body.endswith(b":") else "payload")


def test_dispatch_exception_is_generic_and_logged(monkeypatch, caplog):
    from webui.routes import trading

    async def fail(**kwargs):
        raise ValueError("private dispatch detail")

    monkeypatch.setattr(trading, "dispatch_manual_order", fail)
    _, client = make_client()
    with caplog.at_level(logging.ERROR, logger="webui.errors"):
        response = client.post("/trading/order", data={"price": "10"}, headers=CSRF, auth=(USERNAME, PASSWORD))
    assert_error(response, 500)
    assert "private dispatch detail" not in response.text
    assert "private dispatch detail" in caplog.text
    assert response.json()["correlation_id"] in caplog.text
    assert response.headers["cache-control"] == "no-store"


def test_telegram_unexpected_failure_is_generic_and_logged(monkeypatch, caplog):
    from trading import telegram_fetch

    def fail(*args, **kwargs):
        raise RuntimeError("private telegram detail")

    monkeypatch.setattr(telegram_fetch, "fetch_channel_posts", fail)
    _, client = make_client()
    with caplog.at_level(logging.ERROR, logger="webui.errors"):
        response = client.post("/telegram/api", headers=CSRF, auth=(USERNAME, PASSWORD))
    assert_error(response, 500)
    assert response.json()["error"] == "Internal server error"
    assert "private telegram detail" not in response.text
    assert "private telegram detail" in caplog.text
    assert response.json()["correlation_id"] in caplog.text
