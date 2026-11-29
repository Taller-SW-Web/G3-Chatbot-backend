"""SPEC-21 return eligibility before G5: titular, `ENTREGADO`, 7 días y evidencia (#284).

Cada caso comprueba dos cosas: el código de error del canal y que G5 **no**
recibió la llamada (`port.returns` sigue vacío).
"""
from datetime import datetime, timedelta, timezone
from typing import Any

import anyio
import pytest

from src.modules.mod_postventa.adapters.fake_postventa import FakePostventaPort
from src.modules.mod_postventa.application.postventa_dto import PostventaError
from src.modules.mod_postventa.application.postventa_service import PostventaService
from src.shared.domain.module_errors import ModuleUnavailableError
from src.shared.infrastructure.fakes.fake_ventas import FakeSalesPort
from tests.helpers.ventas_orders import deliver

CUSTOMER = "11111111-1111-1111-1111-111111111111"
HOLDER = f"fake-access-{CUSTOMER}"
OTHER_CUSTOMER = "22222222-2222-2222-2222-222222222222"
NOW = datetime(2026, 11, 29, 15, 0, tzinfo=timezone.utc)


class MemoryRefs:
    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    async def guardar(self, row):
        self.rows[row.idempotency_key] = row
        return row

    async def obtener_por_idempotency_key(self, key):
        return self.rows.get(key)


def _service(sales: FakeSalesPort | None = None) -> tuple[PostventaService, FakePostventaPort]:
    port = FakePostventaPort()
    service = PostventaService(
        postventa=port,
        sales=sales or FakeSalesPort(),
        return_refs=MemoryRefs(),
        clock=lambda: NOW,
    )
    return service, port


async def _create_order(sales: FakeSalesPort, customer: str = CUSTOMER, key: str = "order-eligibility"):
    return await sales.create_order(
        {
            "canal": "CHATBOT",
            "contacto": {"clienteId": customer, "nombreCompleto": "Ana"},
            "items": [{"productoId": "P-1", "sku": "SKU-1", "cantidad": 1, "precioUnitario": 10}],
            "envio": {"distrito": "Miraflores", "costo": 0},
            "pago": {"total": 10},
        },
        idempotency_key=key,
    )


def _payload(
    order_id: str,
    *,
    motivo: str = "TALLA_INCORRECTA",
    evidencias: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "pedidoId": order_id,
        "tipo": "CAMBIO",
        "motivo": motivo,
        "items": [{"productoId": "P-1", "cantidad": 1}],
        "evidencias": list(evidencias or []),
    }


def _create_return(service: PostventaService, payload: dict[str, Any], key: str) -> dict[str, Any]:
    return anyio.run(
        lambda: service.create_return(
            customer_id=CUSTOMER,
            holder_token=HOLDER,
            payload=payload,
            idempotency_key=key,
        )
    )


def test_foreign_order_is_404_and_g5_is_not_called():
    service, port = _service()
    foreign = anyio.run(
        lambda: _create_order(service._sales, OTHER_CUSTOMER, "order-foreign")
    )

    with pytest.raises(PostventaError) as exc:
        _create_return(service, _payload(foreign["pedidoId"]), "return-foreign")

    assert exc.value.code == "RECURSO_NO_ENCONTRADO"
    assert port.returns == {}


def test_unknown_order_is_404_and_g5_is_not_called():
    service, port = _service()

    with pytest.raises(PostventaError) as exc:
        _create_return(service, _payload("PED-2026-99999"), "return-unknown")

    assert exc.value.code == "RECURSO_NO_ENCONTRADO"
    assert port.returns == {}


@pytest.mark.parametrize("estado", ["CREADO", "PAGADO", "EN_PREPARACION", "DESPACHADO", "ANULADO"])
def test_order_not_delivered_is_409_and_g5_is_not_called(estado: str):
    service, port = _service()
    order = anyio.run(lambda: _create_order(service._sales, key=f"order-{estado}"))
    service._sales.orders[order["pedidoId"]]["estado"] = estado

    with pytest.raises(PostventaError) as exc:
        _create_return(service, _payload(order["pedidoId"]), f"return-{estado}")

    assert exc.value.code == "PEDIDO_NO_ENTREGADO"
    assert port.returns == {}


def test_delivery_older_than_seven_days_is_400_and_g5_is_not_called():
    service, port = _service()
    order = anyio.run(lambda: _create_order(service._sales, key="order-old"))
    deliver(service._sales, order["pedidoId"], at=NOW - timedelta(days=7, seconds=1))

    with pytest.raises(PostventaError) as exc:
        _create_return(service, _payload(order["pedidoId"]), "return-old")

    assert exc.value.code == "PLAZO_VENCIDO"
    assert port.returns == {}


def test_delivery_exactly_seven_days_ago_is_still_eligible():
    service, port = _service()
    order = anyio.run(lambda: _create_order(service._sales, key="order-boundary"))
    deliver(service._sales, order["pedidoId"], at=NOW - timedelta(days=7))

    detail = _create_return(service, _payload(order["pedidoId"]), "return-boundary")

    assert detail["devolucionId"].startswith("DEV-")
    assert len(port.returns) == 1


def test_delivery_without_a_usable_timestamp_defers_to_g5():
    """No `ENTREGADO` timestamp: the channel cannot prove the window, G5 decides."""
    service, port = _service()
    order = anyio.run(lambda: _create_order(service._sales, key="order-no-date"))
    stored = service._sales.orders[order["pedidoId"]]
    stored["estado"] = "ENTREGADO"
    # The milestone exists but Ventas publishes no usable instant for it.
    stored["historialEstados"].append(
        {"estado": "ENTREGADO", "fecha": None, "actor": "DESPACHO", "motivo": None}
    )

    detail = _create_return(service, _payload(order["pedidoId"]), "return-no-date")

    assert detail["devolucionId"].startswith("DEV-")
    assert len(port.returns) == 1


def test_defect_reason_without_evidence_is_400_and_g5_is_not_called():
    service, port = _service()
    order = anyio.run(lambda: _create_order(service._sales, key="order-defect"))
    deliver(service._sales, order["pedidoId"], at=NOW - timedelta(days=1))

    with pytest.raises(PostventaError) as exc:
        _create_return(
            service,
            _payload(order["pedidoId"], motivo="PRODUCTO_DEFECTUOSO"),
            "return-defect",
        )

    assert exc.value.code == "EVIDENCIA_REQUERIDA"
    assert port.returns == {}


def test_defect_reason_with_evidence_is_registered():
    service, port = _service()
    order = anyio.run(lambda: _create_order(service._sales, key="order-defect-evidence"))
    deliver(service._sales, order["pedidoId"], at=NOW - timedelta(days=1))

    detail = _create_return(
        service,
        _payload(
            order["pedidoId"],
            motivo="PRODUCTO_DEFECTUOSO",
            evidencias=[{"tipo": "IMAGEN", "url": "https://g5.example/ev-1.jpg"}],
        ),
        "return-defect-evidence",
    )

    assert detail["devolucionId"].startswith("DEV-")
    assert detail["motivo"] == "PRODUCTO_DEFECTUOSO"
    assert len(port.returns) == 1


@pytest.mark.parametrize(
    "motivo", ["TALLA_INCORRECTA", "NO_ERA_LO_QUE_ESPERABA", "YA_NO_LO_QUIERO", "OTRO"]
)
def test_reasons_without_a_defect_do_not_require_evidence(motivo: str):
    service, port = _service()
    order = anyio.run(lambda: _create_order(service._sales, key=f"order-{motivo}"))
    deliver(service._sales, order["pedidoId"], at=NOW - timedelta(days=2))

    detail = _create_return(service, _payload(order["pedidoId"], motivo=motivo), f"return-{motivo}")

    assert detail["devolucionId"].startswith("DEV-")
    assert len(port.returns) == 1


def test_ventas_failure_while_checking_eligibility_is_503_and_g5_is_not_called():
    class _DownSales(FakeSalesPort):
        async def get_customer_order(self, *args, **kwargs):
            raise ModuleUnavailableError("ventas", "HTTP 503")

    service, port = _service(_DownSales())

    with pytest.raises(PostventaError) as exc:
        _create_return(service, _payload("PED-2026-00001"), "return-sales-down")

    assert exc.value.code == "SERVICIO_NO_DISPONIBLE"
    assert port.returns == {}


def test_missing_order_id_is_a_validation_error_without_calling_ventas():
    service, port = _service()

    with pytest.raises(PostventaError) as exc:
        _create_return(service, _payload(""), "return-no-order")

    assert exc.value.code == "VALIDACION"
    assert port.returns == {}
