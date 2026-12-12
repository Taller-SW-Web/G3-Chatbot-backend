"""Desglose del descuento del carrito: ofertas/promociones vs cupón (SPEC-13)."""
import pytest

from src.modules.mod_cart.application.manage_cart_use_case import ManageCartUseCase
from tests.fakes.fake_commerce import FakeCarts, FakeConversationContext, FakeInventoryPort, FakeItems, FakeUow
from tests.unit.mod_cart.test_coupon_use_case import (
    PRECIO,
    SKU,
    CouponAttempts,
    _G6ContractCatalog,
    caller,
    con_linea,
)

OFERTA = "49.10"
CUPON_SOLO = "17.99"
TOTAL_DESCUENTO = "67.09"


def _use_case(catalog):
    carts, items = FakeCarts(), FakeItems()
    use_case = ManageCartUseCase(
        carts, items, catalog, FakeInventoryPort({SKU: "DISPONIBLE"}),
        FakeConversationContext(), FakeUow(), coupon_attempts=CouponAttempts(),
    )
    return use_case, carts, items


def _catalog_con_oferta_y_cupon():
    return _G6ContractCatalog(auto_discount=OFERTA, with_coupon={
        "discount_amount": TOTAL_DESCUENTO, "result_amount": f"{PRECIO - float(TOTAL_DESCUENTO):.2f}",
        "promotion_id": "promo-cupon", "reason": None,
    })


@pytest.mark.asyncio
async def test_cupon_y_oferta_se_desglosan_en_dos_entradas_sin_cambiar_el_total():
    use_case, carts, items = _use_case(_catalog_con_oferta_y_cupon())
    cart = await con_linea(carts, items)

    resultado = await use_case.apply_coupon(caller(), None, codigo="CATALOGO10")

    datos = resultado["bloques"][0]["datos"]
    assert datos["descuentos"] == [
        {"nombre": "Ofertas", "monto": float(OFERTA), "tipo": "PROMOCION"},
        {"nombre": "Cupón CATALOGO10", "monto": float(CUPON_SOLO), "tipo": "CUPON"},
    ]
    assert sum(d["monto"] for d in datos["descuentos"]) == pytest.approx(float(TOTAL_DESCUENTO))
    assert datos["total"] == pytest.approx(PRECIO - float(TOTAL_DESCUENTO), abs=0.001)
    assert datos["subtotal"] == pytest.approx(PRECIO)
    snapshot = carts.rows[cart.id].totals_snapshot
    assert sum(float(d["amount"]) for d in snapshot["descuentos"]) == pytest.approx(float(TOTAL_DESCUENTO))
    assert float(snapshot["total"]) == pytest.approx(PRECIO - float(TOTAL_DESCUENTO), abs=0.001)


@pytest.mark.asyncio
async def test_apply_coupon_devuelve_solo_el_ahorro_del_cupon():
    use_case, carts, items = _use_case(_catalog_con_oferta_y_cupon())
    await con_linea(carts, items)

    resultado = await use_case.apply_coupon(caller(), None, codigo="CATALOGO10")

    assert resultado["cupon"]["descuento"] == pytest.approx(float(CUPON_SOLO))


@pytest.mark.asyncio
async def test_sin_cupon_las_entradas_son_promocion_y_la_oferta_se_llama_ofertas():
    use_case, carts, items = _use_case(_catalog_con_oferta_y_cupon())
    await con_linea(carts, items)

    vista = await use_case.view(caller(), None)

    assert vista["bloques"][0]["datos"]["descuentos"] == [
        {"nombre": "Ofertas", "monto": float(OFERTA), "tipo": "PROMOCION"},
    ]


@pytest.mark.asyncio
async def test_cupon_que_no_suma_nada_deja_solo_las_promociones():
    catalog = _G6ContractCatalog(auto_discount=OFERTA, with_coupon={
        "discount_amount": OFERTA, "result_amount": f"{PRECIO - float(OFERTA):.2f}",
        "promotion_id": "promo-auto", "reason": None,
    })
    use_case, carts, items = _use_case(catalog)
    cart = await con_linea(carts, items)
    await carts.set_coupon(cart.id, "CATALOGO10")

    vista = await use_case.view(caller(), None)

    datos = vista["bloques"][0]["datos"]
    assert datos["descuentos"] == [
        {"nombre": "Ofertas", "monto": float(OFERTA), "tipo": "PROMOCION"},
    ]
    assert all(d["tipo"] != "CUPON" for d in datos["descuentos"])


@pytest.mark.asyncio
async def test_si_falla_la_evaluacion_sin_cupon_queda_una_sola_entrada_de_cupon():
    catalog = _catalog_con_oferta_y_cupon()
    original = catalog.evaluate_promotions

    async def evaluar(lines, *, coupon_code=None, **kwargs):
        if coupon_code is None:
            raise RuntimeError("G6 caído")
        return await original(lines, coupon_code=coupon_code, **kwargs)

    catalog.evaluate_promotions = evaluar
    use_case, carts, items = _use_case(catalog)
    cart = await con_linea(carts, items)
    await carts.set_coupon(cart.id, "CATALOGO10")

    vista = await use_case.view(caller(), None)

    datos = vista["bloques"][0]["datos"]
    assert vista["code"] == "OK"
    assert datos["descuentos"] == [
        {"nombre": "Cupón CATALOGO10", "monto": float(TOTAL_DESCUENTO), "tipo": "CUPON"},
    ]
    assert datos["total"] == pytest.approx(PRECIO - float(TOTAL_DESCUENTO), abs=0.001)
