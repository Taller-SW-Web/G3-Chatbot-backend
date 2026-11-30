"""`GET /metrics`: Prometheus text exposition of the in-process request metrics (#295).

Root path like `/health`, not under `/api/v1`: it is process diagnostics, not a
business resource. It is **not** exempt from `GatewaySecretMiddleware`, so with
`GATEWAY_SHARED_SECRET` configured a scraper must send `X-Gateway-Secret`
(see `docs/operacion/observabilidad.md`).
"""
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from src.shared.infrastructure.http.metrics import HttpMetrics

PROMETHEUS_MEDIA_TYPE = "text/plain; version=0.0.4; charset=utf-8"

router = APIRouter(tags=["health"])


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(request: Request) -> PlainTextResponse:
    """Expose counters and the latency histogram in Prometheus text format 0.0.4."""
    registry = getattr(request.app.state, "metrics", None)
    if not isinstance(registry, HttpMetrics):
        # A router mounted without the app factory still answers with a valid,
        # empty exposition instead of a 500.
        registry = HttpMetrics()
    return PlainTextResponse(
        registry.render(),
        media_type=PROMETHEUS_MEDIA_TYPE,
        headers={"Cache-Control": "no-store"},
    )
