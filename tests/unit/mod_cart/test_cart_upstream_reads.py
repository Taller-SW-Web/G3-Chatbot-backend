"""Upstream read count per cart mutation (issue #328).

SPEC-10 keeps the commercial decision live ("sin caché") but allows reusing the
answer inside the same turn. `add`/`update_quantity` used to ask Productos for
the same price and availability twice: once to decide and once to render the
cart block. These tests pin the exact number of reads each mutation makes so
the duplication cannot come back silently, and check that the reuse never
turns an error, a timeout or an `INDETERMINADO` into availability.
"""
import uuid
from collections import Counter
from decimal import Decimal

import pytest

from src.modules.mod_cart.application.manage_cart_use_case import (
    CartError,
    ManageCartUseCase,
)
from src.modules.mod_catalog.adapters.fake_products import (
    FakeCatalogPort,
    FakeInventoryPort,
    load_seed,
)
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.domain.module_errors import ModuleUnavailableError
from tests.fakes.fake_commerce import (
    FakeCarts,
    FakeConversationContext,
    FakeItems,
    FakeUow,
)
from tests.fakes.fake_upstream import CallLog, RecordingCatalog, RecordingInventory

PRODUCT_ID = "prod-001"
SKU = "NIK-REV7-42-NEG"
OTHER_SKU = "ADI-PRED-42-NEG"
CUSTOMER_ID = uuid.uuid4()
REGULAR_PRICE = Decimal(str(load_seed("catalog_prices.json")["NIK-REV7"]["precio_regular"]))


def build(*, catalog_failures=None, inventory_failures=None, statuses=None):
    log = CallLog()
    carts, items = FakeCarts(), FakeItems()
    catalog = RecordingCatalog(
        FakeCatalogPort(), log=log, failures=catalog_failures
    )
    inventory = RecordingInventory(
        FakeInventoryPort(statuses or {}, default="DISPONIBLE"),
        log=log,
        failures=inventory_failures,
    )
    use_case = ManageCartUseCase(
        carts, items, catalog, inventory, FakeConversationContext(), FakeUow(),
    )
    return use_case, log, carts, items


def caller():
    return CallerIdentity(customer_id=CUSTOMER_ID)


async def cart_with(items, carts, skus):
    """An ACTIVE cart with one unit per SKU, seeded without upstream reads."""
    cart = await carts.crear_para_cliente(CUSTOMER_ID)
    line_ids = {}
    for sku in skus:
        row = await items.agregar(
            cart_id=cart.id, product_id=PRODUCT_ID, sku=sku,
            name=f"Producto {sku}", quantity=1, unit_price_ref=float(REGULAR_PRICE),
        )
        line_ids[sku] = str(row.id)
    return cart, line_ids


@pytest.mark.asyncio
async def test_add_on_an_empty_cart_reads_each_upstream_answer_once():
    use_case, log, _, _ = build()

    await use_case.add(caller(), None, sku=SKU, product_id=PRODUCT_ID, quantity=1)

    assert Counter(log.ops) == Counter({
        "get_product_detail": 1,     # resolve name/image/variants of the SKU
        "get_price": 1,              # regular price behind the subtotal
        "get_availability": 1,       # commercial status (RN-CAR-04)
        "verify_quantities": 1,      # non-binding quantity verdict
        "evaluate_promotions": 1,    # single cart evaluation (RN-CAR-12)
    })


@pytest.mark.asyncio
async def test_add_reuses_in_the_cart_view_the_price_and_stock_it_validated():
    use_case, log, _, _ = build()

    result = await use_case.add(caller(), None, sku=SKU, product_id=PRODUCT_ID, quantity=1)

    [line] = result["bloques"][0]["datos"]["lineas"]
    assert line["precio"] == float(REGULAR_PRICE)
    assert line["disponible"] is True
    # No second price/availability read for the line the mutation just checked.
    assert log.count("get_prices") == 0
    assert log.details("get_availability") == [[SKU]]


@pytest.mark.asyncio
async def test_add_to_a_cart_with_another_line_only_asks_for_the_missing_reads():
    use_case, log, carts, items = build()
    await cart_with(items, carts, (OTHER_SKU,))
    log.reset()

    await use_case.add(caller(), None, sku=SKU, product_id=PRODUCT_ID, quantity=1)

    assert Counter(log.ops) == Counter({
        "get_product_detail": 1,
        "get_price": 1,
        "get_availability": 2,        # the new line, then only the other line
        "verify_quantities": 1,
        "get_prices": 1,              # only the other line's price
        "evaluate_promotions": 1,
    })
    assert log.details("get_availability") == [[SKU], [OTHER_SKU]]
    assert log.details("get_prices") == [[OTHER_SKU]]


@pytest.mark.asyncio
async def test_update_quantity_on_a_single_line_cart_does_not_repeat_reads():
    use_case, log, carts, items = build()
    _, line_ids = await cart_with(items, carts, (SKU,))
    log.reset()

    await use_case.update_quantity(caller(), None, item_id=line_ids[SKU], quantity=3)

    assert Counter(log.ops) == Counter({
        "get_price": 1,
        "get_availability": 1,
        "verify_quantities": 1,
        "evaluate_promotions": 1,
    })


@pytest.mark.asyncio
async def test_update_quantity_reuses_the_checked_line_and_reads_the_rest():
    use_case, log, carts, items = build()
    _, line_ids = await cart_with(items, carts, (SKU, OTHER_SKU))
    log.reset()

    await use_case.update_quantity(caller(), None, item_id=line_ids[SKU], quantity=3)

    assert Counter(log.ops) == Counter({
        "get_price": 1,
        "get_availability": 2,        # checked SKU, then only the other line
        "verify_quantities": 1,
        "get_prices": 1,
        "evaluate_promotions": 1,
    })
    assert log.details("get_availability") == [[SKU], [OTHER_SKU]]


@pytest.mark.asyncio
async def test_remove_item_reads_the_remaining_cart_once():
    use_case, log, carts, items = build()
    _, line_ids = await cart_with(items, carts, (SKU, OTHER_SKU))
    log.reset()

    await use_case.remove_item(caller(), None, item_id=line_ids[OTHER_SKU])

    assert Counter(log.ops) == Counter({
        "get_prices": 1,
        "get_availability": 1,
        "evaluate_promotions": 1,
    })
    assert log.details("get_prices") == [[SKU]]
    assert log.details("get_availability") == [[SKU]]


@pytest.mark.asyncio
async def test_the_reuse_does_not_outlive_the_operation():
    """One memo per operation: the checkout/worker reuse the instance."""
    use_case, log, _, _ = build()

    await use_case.add(caller(), None, sku=SKU, product_id=PRODUCT_ID, quantity=1)
    log.reset()
    await use_case.add(caller(), None, sku=SKU, product_id=PRODUCT_ID, quantity=1)

    # A second request reads the price and the status again, never a stale answer.
    assert log.count("get_price") == 1
    assert log.count("get_availability") == 1


@pytest.mark.asyncio
async def test_add_keeps_the_stock_error_when_availability_and_price_both_fail(caplog):
    """RN-CAR-01 precedence survives parallel reads: stock rejects first."""
    use_case, _, _, items = build(
        catalog_failures={"get_price": ModuleUnavailableError("products", "timeout")},
        inventory_failures={
            "get_availability": ModuleUnavailableError("products", "timeout")
        },
    )

    with pytest.raises(CartError) as error:
        await use_case.add(caller(), None, sku=SKU, product_id=PRODUCT_ID, quantity=1)

    assert error.value.code == "SERVICIO_NO_DISPONIBLE"
    assert any(
        "cart inventory check failed" in record.getMessage()
        for record in caplog.records
    )
    assert items.rows == {}


@pytest.mark.asyncio
async def test_add_maps_an_upstream_price_timeout_to_service_unavailable():
    use_case, _, _, items = build(catalog_failures={"get_price": TimeoutError("boom")})

    with pytest.raises(CartError) as error:
        await use_case.add(caller(), None, sku=SKU, product_id=PRODUCT_ID, quantity=1)

    assert error.value.code == "SERVICIO_NO_DISPONIBLE"
    assert items.rows == {}


@pytest.mark.asyncio
async def test_add_does_not_add_when_the_quantity_verification_fails():
    """Fail closed: an unconfirmed quantity is not availability (RN-CAR-04)."""
    use_case, log, _, items = build(
        inventory_failures={"verify_quantities": TimeoutError("boom")}
    )

    with pytest.raises(CartError) as error:
        await use_case.add(caller(), None, sku=SKU, product_id=PRODUCT_ID, quantity=1)

    assert error.value.code == "SERVICIO_NO_DISPONIBLE"
    assert items.rows == {}
    assert "evaluate_promotions" not in log.ops


@pytest.mark.asyncio
async def test_add_keeps_indeterminado_as_a_warning_when_the_answer_is_reused():
    """A reused `INDETERMINADO` is still a warning, never availability."""
    use_case, log, _, _ = build(statuses={SKU: "INDETERMINADO"})

    result = await use_case.add(caller(), None, sku=SKU, product_id=PRODUCT_ID, quantity=1)

    assert "No pudimos confirmar el stock" in result["texto"]
    [line] = result["bloques"][0]["datos"]["lineas"]
    assert line["disponible"] is True
    assert line["nota"] == "No pudimos confirmar el stock"
    assert log.count("get_availability") == 1
