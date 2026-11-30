"""Shaping helpers for the in-memory Ventas adapter used by unit tests.

`FakeSalesPort.create_order` returns a `CREADO` order; return/CSAT tests need
an order that Ventas would report as `ENTREGADO`, with the delivery milestone
in `historialEstados` (the field G5 publishes and the service reads).
"""
from datetime import datetime, timedelta, timezone
from typing import Any

from src.shared.infrastructure.fakes.fake_ventas import FakeSalesPort

DELIVERY_ACTOR = "DESPACHO"


def deliver(
    sales: FakeSalesPort,
    order_id: str,
    *,
    at: datetime | None = None,
    days_ago: float = 0,
) -> dict[str, Any]:
    """Marks a fake order as `ENTREGADO` at `at` (or `days_ago` days before now)."""
    order = sales.orders[order_id]
    delivered_at = at or (datetime.now(timezone.utc) - timedelta(days=days_ago))
    order["estado"] = "ENTREGADO"
    order["historialEstados"].append(
        {
            "estado": "ENTREGADO",
            "fecha": delivered_at.isoformat(),
            "actor": DELIVERY_ACTOR,
            "motivo": None,
        }
    )
    return order
