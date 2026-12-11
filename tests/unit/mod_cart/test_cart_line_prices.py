"""Line prices reconcile with the cart totals (gestion-carrito Req. 3).

The fixtures are the real G6 payloads already used by ``tests/contract``: the
bulk price row of ``SKU-AUR-01`` (129.90 -> 109.90) and the promotion
evaluation of that same cart (original 129.90, discount 20.00, result 109.90).
Pairing them here proves the line and the total charge the same price; the
shapes are not fabricated.
"""
from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from src.modules.mod_cart.application.manage_cart_use_case import ManageCartUseCase
from src.modules.mod_catalog.adapters.fake_products import FakeCatalogPort
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.domain.module_errors import ModuleUnavailableError
from tests.fakes.fake_commerce import (
    FakeCarts,
    FakeConversationContext,
    FakeInventoryPort,
    FakeItems,
    FakeUow,
)

CUSTOMER_ID = uuid.uuid4()
FIXTURES = (
    Path(__file__).resolve().parents[2] / "contract" / "mod_catalog" / "fixtures"
)


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class PromotionFixtureCatalog(FakeCatalogPort):
    """Fake catalog that answers promotions with a captured G6 fixture."""

    def __init__(self, *, prices, evaluation, error=None):
        super().__init__(prices=prices)
        self._evaluation = evaluation
        self._error = error
        self.evaluated: list[list[dict]] = []

    async def evaluate_promotions(
        self, lines, *, channel_id="CHATBOT", coupon_code=None,
        customer_ref=None, correlation_id=None,
    ):
        self.evaluated.append([dict(line) for line in lines])
        if self._error is not None:
            raise self._error
        return dict(self._evaluation)


async def cart_view_for(catalog, sku, *, unit_price_ref, quantity=1):
    carts, items, uow = FakeCarts(), FakeItems(), FakeUow()
    use_case = ManageCartUseCase(
        carts, items, catalog, FakeInventoryPort({sku: "DISPONIBLE"}),
        FakeConversationContext(), uow,
    )
    cart = await carts.crear_para_cliente(CUSTOMER_ID)
    await items.agregar(
        cart_id=cart.id, product_id="prod-aur", sku=sku,
        name="Auriculares", quantity=quantity, unit_price_ref=unit_price_ref,
    )
    view = await use_case.view(CallerIdentity(customer_id=CUSTOMER_ID), None)
    return carts, cart, view["bloques"][0]["datos"]


def offer_fixtures() -> tuple[dict, dict]:
    price_row = load_fixture("g6_precios.json")["items"][0]
    evaluation = load_fixture("g6_promocion_evaluacion.json")
    return price_row, evaluation


@pytest.mark.asyncio
async def test_offer_line_price_matches_what_the_cart_total_charges():
    """A valid offer is the price of the line *and* the price of the total."""
    price_row, evaluation = offer_fixtures()
    catalog = PromotionFixtureCatalog(
        prices={price_row["sku"]: price_row}, evaluation=evaluation,
    )

    carts, cart, datos = await cart_view_for(
        catalog, price_row["sku"], unit_price_ref=price_row["precio_regular"],
    )
    [linea] = datos["lineas"]

    assert catalog.evaluated == [[{"sku": price_row["sku"], "quantity": 1}]]
    assert linea["precio"] == linea["precio_regular"] == pytest.approx(129.9)
    assert linea["precio_final"] == pytest.approx(109.9)
    assert linea["ahorro_pct"] == 15
    assert linea["oferta_hasta"] is None
    # Subtotal is the regular price; the single evaluation brings the offer.
    assert datos["subtotal"] == pytest.approx(
        linea["precio_regular"] * linea["cantidad"]
    )
    [descuento] = datos["descuentos"]
    assert descuento["monto"] == pytest.approx(20.0)
    # No "109.90 on the line, 129.90 charged": both agree with the fixtures.
    assert datos["total"] == pytest.approx(
        linea["precio_final"] * linea["cantidad"]
    )
    assert datos["total"] == pytest.approx(datos["subtotal"] - descuento["monto"])
    snapshot = carts.rows[cart.id].totals_snapshot
    assert snapshot["promociones_ok"] is True
    assert Decimal(snapshot["subtotal"]) == Decimal("129.90")
    assert Decimal(snapshot["total"]) == Decimal("109.90")


@pytest.mark.asyncio
async def test_offer_extras_fall_back_to_regular_when_promotions_are_unavailable():
    """`precio_final` is informational: the total always charges what it says."""
    price_row, evaluation = offer_fixtures()
    catalog = PromotionFixtureCatalog(
        prices={price_row["sku"]: price_row}, evaluation=evaluation,
        error=ModuleUnavailableError("products"),
    )

    _, _, datos = await cart_view_for(
        catalog, price_row["sku"], unit_price_ref=price_row["precio_regular"],
    )
    [linea] = datos["lineas"]

    assert datos["promociones_ok"] is False
    assert linea["precio"] == linea["precio_regular"] == pytest.approx(129.9)
    assert linea["precio_final"] == pytest.approx(129.9)
    assert linea["ahorro_pct"] is None
    assert linea["oferta_hasta"] is None
    assert datos["subtotal"] == datos["total"] == pytest.approx(129.9)
    assert "No pudimos calcular promociones en este momento" in datos["avisos"]
    assert "El checkout queda bloqueado hasta calcular promociones." in datos["avisos"]
