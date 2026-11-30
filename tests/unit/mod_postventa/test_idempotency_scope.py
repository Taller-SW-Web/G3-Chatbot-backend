"""Idempotency replays are scoped to the calling customer (SEC-02, issue #286).

`return_ref`/`claim_ref` are unique by `Idempotency-Key` only, so a shared key
between two customers used to reach the other tenant's reference. The channel
now answers `404 RECURSO_NO_ENCONTRADO` (indistinguishable from an unknown key)
and never calls Ventas Postventa with the caller's token for that row.
"""
import uuid
from typing import Any

import anyio
import pytest

from src.modules.mod_postventa.adapters.fake_postventa import FakePostventaPort
from src.modules.mod_postventa.application.postventa_dto import PostventaError
from src.modules.mod_postventa.application.postventa_service import PostventaService
from src.shared.infrastructure.fakes.fake_ventas import FakeSalesPort
from tests.helpers.ventas_orders import deliver

ALICE = uuid.UUID("11111111-1111-1111-1111-111111111111")
BOB = uuid.UUID("22222222-2222-2222-2222-222222222222")
ALICE_TOKEN = f"fake-access-{ALICE}"
BOB_TOKEN = f"fake-access-{BOB}"


class MemoryRefs:
    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    async def guardar(self, row):
        self.rows[row.idempotency_key] = row
        return row

    async def obtener_por_idempotency_key(self, key):
        return self.rows.get(key)


class _CountingPostventa(FakePostventaPort):
    """Counts the calls that would create something in G5."""

    def __init__(self) -> None:
        super().__init__()
        self.return_calls = 0
        self.claim_calls = 0

    async def create_return(self, *args, **kwargs):
        self.return_calls += 1
        return await super().create_return(*args, **kwargs)

    async def create_claim(self, *args, **kwargs):
        self.claim_calls += 1
        return await super().create_claim(*args, **kwargs)


class _CountingSales(FakeSalesPort):
    def __init__(self) -> None:
        super().__init__()
        self.order_reads = 0

    async def get_customer_order(self, *args, **kwargs):
        self.order_reads += 1
        return await super().get_customer_order(*args, **kwargs)


def _service() -> tuple[PostventaService, _CountingPostventa, _CountingSales]:
    port = _CountingPostventa()
    sales = _CountingSales()
    service = PostventaService(
        postventa=port,
        sales=sales,
        claim_refs=MemoryRefs(),
        return_refs=MemoryRefs(),
    )
    return service, port, sales


async def _delivered_order(sales: FakeSalesPort, customer: uuid.UUID, key: str) -> dict[str, Any]:
    order = await sales.create_order(
        {
            "canal": "CHATBOT",
            "contacto": {"clienteId": str(customer), "nombreCompleto": "Ana"},
            "items": [{"productoId": "P-1", "sku": "SKU-1", "cantidad": 1, "precioUnitario": 10}],
            "envio": {"distrito": "Miraflores", "costo": 0},
            "pago": {"total": 10},
        },
        idempotency_key=key,
    )
    deliver(sales, order["pedidoId"])
    return order


def _return_payload(order_id: str) -> dict[str, Any]:
    return {
        "pedidoId": order_id,
        "tipo": "CAMBIO",
        "motivo": "TALLA_INCORRECTA",
        "items": [{"productoId": "P-1", "cantidad": 1}],
        "evidencias": [],
    }


def _claim_payload(order_id: str) -> dict[str, Any]:
    return {
        "pedidoId": order_id,
        "tipo": "RECLAMO",
        "motivo": "PRODUCTO_DEFECTUOSO_O_INCORRECTO",
        "detalle": "La suela se despegó al primer uso.",
        "consumidor": {
            "nombreCompleto": "Ana",
            "documento": "72458912",
            "email": "ana@example.com",
            "telefono": "+51999888777",
        },
    }


# -- returns -----------------------------------------------------------------------


def test_return_replay_with_the_same_key_and_customer_is_idempotent():
    service, port, sales = _service()
    order = anyio.run(_delivered_order, sales, ALICE, "order-alice-replay")
    payload = _return_payload(order["pedidoId"])

    async def run():
        first = await service.create_return(
            customer_id=ALICE, holder_token=ALICE_TOKEN, payload=payload,
            idempotency_key="same-key-return",
        )
        second = await service.create_return(
            customer_id=ALICE, holder_token=ALICE_TOKEN, payload=payload,
            idempotency_key="same-key-return",
        )
        return first, second

    first, second = anyio.run(run)

    assert first["devolucionId"] == second["devolucionId"]
    assert port.return_calls == 1
    assert len(port.returns) == 1


def test_return_replay_with_another_customers_key_is_404_and_skips_g5():
    service, port, sales = _service()
    alice_order = anyio.run(_delivered_order, sales, ALICE, "order-alice-foreign-key")
    bob_order = anyio.run(_delivered_order, sales, BOB, "order-bob-foreign-key")
    key = "shared-key-return"

    alice_return = anyio.run(
        lambda: service.create_return(
            customer_id=ALICE, holder_token=ALICE_TOKEN,
            payload=_return_payload(alice_order["pedidoId"]), idempotency_key=key,
        )
    )
    reads_before = sales.order_reads

    with pytest.raises(PostventaError) as exc:
        anyio.run(
            lambda: service.create_return(
                customer_id=BOB, holder_token=BOB_TOKEN,
                payload=_return_payload(bob_order["pedidoId"]), idempotency_key=key,
            )
        )

    assert exc.value.code == "RECURSO_NO_ENCONTRADO"
    # Same body as an unknown key: no id, state or owner of the other customer.
    assert exc.value.extra == {}
    assert alice_return["devolucionId"] not in str(exc.value)
    assert port.return_calls == 1
    assert len(port.returns) == 1
    # The foreign key aborts before the eligibility read and before the draft.
    assert sales.order_reads == reads_before


# -- claims ------------------------------------------------------------------------


def test_claim_replay_with_the_same_key_and_customer_is_idempotent():
    service, port, sales = _service()
    order = anyio.run(_delivered_order, sales, ALICE, "order-alice-claim-replay")
    payload = _claim_payload(order["pedidoId"])

    async def run():
        first = await service.create_claim(
            customer_id=ALICE, holder_token=ALICE_TOKEN, payload=payload,
            idempotency_key="same-key-claim",
        )
        second = await service.create_claim(
            customer_id=ALICE, holder_token=ALICE_TOKEN, payload=payload,
            idempotency_key="same-key-claim",
        )
        return first, second

    first, second = anyio.run(run)

    assert first["codigoSeguimiento"] == second["codigoSeguimiento"]
    assert port.claim_calls == 1
    assert len(port.claims) == 1


def test_claim_replay_with_another_customers_key_is_404_and_skips_g5():
    service, port, sales = _service()
    alice_order = anyio.run(_delivered_order, sales, ALICE, "order-alice-claim-key")
    bob_order = anyio.run(_delivered_order, sales, BOB, "order-bob-claim-key")
    key = "shared-key-claim"

    alice_claim = anyio.run(
        lambda: service.create_claim(
            customer_id=ALICE, holder_token=ALICE_TOKEN,
            payload=_claim_payload(alice_order["pedidoId"]), idempotency_key=key,
        )
    )
    reads_before = sales.order_reads

    with pytest.raises(PostventaError) as exc:
        anyio.run(
            lambda: service.create_claim(
                customer_id=BOB, holder_token=BOB_TOKEN,
                payload=_claim_payload(bob_order["pedidoId"]), idempotency_key=key,
            )
        )

    assert exc.value.code == "RECURSO_NO_ENCONTRADO"
    assert exc.value.extra == {}
    assert alice_claim["codigoSeguimiento"] not in str(exc.value)
    assert port.claim_calls == 1
    assert len(port.claims) == 1
    assert sales.order_reads == reads_before
