"""Liveness (`/health`), readiness (`/health/ready`) and dependency probes.

`/health` never touches the database, `/health/ready` runs `SELECT 1`, and
`/health/dependencies` reports G7/G6/G5 read-only with short timeouts. Only
readiness can fail the deployment; the dependency report always answers 200 so a
degraded external module can never mark the whole channel as down.
"""
import logging

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.shared.infrastructure.config.settings import get_settings
from src.shared.infrastructure.db.connection import get_session
from src.shared.infrastructure.di.registry import registry
from src.shared.infrastructure.http.dependency_health import check_dependencies, overall_status

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict:
    """Liveness: deliberately does not touch the database.

    Declares the e-mail delivery mode (`smtp`, `api` or `fake`) and any fake
    module: an inferred fake sender fails the production boot (backend#250) and
    fake modules are a degraded channel even with an explicit opt-in
    (backend#255), so operators can confirm here what the process is really
    using. `api` is the HTTPS JSON sender used on Railway Hobby (#356).
    """
    settings = get_settings()
    missing = registry.optional_missing
    fake_modules = settings.fake_modules()
    body: dict = {
        "status": "degraded" if missing or fake_modules else "ok",
        "emailMode": settings.email_mode,
    }
    if fake_modules:
        body["fakeModules"] = list(fake_modules)
    if missing:
        body["missingCapabilities"] = list(missing)
    return body


@router.get("/health/ready")
async def ready(session: AsyncSession = Depends(get_session)):
    """Readiness: 200 only when the database answers `SELECT 1`, 503 otherwise."""
    try:
        await session.execute(text("SELECT 1"))
    except Exception as exc:
        # Class name only: driver messages can echo connection details.
        logger.error("Readiness check failed: %s", type(exc).__name__)
        return JSONResponse(status_code=503, content={"status": "unavailable", "database": "down"})
    return {"status": "ok", "database": "up"}


@router.get("/health/dependencies")
async def dependencies() -> JSONResponse:
    """Read-only report of G7/G6/G5; always 200 so it cannot fail a deployment.

    With `GATEWAY_SHARED_SECRET` configured this path is not exempt from the
    gateway guard, so an operator needs the `X-Gateway-Secret` header. The body
    never carries module URLs, tokens or driver messages (backend#295).
    """
    rows = await check_dependencies()
    return JSONResponse(
        status_code=200,
        content={"status": overall_status(rows), "dependencies": rows},
        headers={"Cache-Control": "no-store"},
    )
