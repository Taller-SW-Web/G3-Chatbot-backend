"""Approximate price and automatic promotions for offers (#385, #405)."""
import pytest

from src.modules.mod_catalog.application.tools import SearchArguments
from tests.unit.mod_catalog.test_catalog_use_case import (
    customer_context,
    make_catalog,
    owned_catalog,
)


@pytest.mark.asyncio
async def test_single_price_expands_to_a_ten_percent_window_and_sorts_by_distance():
    catalog = owned_catalog(make_catalog())
    calls = []

    async def search_products(**kwargs):
        calls.append(kwargs)
        return {"items": [], "total": 0}

    catalog._catalog.search_products = search_products
    catalog._catalog.list_promotions = _no_promotions

    await catalog.search(
        SearchArguments(categoria="Zapatillas", precioMin=400, precioMax=400),
        customer_context(),
    )

    assert calls[0]["min_price"] == 360.0
    assert calls[0]["max_price"] == 440.0


@pytest.mark.asyncio
async def test_exact_price_is_not_expanded_when_the_customer_asked_for_it():
    catalog = owned_catalog(make_catalog())
    seen = {}

    async def search_products(**kwargs):
        seen.update(kwargs)
        return {"items": [], "total": 0}

    catalog._catalog.search_products = search_products
    catalog._catalog.list_promotions = _no_promotions

    await catalog.search(
        SearchArguments(
            categoria="Zapatillas", precioMin=400, precioMax=400, precioExacto=True
        ),
        customer_context(),
    )

    assert seen["min_price"] == 400
    assert seen["max_price"] == 400


@pytest.mark.asyncio
async def test_automatic_promotion_fills_the_offer_price():
    catalog = owned_catalog(make_catalog())

    async def evaluate_promotions(lines, **kwargs):
        assert lines == [{"sku": "SKU-PROMO", "quantity": 1}]
        return {
            "promotion_id": "promo-1",
            "discount_amount": 20.0,
            "result_amount": 80.0,
        }

    catalog._catalog.evaluate_promotions = evaluate_promotions
    rows = [
        {
            "price": 100.0,
            "regular_price": "100.00",
            "offer_price": None,
            "price_text": "S/ 100.00",
            "single_sku": "SKU-PROMO",
            "variants": [],
        }
    ]

    await catalog._apply_promotions(
        rows, [{"promotion_id": "promo-1", "valid_until": "2026-12-31T00:00:00Z"}]
    )

    assert rows[0]["offer_price"] == "80.00"
    assert rows[0]["price"] == 80.0
    assert rows[0]["price_text"] == "S/ 80.00"
    assert rows[0]["regular_price"] == "100.00"
    assert rows[0]["savings_pct"] == 20
    assert rows[0]["offer_valid_until"] == "2026-12-31T00:00:00Z"


@pytest.mark.asyncio
async def test_no_automatic_promotion_keeps_the_row_and_pricing_offer_untouched():
    catalog = owned_catalog(make_catalog())

    async def evaluate_promotions(lines, **kwargs):
        return {"discount_amount": 0}

    catalog._catalog.evaluate_promotions = evaluate_promotions
    rows = [
        {
            "price": 100.0,
            "regular_price": "120.00",
            "offer_price": "100.00",
            "price_text": "S/ 100.00",
            "single_sku": "SKU-1",
            "variants": [],
        },
        {
            "price": 50.0,
            "regular_price": "50.00",
            "offer_price": None,
            "price_text": "S/ 50.00",
            "single_sku": "SKU-2",
            "variants": [],
        },
    ]

    await catalog._apply_promotions(rows, [{"promotion_id": "promo-1"}])

    assert rows[0]["offer_price"] == "100.00"
    assert rows[1]["offer_price"] is None


async def _no_promotions(**kwargs):
    return []
