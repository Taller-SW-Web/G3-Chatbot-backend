"""Read-only dependency probes for `GET /health/dependencies` (backend#295).

Reports the external services the channel depends on without authenticating and
without side effects:

* G7 Seguridad (`SECURITY_BASE_URL`),
* G6 Productos/Inventario (`PRODUCTS_BASE_URL`),
* G5 Ventas (`SALES_BASE_URL`) and G5 M2 Postventa (`POSTVENTA_BASE_URL`).

Each probe is one unauthenticated `GET <origin>/health` with a short timeout.
Any HTTP answer below 500 counts as `up` (a 401/403, or a 404 JSON, still proves
the service answered); 5xx is `degraded`, and so is a 404 served as HTML
because that is the error page of an edge/proxy (for example Azure Container
App "Unavailable" while the app is stopped), not an answer from the service.
Transport errors are `unreachable` and a timeout is `timeout`. Modules running
with an in-process fake are reported as `skipped` because no real dependency is
being used.

The output never includes module URLs, tokens or driver messages: only the
service name, its group, the effective mode, a status, the HTTP status when
there was a response, and the latency in milliseconds.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from src.shared.infrastructure.config.settings import Settings, get_settings
from src.shared.infrastructure.http.apim import apim_headers

logger = logging.getLogger(__name__)

DEPENDENCY_TIMEOUT_SECONDS = 1.5
HEALTH_PATH = "/health"

UP = "up"
DEGRADED = "degraded"
UNREACHABLE = "unreachable"
TIMEOUT = "timeout"
SKIPPED = "skipped"

# Statuses that leave the channel healthy: a fake module is an explicit mode,
# not a failure of a real dependency.
HEALTHY_STATUSES = frozenset({UP, SKIPPED})


@dataclass(frozen=True)
class Dependency:
    service: str
    group: str
    settings_attr: str
    # Settings module whose fake/http mode decides whether the probe runs.
    # Postventa (G5 M2) shares the `sales` mode.
    module: str


DEPENDENCIES = (
    Dependency("security", "G7", "security_base_url", "security"),
    Dependency("products", "G6", "products_base_url", "products"),
    Dependency("sales", "G5", "sales_base_url", "sales"),
    Dependency("postventa", "G5", "postventa_base_url", "sales"),
)


def _health_url(base_url: str) -> str | None:
    """Root `/health` of the service; the module base may include `/api/v1`."""
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}{HEALTH_PATH}"


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _row(
    dependency: Dependency,
    *,
    mode: str,
    status: str,
    latency_ms: int,
    http_status: int | None = None,
) -> dict:
    row: dict = {
        "service": dependency.service,
        "group": dependency.group,
        "mode": mode,
        "status": status,
        "latencyMs": latency_ms,
    }
    if http_status is not None:
        row["httpStatus"] = http_status
    return row


def _is_edge_error_page(response: httpx.Response) -> bool:
    """A 404 served as HTML comes from an edge/proxy, not from the service.

    A stopped Azure Container App answers `404 text/html` with an "Unavailable"
    page, so treating every 404 as `up` would report `products: up` while G6 is
    down. A JSON 404 still means the service is alive without `/health`.
    """
    if response.status_code != 404:
        return False
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return media_type == "text/html"


async def _probe(
    client: httpx.AsyncClient,
    dependency: Dependency,
    *,
    base_url: str,
    mode: str,
    timeout: float,
    headers: dict[str, str] | None = None,
) -> dict:
    if mode == "fake":
        return _row(dependency, mode=mode, status=SKIPPED, latency_ms=0)
    url = _health_url(base_url)
    if url is None:
        return _row(dependency, mode=mode, status=SKIPPED, latency_ms=0)

    started = time.perf_counter()
    try:
        request = client.get(url, headers=headers) if headers else client.get(url)
        response = await asyncio.wait_for(request, timeout=timeout)
    except TimeoutError:
        return _row(dependency, mode=mode, status=TIMEOUT, latency_ms=_elapsed_ms(started))
    except (httpx.HTTPError, OSError, ValueError) as exc:
        # Class name only: messages and URLs must not reach the response.
        logger.info(
            "dependency probe failed service=%s error=%s",
            dependency.service,
            type(exc).__name__,
        )
        return _row(dependency, mode=mode, status=UNREACHABLE, latency_ms=_elapsed_ms(started))

    status = DEGRADED if response.status_code >= 500 or _is_edge_error_page(response) else UP
    return _row(
        dependency,
        mode=mode,
        status=status,
        latency_ms=_elapsed_ms(started),
        http_status=response.status_code,
    )


async def check_dependencies(
    settings: Settings | None = None,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = DEPENDENCY_TIMEOUT_SECONDS,
) -> list[dict]:
    """Probe every dependency concurrently; each one is bounded by `timeout`."""
    settings = settings or get_settings()
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(timeout, 1.0)),
            follow_redirects=False,
            headers={"User-Agent": "g3-chatbot-dependency-probe"},
        )
    try:
        checks = [
            _probe(
                client,
                dependency,
                base_url=getattr(settings, dependency.settings_attr),
                mode=settings.module_mode(dependency.module),
                timeout=timeout,
                # The subscription key goes to G7 only, never to G5/G6.
                headers=apim_headers(settings.security_subscription_key)
                if dependency.service == "security"
                else None,
            )
            for dependency in DEPENDENCIES
        ]
        return list(await asyncio.gather(*checks))
    finally:
        if owns_client:
            await client.aclose()


def overall_status(rows: list[dict]) -> str:
    """`ok` when every real dependency answered below 500; `degraded` otherwise."""
    if all(row["status"] in HEALTHY_STATUSES for row in rows):
        return "ok"
    return "degraded"


__all__ = [
    "DEGRADED",
    "DEPENDENCIES",
    "DEPENDENCY_TIMEOUT_SECONDS",
    "Dependency",
    "HEALTHY_STATUSES",
    "SKIPPED",
    "TIMEOUT",
    "UNREACHABLE",
    "UP",
    "check_dependencies",
    "overall_status",
]
