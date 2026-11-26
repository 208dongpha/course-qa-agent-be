"""AI-183: every error carries one envelope and a correlation id."""

from __future__ import annotations

from fastapi import FastAPI, Query
from fastapi.testclient import TestClient

from app.core.errors import install_error_handlers
from app.main import app


def _probe_app() -> FastAPI:
    """Small app that reuses the real handlers without touching the database."""
    probe = FastAPI()
    install_error_handlers(probe)

    @probe.get("/boom")
    def boom() -> dict:
        raise RuntimeError("secret internals that must never leak")

    @probe.get("/validate")
    def validate(limit: int = Query(default=1, ge=1)) -> dict:
        return {"limit": limit}

    return probe


def test_unknown_route_keeps_detail_and_adds_envelope() -> None:
    response = TestClient(app).get("/definitely-not-a-route")

    assert response.status_code == 404
    body = response.json()
    assert body["detail"] == "Not Found"
    assert body["error"]["code"] == "NOT_FOUND"
    assert body["error"]["message"] == "Not Found"
    assert body["error"]["request_id"] == response.headers["X-Request-ID"]


def test_client_request_id_is_echoed() -> None:
    response = TestClient(app).get(
        "/definitely-not-a-route", headers={"X-Request-ID": "test-correlation-1"}
    )

    assert response.headers["X-Request-ID"] == "test-correlation-1"
    assert response.json()["error"]["request_id"] == "test-correlation-1"


def test_method_not_allowed_is_json_with_envelope() -> None:
    response = TestClient(app).delete("/health")

    assert response.status_code == 405
    body = response.json()
    assert body["detail"] == "Method Not Allowed"
    assert body["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert response.headers["content-type"].startswith("application/json")


def test_validation_error_keeps_legacy_detail_array() -> None:
    response = TestClient(_probe_app()).get("/validate?limit=0")

    assert response.status_code == 422
    body = response.json()
    assert isinstance(body["detail"], list)
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "limit" in body["error"]["message"]


def test_unhandled_exception_is_json_and_hides_internals() -> None:
    response = TestClient(_probe_app(), raise_server_exceptions=False).get("/boom")

    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Internal Server Error"
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert body["error"]["request_id"] == response.headers["X-Request-ID"]
    assert "secret internals" not in response.text
    assert response.headers["content-type"].startswith("application/json")
