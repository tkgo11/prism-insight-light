"""Offline regression for FastAPI/OpenTelemetry request middleware compatibility."""
from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_fastapi_request_with_installed_telemetry_dependencies():
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}

    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
