"""Cupones del carrito (`SPEC-13`): aplicar, reemplazar, quitar y límite de fallos.

Sin red ni base de datos: los repositorios y Productos son fakes. El caso de uso
valida el cupón contra `evaluar_promociones` (sin consumirlo) y persiste el
código; el consumo ocurre recién cuando Ventas confirma el pedido.
"""
import uuid

import pytest
from fastapi.testclient import TestClient

from src.infrastructure.main import create_app
from src.modules.mod_cart.application.coupon_attempts import LIMITE_FALLOS, CouponAttempts
from src.modules.mod_cart.application.manage_cart_use_case import CartError, ManageCartUseCase
from src.modules.mod_cart.module import provide_cart_service
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.infrastructure.http.dependencies.caller_identity import get_caller_identity
from tests.fakes.fake_commerce import (
    FakeCartRow,
    FakeCarts,
    FakeCatalogPort,
    FakeConversationContext,
    FakeInventoryPort,
    FakeItems,
    FakeRow,
    FakeUow,
)

CUSTOMER_ID = uuid.uuid4()
SKU = "NIK-REV7-42-NEG"
PRECIO = 279.9
CUPON = "SPORT10"  # el fake de Productos descuenta 10 %
DESCUENTO = round(PRECIO * 0.1, 2)


def make_use_case(attempts=None):
    carts, items = FakeCarts(), FakeItems()
    use_case = ManageCartUseCase(
        carts,
        items,
        FakeCatalogPort(),
        FakeInventoryPort({SKU: "DISPONIBLE"}),
        FakeConversationContext(),
        FakeUow(),
        coupon_attempts=attempts,
    )
    return use_case, carts, items


async def con_linea(carts, items):
    cart = await carts.crear_para_cliente(CUSTOMER_ID)
    await items.agregar(
        cart_id=cart.id,
        product_id="prod-1",
        sku=SKU,
        name="Zapatilla Runner",
        quantity=1,
        unit_price_ref=PRECIO,
    )
    return cart


def caller() -> CallerIdentity:
    return CallerIdentity(customer_id=CUSTOMER_ID)


@pytest.mark.asyncio
async def test_aplica_un_cupon_valido_y_recalcula_el_total():
    use_case, carts, items = make_use_case()
    cart = await con_linea(carts, items)

    resultado = await use_case.apply_coupon(caller(), None, codigo=" sport10 ")

    assert resultado["cupon"]["codigo"] == CUPON
    datos = resultado["bloques"][0]["datos"]
    descuento = resultado["cupon"]["descuento"]
    assert descuento > 0
    # El desglose separa la oferta de precio del ahorro propio del cupón.
    assert [(d["nombre"], d["tipo"]) for d in datos["descuentos"]] == [
        ("Ofertas", "PROMOCION"), (f"Cupón {CUPON}", "CUPON"),
    ]
    assert datos["descuentos"][1]["monto"] == descuento
    assert datos["total"] == pytest.approx(
        datos["subtotal"] - sum(d["monto"] for d in datos["descuentos"]), abs=0.01
    )
    assert carts.rows[cart.id].coupon_code == CUPON


@pytest.mark.asyncio
async def test_rechaza_un_cupon_invalido_con_motivo():
    use_case, carts, items = make_use_case()
    await con_linea(carts, items)

    with pytest.raises(CartError) as exc:
        await use_case.apply_coupon(caller(), None, codigo="NO-EXISTE")

    assert exc.value.code == "CUPON_INVALIDO"
    assert exc.value.data["motivo"] == "INEXISTENTE"
    assert exc.value.detail == "El cupón no es válido."


class _G6ContractCatalog(FakeCatalogPort):
    """`POST /promociones/evaluar` exactly as Productos publishes it: no `coupon_applied`."""

    def __init__(self, *, with_coupon: dict, auto_discount: str = "0.00") -> None:
        super().__init__()
        self._with_coupon = with_coupon
        self._auto_discount = auto_discount

    async def evaluate_promotions(self, lines, *, channel_id="CHATBOT", coupon_code=None,
                                  customer_ref=None, correlation_id=None):
        base = {"currency": "PEN", "original_amount": f"{PRECIO:.2f}"}
        if coupon_code is None:
            discount = self._auto_discount
            return {**base, "discount_amount": discount,
                    "result_amount": f"{PRECIO - float(discount):.2f}",
                    "promotion_id": "promo-auto" if float(discount) else None, "reason": None}
        return {**base, **self._with_coupon}


def make_g6_use_case(catalog):
    carts, items = FakeCarts(), FakeItems()
    use_case = ManageCartUseCase(
        carts, items, catalog, FakeInventoryPort({SKU: "DISPONIBLE"}),
        FakeConversationContext(), FakeUow(), coupon_attempts=CouponAttempts(),
    )
    return use_case, carts, items


@pytest.mark.asyncio
async def test_contrato_g6_aplica_el_cupon_sin_campo_coupon_applied():
    catalog = _G6ContractCatalog(with_coupon={
        "discount_amount": "14.00", "result_amount": f"{PRECIO - 14:.2f}",
        "promotion_id": "promo-cupon", "reason": None,
    })
    use_case, carts, items = make_g6_use_case(catalog)
    cart = await con_linea(carts, items)

    resultado = await use_case.apply_coupon(caller(), None, codigo="CATALOGO10")

    assert resultado["cupon"]["codigo"] == "CATALOGO10"
    assert resultado["cupon"]["promocionId"] == "promo-cupon"
    assert carts.rows[cart.id].coupon_code == "CATALOGO10"


@pytest.mark.asyncio
async def test_contrato_g6_cupon_que_pierde_contra_la_promocion_automatica():
    # reason null and the same discount as without coupon: the automatic promotion won.
    catalog = _G6ContractCatalog(auto_discount="41.99", with_coupon={
        "discount_amount": "41.99", "result_amount": f"{PRECIO - 41.99:.2f}",
        "promotion_id": "promo-auto", "reason": None,
    })
    use_case, carts, items = make_g6_use_case(catalog)
    cart = await con_linea(carts, items)

    with pytest.raises(CartError) as exc:
        await use_case.apply_coupon(caller(), None, codigo="EQUIPAYENTRENA5")

    assert exc.value.data["motivo"] == "NO_COMBINABLE"
    assert "no se combina" in exc.value.detail
    assert carts.rows[cart.id].coupon_code is None


@pytest.mark.asyncio
async def test_contrato_g6_rechazo_con_motivo_y_texto_para_el_cliente():
    catalog = _G6ContractCatalog(with_coupon={
        "discount_amount": "0.00", "result_amount": f"{PRECIO:.2f}",
        "promotion_id": None, "reason": "MONTO_MINIMO_NO_ALCANZADO",
    })
    use_case, carts, items = make_g6_use_case(catalog)
    await con_linea(carts, items)

    with pytest.raises(CartError) as exc:
        await use_case.apply_coupon(caller(), None, codigo="ENTRENA5")

    assert exc.value.code == "CUPON_INVALIDO"
    assert exc.value.data["motivo"] == "MONTO_MINIMO_NO_ALCANZADO"
    assert exc.value.detail == "Tu compra no alcanza el monto mínimo de este cupón."
    assert "MONTO" not in exc.value.detail


@pytest.mark.asyncio
async def test_reemplazar_exige_confirmacion():
    use_case, carts, items = make_use_case()
    cart = await con_linea(carts, items)
    await use_case.apply_coupon(caller(), None, codigo=CUPON)

    with pytest.raises(CartError) as exc:
        await use_case.apply_coupon(caller(), None, codigo="OTRO10")

    assert exc.value.code == "REQUIERE_CONFIRMACION_REEMPLAZO"
    assert exc.value.data == {"cuponActual": CUPON, "cuponNuevo": "OTRO10"}
    assert carts.rows[cart.id].coupon_code == CUPON

    # Con confirmación, el cupón se reemplaza (el fake solo conoce SPORT10).
    reemplazado = await use_case.apply_coupon(
        caller(), None, codigo="SPORT10", confirmar_reemplazo=True
    )
    assert reemplazado["cupon"]["codigo"] == CUPON


@pytest.mark.asyncio
async def test_quitar_el_cupon_recalcula_sin_descuento():
    use_case, carts, items = make_use_case()
    cart = await con_linea(carts, items)
    await use_case.apply_coupon(caller(), None, codigo=CUPON)

    resultado = await use_case.remove_coupon(caller(), None)

    assert resultado["cupon"] is None
    datos = resultado["bloques"][0]["datos"]
    # Only the price offer remains (regular - offer); the coupon discount is gone.
    assert [d["nombre"] for d in datos["descuentos"]] == ["Ofertas"]
    assert datos["total"] == pytest.approx(datos["subtotal"] - datos["descuentos"][0]["monto"], abs=0.01)
    assert carts.rows[cart.id].coupon_code is None


@pytest.mark.asyncio
async def test_limita_los_intentos_fallidos_por_cliente():
    reloj = [1_000.0]
    attempts = CouponAttempts(clock=lambda: reloj[0])
    use_case, carts, items = make_use_case(attempts)
    await con_linea(carts, items)

    for _ in range(LIMITE_FALLOS):
        with pytest.raises(CartError) as exc:
            await use_case.apply_coupon(caller(), None, codigo="NO-EXISTE")
        assert exc.value.code == "CUPON_INVALIDO"

    with pytest.raises(CartError) as exc:
        await use_case.apply_coupon(caller(), None, codigo=CUPON)
    assert exc.value.code == "DEMASIADAS_SOLICITUDES"
    assert exc.value.data["reintentarEn"] >= 1

    # Pasada la ventana, el cliente puede volver a intentar.
    reloj[0] += 601
    assert await attempts.blocked(str(CUSTOMER_ID)) is None


@pytest.mark.asyncio
async def test_un_cupon_aplicado_limpia_los_fallos_previos():
    attempts = CouponAttempts()
    use_case, carts, items = make_use_case(attempts)
    await con_linea(carts, items)

    with pytest.raises(CartError):
        await use_case.apply_coupon(caller(), None, codigo="NO-EXISTE")
    await use_case.apply_coupon(caller(), None, codigo=CUPON)

    assert await attempts.blocked(str(CUSTOMER_ID)) is None


@pytest.mark.asyncio
async def test_requiere_sesion_de_cliente():
    use_case, carts, items = make_use_case()
    await con_linea(carts, items)

    with pytest.raises(CartError) as exc:
        await use_case.apply_coupon(None, None, codigo=CUPON)

    assert exc.value.code == "REQUIERE_SESION"


@pytest.mark.asyncio
async def test_carrito_vacio_no_acepta_cupon():
    use_case, _, _ = make_use_case()

    with pytest.raises(CartError) as exc:
        await use_case.apply_coupon(caller(), None, codigo=CUPON)

    assert exc.value.code == "RECURSO_NO_ENCONTRADO"


# -- contrato HTTP (router del H4-A1) ----------------------------------------


def make_app():
    use_case, carts, items = make_use_case(CouponAttempts())
    app = create_app()
    app.dependency_overrides[provide_cart_service] = lambda: use_case
    app.dependency_overrides[get_caller_identity] = lambda: caller()
    return TestClient(app), carts, items


def seed_cart(carts, items):
    """Carrito con una línea, sin pasar por el caso de uso (setup síncrono)."""
    cart = FakeCartRow(customer_id=CUSTOMER_ID)
    carts.rows[cart.id] = cart
    item = FakeRow(
        cart_id=cart.id,
        product_id="prod-1",
        sku=SKU,
        name="Zapatilla Runner",
        variant_description=None,
        image_url=None,
        quantity=1,
        unit_price_ref=PRECIO,
    )
    items.rows[item.id] = item


def test_router_aplica_y_quita_el_cupon():
    client, carts, items = make_app()
    seed_cart(carts, items)

    aplicado = client.post("/api/v1/carrito/cupon", json={"codigo": "sport10"})
    assert aplicado.status_code == 200, aplicado.text
    cuerpo = aplicado.json()
    assert cuerpo["cupon"]["codigo"] == CUPON
    assert cuerpo["carrito"]["descuentos"][-1]["nombre"] == f"Cupón {CUPON}"
    assert cuerpo["carrito"]["descuentos"][-1]["tipo"] == "CUPON"

    quitado = client.delete("/api/v1/carrito/cupon")
    assert quitado.status_code == 200, quitado.text
    assert [d["nombre"] for d in quitado.json()["carrito"]["descuentos"]] == ["Ofertas"]


def test_router_traduce_el_cupon_invalido_y_el_reemplazo():
    client, carts, items = make_app()
    seed_cart(carts, items)

    invalido = client.post("/api/v1/carrito/cupon", json={"codigo": "NO-EXISTE"})
    assert invalido.status_code == 422
    assert invalido.headers["content-type"].startswith("application/problem+json")
    assert invalido.json()["code"] == "CUPON_INVALIDO"
    assert invalido.json()["motivo"] == "INEXISTENTE"

    assert client.post("/api/v1/carrito/cupon", json={"codigo": CUPON}).status_code == 200
    reemplazo = client.post("/api/v1/carrito/cupon", json={"codigo": "OTRO10"})
    assert reemplazo.status_code == 409
    assert reemplazo.json()["code"] == "REQUIERE_CONFIRMACION_REEMPLAZO"
    assert reemplazo.json()["cuponActual"] == CUPON
