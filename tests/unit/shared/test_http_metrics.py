"""In-process HTTP metrics and the Prometheus exposition (backend#295).

The registry is asserted through its text exposition, which is exactly what a
scraper reads. Route labels must be templates: one series per route, never per
customer id.
"""
from __future__ import annotations

from fastapi import APIRouter, FastAPI, routing
from fastapi.testclient import TestClient

from src.shared.infrastructure.http.metrics import (
    DURATION_METRIC,
    LATENCY_BUCKETS,
    OVERFLOW_ROUTE,
    REQUESTS_METRIC,
    START_TIME_METRIC,
    UNMATCHED_ROUTE,
    HttpMetrics,
    HttpMetricsMiddleware,
    RouteTemplateResolver,
)
from src.shared.infrastructure.http.metrics_router import router as metrics_router


def _app(max_series: int = 500) -> tuple[TestClient, HttpMetrics]:
    metrics = HttpMetrics(max_series=max_series)
    app = FastAPI()
    app.state.metrics = metrics
    app.add_middleware(HttpMetricsMiddleware, metrics=metrics)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/v1/items/{item_id}")
    async def item(item_id: str):
        return {"item": item_id}

    @app.post("/api/v1/boom", status_code=201)
    async def boom():
        raise RuntimeError("boom")

    app.include_router(metrics_router)
    return TestClient(app, raise_server_exceptions=False), metrics


def _samples(text: str) -> dict[str, float]:
    """Metric name plus labels -> value; comments and blank lines ignored."""
    samples: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name, _, value = line.rpartition(" ")
        samples[name] = float(value)
    return samples


def test_counts_requests_by_method_route_template_and_status() -> None:
    client, metrics = _app()

    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/items/42").status_code == 200
    assert client.get("/api/v1/items/43").status_code == 200

    samples = _samples(metrics.render())
    assert samples[f'{REQUESTS_METRIC}{{method="GET",route="/health",status="200"}}'] == 1
    # Two ids, one template: no per-customer cardinality.
    assert samples[f'{REQUESTS_METRIC}{{method="GET",route="/api/v1/items/{{item_id}}",status="200"}}'] == 2


def test_unmatched_paths_collapse_into_a_single_series() -> None:
    client, metrics = _app()

    assert client.get("/nope/1").status_code == 404
    assert client.get("/nope/2").status_code == 404

    samples = _samples(metrics.render())
    assert samples[f'{REQUESTS_METRIC}{{method="GET",route="{UNMATCHED_ROUTE}",status="404"}}'] == 2
    assert all("/nope/1" not in name for name in samples)


def test_unhandled_exception_is_counted_as_500_and_does_not_hide_the_error() -> None:
    client, metrics = _app()

    assert client.post("/api/v1/boom").status_code == 500

    samples = _samples(metrics.render())
    assert samples[f'{REQUESTS_METRIC}{{method="POST",route="/api/v1/boom",status="500"}}'] == 1


def test_latency_histogram_buckets_are_cumulative_and_count_matches_requests() -> None:
    client, metrics = _app()

    for _ in range(3):
        assert client.get("/health").status_code == 200

    samples = _samples(metrics.render())
    previous = 0.0
    for boundary in LATENCY_BUCKETS:
        labels = f'{{le="{boundary:g}",method="GET",route="/health"}}'
        value = samples[f"{DURATION_METRIC}_bucket{labels}"]
        assert value >= previous
        previous = value
    assert samples[f'{DURATION_METRIC}_bucket{{le="+Inf",method="GET",route="/health"}}'] == 3
    assert samples[f'{DURATION_METRIC}_count{{method="GET",route="/health"}}'] == 3
    assert samples[f'{DURATION_METRIC}_sum{{method="GET",route="/health"}}'] >= 0


def test_metrics_endpoint_serves_prometheus_text_and_does_not_count_itself() -> None:
    client, metrics = _app()
    assert client.get("/health").status_code == 200

    first = client.get("/metrics")
    second = client.get("/metrics")

    assert first.status_code == 200
    assert first.headers["content-type"].startswith("text/plain")
    assert first.headers["cache-control"] == "no-store"
    assert f"# TYPE {REQUESTS_METRIC} counter" in first.text
    assert f"# TYPE {DURATION_METRIC} histogram" in first.text
    assert first.text.endswith("\n")
    assert second.status_code == 200

    samples = _samples(metrics.render())
    assert all('route="/metrics"' not in name for name in samples)


def test_process_start_time_is_exposed_as_a_gauge() -> None:
    _, metrics = _app()

    text = metrics.render()

    assert f"# TYPE {START_TIME_METRIC} gauge" in text
    assert any(
        line.startswith(f"{START_TIME_METRIC} ") for line in text.splitlines()
    )


def test_series_limit_folds_new_routes_into_overflow() -> None:
    metrics = HttpMetrics(max_series=2)

    for index in range(4):
        metrics.observe(method="GET", route=f"/r{index}", status=200, duration_seconds=0.01)

    text = metrics.render()
    assert 'route="/r0"' in text
    assert 'route="/r1"' in text
    assert f'route="{OVERFLOW_ROUTE}"' in text
    assert 'route="/r2"' not in text
    assert 'route="/r3"' not in text


def test_label_values_are_escaped_for_the_exposition_format() -> None:
    metrics = HttpMetrics()
    metrics.observe(method="GET", route='/r"x', status=200, duration_seconds=0.01)
    metrics.observe(method="GET", route="/r\nx", status=200, duration_seconds=0.01)

    text = metrics.render()

    assert 'route="/r\\"x"' in text
    assert "route=\"/r\\nx\"" in text


def test_resolver_uses_the_route_object_that_actually_ran() -> None:
    router = APIRouter()

    @router.get("/items/{item_id}")
    async def item(item_id: str):
        return {"item": item_id}

    @router.get("/items/special")
    async def special():
        return {"special": True}

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    resolver = RouteTemplateResolver.from_app(app)
    contexts = {
        context.path_format: context.original_route
        for context in routing.iter_route_contexts(app.routes)
    }

    dynamic = contexts["/api/v1/items/{item_id}"]
    static = contexts["/api/v1/items/special"]

    # The label follows the route Starlette served, not the concrete URL.
    assert resolver.resolve("/api/v1/items/special", static) == "/api/v1/items/special"
    assert resolver.resolve("/api/v1/items/special", dynamic) == "/api/v1/items/{item_id}"
    assert resolver.resolve("/api/v1/items/42", dynamic) == "/api/v1/items/{item_id}"
    # Without the route object the static template is preferred.
    assert resolver.resolve("/api/v1/items/special") == "/api/v1/items/special"
    assert resolver.resolve("/api/v1/items/42") == "/api/v1/items/{item_id}"
    assert resolver.resolve("/other") == UNMATCHED_ROUTE
