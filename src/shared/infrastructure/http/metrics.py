"""In-process HTTP metrics with a Prometheus text exposition (backend#295).

No exporter sidecar, agent or external service is added: this process keeps
counters and a fixed-bucket latency histogram in memory and serves them at
`GET /metrics` in Prometheus text format 0.0.4.

Labels are bounded on purpose:

* `route` is the matched OpenAPI template (`/api/v1/pedidos/{pedido_id}`),
  never the raw path, so customer ids cannot create one series per order.
  Unmatched paths collapse into `<unmatched>` and new route series stop at
  `MAX_SERIES`, folding the rest into `<overflow>`.
* `method` and `status` come from the ASGI scope and the response start
  message, also bounded.

Implemented as pure ASGI middleware (same pattern as `CorrelationMiddleware`)
so SSE streams are never buffered. For a streamed response the latency covers
the time until the response headers are sent (time to first byte), which is the
part of the request the server controls before streaming.
"""
from __future__ import annotations

import bisect
import logging
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

METRICS_PATH = "/metrics"
UNMATCHED_ROUTE = "<unmatched>"
OVERFLOW_ROUTE = "<overflow>"
MAX_SERIES = 500
# Seconds; the same buckets as the Prometheus client defaults.
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

REQUESTS_METRIC = "chatbot_http_requests_total"
DURATION_METRIC = "chatbot_http_request_duration_seconds"
START_TIME_METRIC = "chatbot_process_start_time_seconds"

_PARAM_RE = re.compile(r"\{[^}/]+\}")


@dataclass
class _Duration:
    """Non-cumulative bucket counts plus the running total of one label set."""

    counts: list[int]
    total_seconds: float = 0.0
    count: int = 0


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(**labels: str) -> str:
    body = ",".join(f'{name}="{_escape_label(value)}"' for name, value in sorted(labels.items()))
    return "{" + body + "}"


def _number(value: float) -> str:
    """Shortest valid Prometheus number for a float."""
    if value.is_integer():
        return str(int(value))
    return repr(value)


def _template_pattern(template: str) -> re.Pattern[str]:
    """Regex for one route template; every `{param}` matches one path segment."""
    parts: list[str] = []
    position = 0
    for match in _PARAM_RE.finditer(template):
        parts.append(re.escape(template[position:match.start()]))
        parts.append("[^/]+")
        position = match.end()
    parts.append(re.escape(template[position:]))
    return re.compile("^" + "".join(parts) + "/?$")


class RouteTemplateResolver:
    """Maps a concrete request path to the template that served it.

    The router sets `scope["route"]` to the route object that matched; mapping
    that object (not the URL) to its full template is exact and O(1), so the
    label always names the route that actually ran even when a static and a
    dynamic route share a prefix. Without the route object it falls back to the
    declared templates: static paths first, then the dynamic ones in order.
    """

    def __init__(
        self,
        templates: Iterable[str],
        *,
        by_route_id: dict[int, tuple[object, str]] | None = None,
    ) -> None:
        ordered: list[str] = []
        seen: set[str] = set()
        for template in templates:
            if not template.startswith("/") or template in seen:
                continue
            seen.add(template)
            ordered.append(template)
        # Keeping the route object alive means its id can never be reused by a
        # different route while the resolver is in use.
        self._by_route_id = dict(by_route_id or {})
        # Most requests hit a static path: resolve those with a dictionary and
        # keep the regex scan for the few templates with path parameters.
        self._exact = {template: template for template in ordered if "{" not in template}
        self._dynamic = tuple((_template_pattern(template), template) for template in ordered if "{" in template)

    @classmethod
    def from_app(cls, app) -> RouteTemplateResolver:
        from fastapi.routing import iter_route_contexts

        templates: list[str] = []
        by_route_id: dict[int, tuple[object, str]] = {}
        for context in iter_route_contexts(app.routes):
            template = getattr(context, "path_format", None)
            if not isinstance(template, str):
                template = getattr(context.original_route, "path", None)
            if not isinstance(template, str) or not template.startswith("/"):
                continue
            templates.append(template)
            by_route_id[id(context.original_route)] = (context.original_route, template)
        return cls(templates, by_route_id=by_route_id)

    def resolve(self, path: str, route: object | None = None) -> str:
        if route is not None:
            entry = self._by_route_id.get(id(route))
            if entry is not None:
                return entry[1]
        exact = self._exact.get(path)
        if exact is not None:
            return exact
        if path.endswith("/"):
            exact = self._exact.get(path.rstrip("/"))
            if exact is not None:
                return exact
        for pattern, template in self._dynamic:
            if pattern.match(path):
                return template
        return UNMATCHED_ROUTE


class HttpMetrics:
    """Thread-safe registry for the two request metric families."""

    def __init__(self, *, max_series: int = MAX_SERIES, started_at: float | None = None) -> None:
        self._lock = threading.Lock()
        self._max_series = max_series
        self._requests: dict[tuple[str, str, str], int] = {}
        self._durations: dict[tuple[str, str], _Duration] = {}
        self._overflowed = False
        self._started_at = time.time() if started_at is None else started_at

    def observe(self, *, method: str, route: str, status: int, duration_seconds: float) -> None:
        status_label = str(status)
        duration = max(duration_seconds, 0.0)
        with self._lock:
            route = self._bounded_route(method, route, status_label)
            requests_key = (method, route, status_label)
            self._requests[requests_key] = self._requests.get(requests_key, 0) + 1

            duration_key = (method, route)
            series = self._durations.get(duration_key)
            if series is None:
                series = _Duration(counts=[0] * (len(LATENCY_BUCKETS) + 1))
                self._durations[duration_key] = series
            index = bisect.bisect_left(LATENCY_BUCKETS, duration)
            series.counts[index] += 1
            series.total_seconds += duration
            series.count += 1

    def _bounded_route(self, method: str, route: str, status: str) -> str:
        """Cap the number of route series; existing ones always keep their label."""
        if len(self._requests) < self._max_series or (method, route, status) in self._requests:
            return route
        if not self._overflowed:
            self._overflowed = True
            logger.warning(
                "HTTP metric series limit reached (%s): further routes are collapsed into %s",
                self._max_series,
                OVERFLOW_ROUTE,
            )
        return OVERFLOW_ROUTE

    def render(self) -> str:
        with self._lock:
            requests = sorted(self._requests.items())
            durations = sorted(self._durations.items())
            started_at = self._started_at

        lines = [
            f"# HELP {REQUESTS_METRIC} HTTP requests handled by the API, by method, route template and status.",
            f"# TYPE {REQUESTS_METRIC} counter",
        ]
        for (method, route, status), value in requests:
            labels = _labels(method=method, route=route, status=status)
            lines.append(f"{REQUESTS_METRIC}{labels} {value}")

        lines.extend(
            [
                f"# HELP {DURATION_METRIC} Seconds until the response headers of an HTTP request are sent.",
                f"# TYPE {DURATION_METRIC} histogram",
            ]
        )
        for (method, route), series in durations:
            cumulative = 0
            for boundary, count in zip(LATENCY_BUCKETS, series.counts[:-1], strict=True):
                cumulative += count
                labels = _labels(le=_number(boundary), method=method, route=route)
                lines.append(f"{DURATION_METRIC}_bucket{labels} {cumulative}")
            cumulative += series.counts[-1]
            labels = _labels(le="+Inf", method=method, route=route)
            lines.append(f"{DURATION_METRIC}_bucket{labels} {cumulative}")
            labels = _labels(method=method, route=route)
            lines.append(f"{DURATION_METRIC}_sum{labels} {_number(series.total_seconds)}")
            lines.append(f"{DURATION_METRIC}_count{labels} {series.count}")

        lines.extend(
            [
                f"# HELP {START_TIME_METRIC} Unix time when this metrics registry was created.",
                f"# TYPE {START_TIME_METRIC} gauge",
                f"{START_TIME_METRIC} {_number(started_at)}",
                "",
            ]
        )
        return "\n".join(lines)


class HttpMetricsMiddleware:
    """Pure ASGI middleware that feeds `HttpMetrics` without touching the body."""

    def __init__(self, app, metrics: HttpMetrics | None = None) -> None:
        self.app = app
        self.metrics = metrics if metrics is not None else HttpMetrics()
        self._resolver: RouteTemplateResolver | None = None

    def _route_label(self, scope) -> str:
        if self._resolver is None:
            self._resolver = RouteTemplateResolver.from_app(scope["app"])
        return self._resolver.resolve(scope.get("path", ""), scope.get("route"))

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # A scrape must not create series for itself.
        if scope.get("path") == METRICS_PATH:
            await self.app(scope, receive, send)
            return

        route = self._route_label(scope)
        started = time.perf_counter()
        status = 0

        async def send_with_metrics(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_with_metrics)
        except BaseException:
            # No response start: the server will answer 500 after this re-raise.
            status = status or 500
            raise
        finally:
            self.metrics.observe(
                method=scope.get("method", ""),
                route=route,
                status=status or 500,
                duration_seconds=time.perf_counter() - started,
            )


__all__ = [
    "DURATION_METRIC",
    "HttpMetrics",
    "HttpMetricsMiddleware",
    "LATENCY_BUCKETS",
    "MAX_SERIES",
    "METRICS_PATH",
    "OVERFLOW_ROUTE",
    "REQUESTS_METRIC",
    "RouteTemplateResolver",
    "START_TIME_METRIC",
    "UNMATCHED_ROUTE",
]
