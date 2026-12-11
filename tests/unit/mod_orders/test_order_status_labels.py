"""Customer-facing status labels never expose raw timestamps (backend#336).

The client renders `historial[].fecha` in Lima, so the backend keeps the date in
the milestone but labels the state with its published name only.
"""

import re
from typing import Any

import anyio
import pytest

from src.modules.mod_orders.application.orders_service import OrdersService
from src.modules.mod_orders.domain.status_mapper import (
    DISPATCH_STATUS_LABELS,
    SALES_STATUS_LABELS,
    map_order_status_label,
)

CUSTOMER_ID = "11111111-1111-1111-1111-111111111111"
ISO_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?")


class HistorySales:
    """Ventas detail whose last milestone is `ANULADO` with a configurable date."""

    def __init__(self, cancelled_at: Any = "2026-12-09T22:49:15.039464Z"):
        self.cancelled_at = cancelled_at

    async def get_customer_order(self, order_id, holder_token, *, correlation_id=None):
        milestone: dict[str, Any] = {
            "estado": "ANULADO",
            "actor": "SISTEMA_PRODUCTOS",
            "motivo": "STOCK_NO_DISPONIBLE",
        }
        if self.cancelled_at is not None:
            milestone["fecha"] = self.cancelled_at
        return {
            "pedidoId": order_id,
            "canal": "CHATBOT",
            "estado": "ANULADO",
            "contacto": {"clienteId": CUSTOMER_ID},
            "total": 129.9,
            "moneda": "PEN",
            "pago": {"total": 129.9, "moneda": "PEN", "estado": "CONFIRMADO"},
            "envio": {"distrito": "Miraflores"},
            "items": [],
            "fechaCreacion": "2026-12-09T22:40:00Z",
            "historialEstados": [
                {
                    "estado": "CREADO",
                    "fecha": "2026-12-09T22:40:00Z",
                    "actor": "CANAL_CHATBOT",
                    "motivo": "Registro",
                },
                milestone,
            ],
        }


class DeliveredSales(HistorySales):
    """Ventas detail already delivered; its milestone date is a raw ISO timestamp."""

    async def get_customer_order(self, order_id, holder_token, *, correlation_id=None):
        order = await super().get_customer_order(order_id, holder_token)
        order["estado"] = "ENTREGADO"
        order["historialEstados"][-1] = {
            "estado": "ENTREGADO",
            "fecha": "2026-12-09T22:49:15.039464Z",
            "actor": "SISTEMA_LOGISTICA",
            "motivo": "Entrega",
        }
        return order


def _detail(sales: HistorySales) -> dict[str, Any]:
    service = OrdersService(notifications=None, sales_client=sales)  # type: ignore[arg-type]
    return anyio.run(lambda: service.get_order_detail(CUSTOMER_ID, "PED-2026-00001", holder_token="t"))


def _tracking(sales: HistorySales) -> dict[str, Any]:
    service = OrdersService(notifications=None, sales_client=sales)  # type: ignore[arg-type]
    return anyio.run(lambda: service.get_order_tracking(CUSTOMER_ID, "PED-2026-00001", holder_token="t"))


@pytest.mark.parametrize(
    "cancelled_at",
    [
        "2026-12-09T22:49:15.039464Z",
        "2026-12-09T22:49:15Z",
        "2026-12-09T22:49:15-05:00",
    ],
)
def test_cancelled_detail_labels_the_state_without_the_iso_timestamp(cancelled_at: str) -> None:
    detail = _detail(HistorySales(cancelled_at))

    assert detail["estadoEtiqueta"] == "Anulado"
    assert [milestone["etiqueta"] for milestone in detail["historial"]] == [
        "Pendiente de pago",
        "Anulado",
    ]
    assert not ISO_TIMESTAMP.search(detail["estadoEtiqueta"])
    # The raw date stays in the milestone so the client can format it in Lima.
    assert detail["historial"][-1]["fecha"] == cancelled_at


@pytest.mark.parametrize("cancelled_at", [None, "", "no-es-fecha"])
def test_cancelled_detail_without_a_usable_date_still_labels_the_state(cancelled_at: Any) -> None:
    detail = _detail(HistorySales(cancelled_at))

    assert detail["estadoEtiqueta"] == "Anulado"
    assert detail["historial"][-1]["etiqueta"] == "Anulado"


def test_cancelled_tracking_labels_the_state_without_the_iso_timestamp() -> None:
    tracking = _tracking(HistorySales())

    assert tracking["estado"] == "ANULADO"
    assert tracking["estadoEtiqueta"] == "Anulado"
    assert not ISO_TIMESTAMP.search(tracking["estadoEtiqueta"])


def test_delivered_detail_labels_the_state_without_the_iso_timestamp() -> None:
    detail = _detail(DeliveredSales())

    assert detail["estadoEtiqueta"] == "Entregado"
    assert detail["historial"][-1]["etiqueta"] == "Entregado"
    assert not ISO_TIMESTAMP.search(detail["estadoEtiqueta"])


def test_no_order_or_dispatch_label_contains_an_iso_timestamp() -> None:
    labels = [map_order_status_label(status) for status in SALES_STATUS_LABELS]
    labels += [map_order_status_label("DESPACHADO", dispatch) for dispatch in DISPATCH_STATUS_LABELS]
    labels += [map_order_status_label("ENTREGADO", "EN_CAMINO"), map_order_status_label("ANULADO")]

    assert labels
    assert [label for label in labels if ISO_TIMESTAMP.search(label)] == []
