"""Unit tests for checkout HTTP router (SPEC-14, contratos-integracion §2.5)."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI

from src.modules.mod_checkout.adapters.http.checkout_router import create_checkout_router
from src.modules.mod_checkout.application.manage_checkout_use_case import CheckoutError
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.infrastructure.db.models.checkout import Checkout
from src.shared.infrastructure.db.models.payment_attempt import PaymentAttempt
from src.shared.infrastructure.http.dependencies.caller_identity import get_caller_identity
from src.shared.infrastructure.http.problem import register_problem_handlers

FRONTEND_PAYLOAD = {
    "direccion": {"direccionExacta": "Av. Larco 1234", "distrito": "Miraflores"},
    "contacto": {
        "nombreCompleto": "Juan Perez",
        "tipoDocumento": "DNI",
        "numeroDocumento": "72458912",
    },
}


@pytest.fixture
def customer_id():
    return uuid.uuid4()


@pytest.fixture
def mock_service():
    service = MagicMock()
    service.create_checkout = AsyncMock()
    service.get_checkout = AsyncMock()
    service.process_payment = AsyncMock()
    service.get_last_document = AsyncMock()
    return service


@pytest.fixture
def test_app(mock_service, customer_id):
    app = FastAPI()
    register_problem_handlers(app)

    async def _caller_override():
        return CallerIdentity(customer_id=customer_id)

    app.dependency_overrides[get_caller_identity] = _caller_override

    router = create_checkout_router(lambda: mock_service)
    app.include_router(router, prefix="/api/v1")
    return app


@pytest.mark.asyncio
async def test_post_checkout_requires_idempotency_key(test_app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/checkout",
            json={"total": 120.0},
        )
        assert res.status_code == 400
        data = res.json()
        assert data["code"] == "VALIDACION"


@pytest.mark.asyncio
async def test_post_checkout_creates_session_201(test_app, mock_service, customer_id):
    chk_id = uuid.uuid4()
    cart_id = uuid.uuid4()
    mock_service.create_checkout.return_value = Checkout(
        id=chk_id,
        cart_id=cart_id,
        customer_id=customer_id,
        status="PENDING_PAYMENT",
        summary={"total": 120.0},
        total=120.0,
        payment_attempts=0,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
        idempotency_key="11111111-1111-4111-8111-111111111111",
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "11111111-1111-4111-8111-111111111111"},
            json=FRONTEND_PAYLOAD,
        )
        assert res.status_code == 201
        data = res.json()
        assert data["id"] == str(chk_id)
        assert data["orderId"] is None
        assert data["status"] == "PENDING_PAYMENT"
        assert data["total"] == 120.0
        assert data["intentosRestantes"] == 3
        submitted = mock_service.create_checkout.call_args.args[0]
        assert submitted.direccion == FRONTEND_PAYLOAD["direccion"]
        assert submitted.contacto == FRONTEND_PAYLOAD["contacto"]
        assert submitted.guardar_direccion is False
        assert not any(hasattr(submitted, field) for field in (
            "lineas", "subtotal", "costo_envio", "descuento", "total"
        ))


@pytest.mark.asyncio
async def test_post_checkout_returns_aviso_direccion_without_blocking(test_app, mock_service, customer_id):
    chk_id = uuid.uuid4()
    mock_service.create_checkout.return_value = Checkout(
        id=chk_id,
        cart_id=uuid.uuid4(),
        customer_id=customer_id,
        status="PENDING_PAYMENT",
        summary={"avisoDireccion": "No pudimos guardar tu dirección para la próxima vez."},
        total=120.0,
        payment_attempts=0,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
        idempotency_key="22222222-2222-4222-8222-222222222222",
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "22222222-2222-4222-8222-222222222222"},
            json={**FRONTEND_PAYLOAD, "guardarDireccion": True},
        )
    assert res.status_code == 201
    assert res.json()["avisoDireccion"] == "No pudimos guardar tu dirección para la próxima vez."
    assert mock_service.create_checkout.call_args.args[0].guardar_direccion is True


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("lineas", [{"sku": "FORGED", "precio": 1}]),
    ("subtotal", 1.0),
    ("costoEnvio", 0.0),
    ("descuento", 999.0),
    ("total", 1.0),
    ("precio", 1.0),
])
async def test_post_checkout_rejects_client_amounts_with_validacion(
    test_app, mock_service, field, value
):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "33333333-3333-4333-8333-333333333333"},
            json={**FRONTEND_PAYLOAD, field: value},
        )
    assert res.status_code == 400
    assert res.headers["content-type"] == "application/problem+json"
    body = res.json()
    assert body["code"] == "VALIDACION"
    assert body["errores"][0]["campo"] == field
    mock_service.create_checkout.assert_not_called()


@pytest.mark.asyncio
async def test_post_checkout_stale_cart_returns_409_with_summary(test_app, mock_service):
    summary = {
        "lineas": [{"sku": "SKU-1", "cantidad": 1, "precioUnitario": 299.9}],
        "subtotal": 299.9,
        "descuento": 0.0,
        "costoEnvio": 12.5,
        "total": 312.4,
    }
    mock_service.create_checkout.side_effect = CheckoutError(
        "CARRITO_DESACTUALIZADO", "Tu carrito cambió.", {"summary": summary}
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "44444444-4444-4444-8444-444444444444"},
            json=FRONTEND_PAYLOAD,
        )
    assert res.status_code == 409
    assert res.headers["content-type"] == "application/problem+json"
    body = res.json()
    assert body["code"] == "CARRITO_DESACTUALIZADO"
    assert body["title"] == "Cart changed"
    assert body["summary"] == summary


@pytest.mark.asyncio
@pytest.mark.parametrize("code,status", [
    ("DATO_INVALIDO", 400),
    ("RECURSO_NO_ENCONTRADO", 404),
    ("CARRITO_VACIO", 409),
    ("SIN_COBERTURA", 422),
    ("MODULO_NO_DISPONIBLE", 503),
    ("STOCK_INSUFICIENTE", 409),
    ("ERROR_VENTAS", 503),
])
async def test_post_checkout_contract_errors_use_problem_json(test_app, mock_service, code, status):
    mock_service.create_checkout.side_effect = CheckoutError(code, "Invalid checkout")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "55555555-5555-4555-8555-555555555555"},
            json={"contacto": "invalid"} if code == "DATO_INVALIDO" else FRONTEND_PAYLOAD,
        )
    assert res.status_code == status
    assert res.headers["content-type"] == "application/problem+json"
    assert res.json()["code"] == code


@pytest.mark.asyncio
async def test_post_checkout_sales_timeout_includes_recoverable_ids(test_app, mock_service):
    checkout_id = str(uuid.uuid4())
    mock_service.create_checkout.side_effect = CheckoutError(
        "MODULO_NO_DISPONIBLE",
        "No pudimos confirmar tu pedido.",
        {
            "modulo": "sales",
            "motivo": "TIMEOUT_VENTAS",
            "checkoutId": checkout_id,
            "orderId": "PED-2026-ABC123",
            "orderIdProvisional": True,
            "reintentable": True,
        },
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "66666666-6666-4666-8666-666666666666"},
            json=FRONTEND_PAYLOAD,
        )
    assert res.status_code == 503
    body = res.json()
    assert body["code"] == "MODULO_NO_DISPONIBLE"
    assert body["checkoutId"] == checkout_id
    assert body["orderId"] == "PED-2026-ABC123"
    assert body["orderIdProvisional"] is True
    assert body["reintentable"] is True


@pytest.mark.asyncio
async def test_get_checkout_hides_internal_sales_reconciliation_keys(test_app, mock_service, customer_id):
    mock_service.get_checkout.return_value = Checkout(
        id=uuid.uuid4(),
        cart_id=uuid.uuid4(),
        customer_id=customer_id,
        status="PENDING_PAYMENT",
        summary={"total": 85.0, "_salesPending": True, "_salesSnapshot": {"items": []}},
        total=85.0,
        payment_attempts=0,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=12),
        idempotency_key="idemp-internal",
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.get(f"/api/v1/checkout/{uuid.uuid4()}")
    assert res.status_code == 200
    assert res.json()["summary"] == {"total": 85.0}


@pytest.mark.asyncio
async def test_get_checkout_success(test_app, mock_service, customer_id):
    chk_id = uuid.uuid4()
    mock_service.get_checkout.return_value = Checkout(
        id=chk_id,
        cart_id=uuid.uuid4(),
        customer_id=customer_id,
        status="PENDING_PAYMENT",
        summary={"total": 85.0},
        total=85.0,
        payment_attempts=1,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=12),
        idempotency_key="idemp-2",
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.get(f"/api/v1/checkout/{chk_id}")
        assert res.status_code == 200
        data = res.json()
        assert data["id"] == str(chk_id)
        assert data["intentosRestantes"] == 2


@pytest.mark.asyncio
async def test_process_payment_approved_200(test_app, mock_service, customer_id):
    chk_id = uuid.uuid4()
    attempt = PaymentAttempt(
        id=uuid.uuid4(),
        checkout_id=chk_id,
        idempotency_key="pay-key-1",
        result="APPROVED",
        brand="VISA",
        last4="1111",
        amount=150.0,
        transaction_id="SIM-12345",
    )
    mock_service.process_payment.return_value = attempt
    mock_service.orders.obtener_por_checkout_id.return_value = SimpleNamespace(order_id="PED-1")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            f"/api/v1/checkout/{chk_id}/pago",
            headers={"Idempotency-Key": "pay-key-1"},
            json={
                "numeroTarjeta": "4111 1111 1111 1111",
                "titular": "Diego Dev",
                "vencimiento": "12/28",
                "cvv": "123",
            },
        )
        assert res.status_code == 200
        data = res.json()
        assert data["resultado"] == "APROBADO"
        assert data["marca"] == "VISA"
        assert data["ultimos4"] == "1111"
        assert data["idTransaccion"] == "SIM-12345"
        assert data["orderId"] == "PED-1"
        # Not confirmed until Ventas answers: same fields as the CONFIRMACION_PEDIDO block.
        assert data["estado"] == "PAGO_EN_PROCESO"
        assert data["nuevoEstado"] is None
        assert data["motivo"] is None
        assert data["reembolso"] is None
        assert data["correoEnmascarado"] is None
        assert data["mensaje"] == "Pago recibido. Estamos confirmando tu pedido y te avisaremos por correo."


@pytest.mark.asyncio
async def test_process_payment_rejected_402_with_motivo_and_intentos(test_app, mock_service):
    chk_id = uuid.uuid4()
    mock_service.process_payment.side_effect = CheckoutError(
        "PAGO_RECHAZADO",
        "Tu tarjeta fue rechazada por fondos insuficientes.",
        {"motivo": "FONDOS_INSUFICIENTES", "intentosRestantes": 2},
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            f"/api/v1/checkout/{chk_id}/pago",
            headers={"Idempotency-Key": "pay-key-2"},
            json={
                "numeroTarjeta": "4000 0000 0000 0002",
                "titular": "Diego Fondos",
                "vencimiento": "12/28",
                "cvv": "123",
            },
        )
        assert res.status_code == 402
        data = res.json()
        assert data["code"] == "PAGO_RECHAZADO"
        assert data["motivo"] == "FONDOS_INSUFICIENTES"
        assert data["intentosRestantes"] == 2


@pytest.mark.asyncio
async def test_process_payment_expired_410(test_app, mock_service):
    chk_id = uuid.uuid4()
    mock_service.process_payment.side_effect = CheckoutError(
        "CHECKOUT_EXPIRADO",
        "El checkout venció hace más de 15 minutos",
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            f"/api/v1/checkout/{chk_id}/pago",
            headers={"Idempotency-Key": "pay-key-3"},
            json={
                "numeroTarjeta": "4111 1111 1111 1111",
                "titular": "Diego Dev",
                "vencimiento": "12/28",
                "cvv": "123",
            },
        )
        assert res.status_code == 410
        data = res.json()
        assert data["code"] == "CHECKOUT_EXPIRADO"


@pytest.mark.asyncio
async def test_process_payment_response_derives_resultado_from_attempt(test_app, mock_service):
    chk_id = uuid.uuid4()
    mock_service.process_payment.return_value = PaymentAttempt(
        id=uuid.uuid4(), checkout_id=chk_id, idempotency_key="k", result="REJECTED",
        brand="VISA", last4="1111", amount=10.0,
    )
    mock_service.orders.obtener_por_checkout_id.return_value = None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            f"/api/v1/checkout/{chk_id}/pago",
            headers={"Idempotency-Key": "k"},
            json={"numeroTarjeta": "4111", "titular": "A B", "vencimiento": "12/28", "cvv": "123"},
        )
    assert res.json()["resultado"] == "RECHAZADO"


@pytest.mark.asyncio
async def test_create_checkout_rejects_non_uuid_idempotency_key(test_app, mock_service):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "idemp-1"},
            json=FRONTEND_PAYLOAD,
        )
    assert res.status_code == 400
    assert res.json()["code"] == "VALIDACION"
    assert res.json()["campo"] == "Idempotency-Key"
    mock_service.create_checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_checkout_rejects_uuid_v1_idempotency_key(test_app, mock_service):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "6ba7b810-9dad-11d1-80b4-00c04fd430c8"},
            json=FRONTEND_PAYLOAD,
        )
    assert res.status_code == 400
    assert res.json()["code"] == "VALIDACION"
    mock_service.create_checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_last_document_returns_owner_document_without_caching(test_app, mock_service, customer_id):
    mock_service.get_last_document.return_value = {"tipo": "DNI", "numero": "00000000"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.get("/api/v1/checkout/ultimo-documento")
    assert res.status_code == 200
    assert res.json() == {"tipo": "DNI", "numero": "00000000"}
    assert res.headers["cache-control"] == "no-store"
    mock_service.get_last_document.assert_awaited_once_with(customer_id)
    # The literal path must not be captured by `/checkout/{checkout_id}`.
    mock_service.get_checkout.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_last_document_404_without_completed_purchase(test_app, mock_service):
    mock_service.get_last_document.side_effect = CheckoutError("SIN_COMPRA_COMPLETADA", "Sin compra")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_app), base_url="http://test") as client:
        res = await client.get("/api/v1/checkout/ultimo-documento")
    assert res.status_code == 404
    assert res.json()["code"] == "SIN_COMPRA_COMPLETADA"
    assert res.headers["cache-control"] == "no-store"
    assert "numero" not in res.json()


@pytest.mark.asyncio
async def test_get_last_document_requires_session(mock_service):
    app = FastAPI()
    register_problem_handlers(app)

    async def _anonymous():
        return None

    app.dependency_overrides[get_caller_identity] = _anonymous
    app.include_router(create_checkout_router(lambda: mock_service), prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get("/api/v1/checkout/ultimo-documento")
    assert res.status_code == 401
    assert res.json()["code"] == "REQUIERE_SESION"
    mock_service.get_last_document.assert_not_awaited()
