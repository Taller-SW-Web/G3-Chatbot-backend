"""Evidence upload rejects > 5 MB before materializing it (SEC-06, issue #289)."""
import uuid

import httpx
import pytest
from fastapi import FastAPI

from src.modules.mod_postventa.adapters.http.returns_router import create_returns_router
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.infrastructure.http.dependencies.auth_guard import require_customer
from src.shared.infrastructure.http.problem import register_problem_handlers

CUSTOMER = uuid.uuid4()
MAX_EVIDENCE_BYTES = 5 * 1024 * 1024


class StubService:
    def __init__(self) -> None:
        self.uploads = 0
        self.last_content: bytes | None = None

    async def upload_evidence(self, **kwargs):
        self.uploads += 1
        self.last_content = kwargs["content"]
        return {
            "tipo": "IMAGEN",
            "url": "https://g5.example/ev-1.jpg",
            "nombreArchivoOriginal": kwargs["file_name"],
            "tamanioBytes": len(kwargs["content"]),
            "fechaSubida": "2026-11-29T12:00:00Z",
        }


def _client(service: StubService) -> httpx.AsyncClient:
    app = FastAPI()
    register_problem_handlers(app)
    app.include_router(create_returns_router(lambda: service), prefix="/api/v1")
    app.dependency_overrides[require_customer] = lambda: CallerIdentity(customer_id=CUSTOMER)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


@pytest.mark.asyncio
async def test_evidence_over_five_megabytes_is_400_before_the_service():
    service = StubService()
    oversized = b"x" * (MAX_EVIDENCE_BYTES + 1)

    async with _client(service) as client:
        res = await client.post(
            "/api/v1/evidencias",
            headers={"Authorization": "Bearer holder"},
            files={"file": ("grande.pdf", oversized, "application/pdf")},
        )

    assert res.status_code == 400, res.text
    assert res.json()["code"] == "EVIDENCIA_INVALIDA"
    assert service.uploads == 0


@pytest.mark.asyncio
async def test_evidence_up_to_five_megabytes_is_accepted():
    service = StubService()

    async with _client(service) as client:
        res = await client.post(
            "/api/v1/evidencias",
            headers={"Authorization": "Bearer holder"},
            files={"file": ("foto.png", b"x" * 1024, "image/png")},
        )

    assert res.status_code == 201, res.text
    assert service.uploads == 1
    assert service.last_content is not None and len(service.last_content) == 1024
