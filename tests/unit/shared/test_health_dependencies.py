"""`GET /health/dependencies` reports G7/G6/G5 without failing liveness (#295).

The probes are read-only, short-lived and unauthenticated; the report never
exposes module URLs or driver messages. The endpoint always answers 200, so it
can be wired to alerts but never to a deployment healthcheck.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.shared.infrastructure.http.health_router as health_router
from src.shared.infrastructure.config.settings import Settings
from src.shared.infrastructure.http.dependency_health import (
    DEGRADED,
    SKIPPED,
    TIMEOUT,
    UNREACHABLE,
    UP,
    check_dependencies,
    overall_status,
)


def _settings(**overrides) -> Settings:
    values = {
        "modules_mode": "http",
        "security_base_url": "https://g7.example.com/api/v1",
        "products_base_url": "https://g6.example.com/api/v1",
        "sales_base_url": "https://g5.example.com:8080",
        "postventa_base_url": "https://g5-m2.example.com",
    }
    values.update(overrides)
    return Settings(**values)


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(health_router.router)
    return app


@pytest.mark.asyncio
@respx.mock
async def test_reports_each_dependency_without_authentication() -> None:
    respx.get("https://g7.example.com/health").mock(return_value=httpx.Response(200))
    respx.get("https://g6.example.com/health").mock(return_value=httpx.Response(503))
    respx.get("https://g5.example.com:8080/health").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    respx.get("https://g5-m2.example.com/health").mock(return_value=httpx.Response(404))

    rows = await check_dependencies(_settings())

    by_service = {row["service"]: row for row in rows}
    assert by_service["security"]["group"] == "G7"
    assert by_service["security"]["status"] == UP
    assert by_service["security"]["httpStatus"] == 200
    assert by_service["products"]["group"] == "G6"
    assert by_service["products"]["status"] == DEGRADED
    assert by_service["products"]["httpStatus"] == 503
    assert by_service["sales"]["group"] == "G5"
    assert by_service["sales"]["status"] == UNREACHABLE
    assert "httpStatus" not in by_service["sales"]
    # A 404 still proves the service answered; only 5xx is degraded.
    assert by_service["postventa"]["status"] == UP
    assert by_service["postventa"]["httpStatus"] == 404
    assert all(isinstance(row["latencyMs"], int) for row in rows)
    # Probes are unauthenticated: no Authorization header reaches the modules.
    for call in respx.calls:
        assert "authorization" not in {name.lower() for name in call.request.headers}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        # A stopped Azure Container App answers with the edge "Unavailable" page.
        ({"content-type": "text/html; charset=utf-8"}, DEGRADED),
        ({"content-type": "TEXT/HTML"}, DEGRADED),
        # A JSON 404 is the service itself: alive, without a `/health` route.
        ({"content-type": "application/json"}, UP),
        ({"content-type": "application/problem+json"}, UP),
        ({}, UP),
    ],
)
@respx.mock
async def test_a_404_is_degraded_only_when_an_edge_answers_with_html(headers, expected) -> None:
    for url in (
        "https://g7.example.com/health",
        "https://g5.example.com:8080/health",
        "https://g5-m2.example.com/health",
    ):
        respx.get(url).mock(return_value=httpx.Response(200))
    respx.get("https://g6.example.com/health").mock(
        return_value=httpx.Response(404, headers=headers)
    )

    rows = await check_dependencies(_settings())

    products = next(row for row in rows if row["service"] == "products")
    assert products["status"] == expected
    assert products["httpStatus"] == 404
    assert overall_status(rows) == ("degraded" if expected == DEGRADED else "ok")


@pytest.mark.asyncio
@respx.mock
async def test_auth_rejections_still_prove_the_service_is_alive() -> None:
    respx.get("https://g7.example.com/health").mock(return_value=httpx.Response(401))
    respx.get("https://g6.example.com/health").mock(return_value=httpx.Response(403))
    respx.get("https://g5.example.com:8080/health").mock(return_value=httpx.Response(200))
    respx.get("https://g5-m2.example.com/health").mock(return_value=httpx.Response(200))

    rows = await check_dependencies(_settings())

    by_service = {row["service"]: row for row in rows}
    assert by_service["security"]["status"] == UP
    assert by_service["products"]["status"] == UP
    assert overall_status(rows) == "ok"


@pytest.mark.asyncio
async def test_skips_modules_running_with_an_in_process_fake() -> None:
    rows = await check_dependencies(_settings(modules_mode="fake"))

    assert {row["service"] for row in rows} == {"security", "products", "sales", "postventa"}
    assert all(row["status"] == SKIPPED and row["mode"] == "fake" for row in rows)
    assert overall_status(rows) == "ok"


class _HangingClient:
    async def get(self, url):
        await asyncio.sleep(5)


class _FailingClient:
    async def get(self, url):
        raise httpx.ReadTimeout("too slow")


@pytest.mark.asyncio
async def test_a_slow_dependency_times_out_without_blocking_the_report() -> None:
    rows = await check_dependencies(_settings(), client=_HangingClient(), timeout=0.01)

    assert all(row["status"] == TIMEOUT for row in rows)
    assert overall_status(rows) == "degraded"


@pytest.mark.asyncio
async def test_transport_errors_are_reported_without_driver_messages() -> None:
    rows = await check_dependencies(_settings(), client=_FailingClient())

    assert all(row["status"] == UNREACHABLE for row in rows)
    assert all("too slow" not in str(row) for row in rows)


def test_endpoint_reports_degraded_but_answers_200(monkeypatch) -> None:
    async def fake_check():
        return [
            {"service": "security", "group": "G7", "mode": "http", "status": UP, "latencyMs": 1},
            {
                "service": "products",
                "group": "G6",
                "mode": "http",
                "status": DEGRADED,
                "httpStatus": 503,
                "latencyMs": 2,
            },
        ]

    monkeypatch.setattr(health_router, "check_dependencies", fake_check)

    response = TestClient(_app()).get("/health/dependencies")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["status"] == "degraded"
    assert [row["service"] for row in body["dependencies"]] == ["security", "products"]
    assert "example.com" not in response.text
    assert "Authorization" not in response.text


def test_endpoint_is_ok_when_every_dependency_is_up_or_skipped(monkeypatch) -> None:
    async def fake_check():
        return [
            {"service": "security", "group": "G7", "mode": "http", "status": UP, "latencyMs": 1},
            {"service": "products", "group": "G6", "mode": "fake", "status": SKIPPED, "latencyMs": 0},
        ]

    monkeypatch.setattr(health_router, "check_dependencies", fake_check)

    response = TestClient(_app()).get("/health/dependencies")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
