"""Issue #325 / #332: the issue queries reach G6 clean and never end at zero.

`G6LiteralCatalog` mimics Productos: it only matches the literal words it
receives over product text, under the real G6 leaf taxonomy. A query that
still carries conversational filler matches nothing, so these tests fail if
`_normalize_query` stops cleaning `q` or if nearby alternatives stop covering
free-text leftovers (an image search).
"""
import pytest

from src.modules.mod_catalog.application.tools import SearchArguments
from tests.unit.mod_catalog.test_catalog_use_case import (
    LiteralCatalog,
    customer_context,
    make_catalog,
    owned_catalog,
)

G6_CATEGORIES = [
    {"category_id": "cat-calzado", "name": "Calzado"},
    {"category_id": "cat-running", "name": "Running"},
    {"category_id": "cat-futbol", "name": "Fútbol"},
    {"category_id": "cat-ropa", "name": "Ropa"},
    {"category_id": "cat-equipamiento", "name": "Equipamiento y Accesorios"},
]
G6_BRANDS = [
    {"brand_id": "brand-nike", "name": "Nike"},
    {"brand_id": "brand-adidas", "name": "Adidas"},
    {"brand_id": "brand-puma", "name": "Puma"},
]
PRICE = {
    "currency": "PEN",
    "valid_from": "2026-01-01T00:00:00Z",
    "valid_until": "2027-01-01T00:00:00Z",
}
PRODUCTS = [
    {"product_id": "prod-puma-run", "name": "Puma Velocity Nitro 3",
     "categoria_id": "cat-running", "marca_id": "brand-puma",
     "marca": {"name": "Puma"}, "sku_base": "PUM-VEL",
     "description": "Zapatillas de running Puma para entrenamiento diario"},
    {"product_id": "prod-adidas-run", "name": "Adidas Duramo SL",
     "categoria_id": "cat-running", "marca_id": "brand-adidas",
     "marca": {"name": "Adidas"}, "sku_base": "ADI-DUR",
     "description": "Zapatillas de running Adidas con amortiguacion"},
    {"product_id": "prod-nike-run", "name": "Nike Revolution 7",
     "categoria_id": "cat-running", "marca_id": "brand-nike",
     "marca": {"name": "Nike"}, "sku_base": "NIK-REV",
     "description": "Zapatillas de running Nike para uso diario"},
    {"product_id": "prod-adidas-futbol", "name": "Adidas Predator Club",
     "categoria_id": "cat-futbol", "marca_id": "brand-adidas",
     "marca": {"name": "Adidas"}, "sku_base": "ADI-PRED",
     "description": "Zapatillas de futbol Adidas para cancha sintetica"},
    {"product_id": "prod-adidas-polo", "name": "Adidas Polo Essential",
     "categoria_id": "cat-ropa", "marca_id": "brand-adidas",
     "marca": {"name": "Adidas"}, "sku_base": "ADI-POLO",
     "description": "Polo Adidas de entrenamiento"},
]
PRICES = {
    product["sku_base"]: {**PRICE, "sku": product["sku_base"],
                          "precio_regular": 199.9, "precio_oferta": None}
    for product in PRODUCTS
}
# Words that name no product: if any reaches Productos, the query can only
# return nothing.
FILLER_TOKENS = frozenset({
    "ver", "todas", "todos", "las", "los", "muestrame", "muéstrame", "algo",
    "unos", "unas", "quiero", "busco", "necesito", "tienes",
    "5k", "10k", "21k", "42k", "maraton", "por", "favor",
})
RUNNING_IDS = {"prod-puma-run", "prod-adidas-run", "prod-nike-run"}


class G6LiteralCatalog(LiteralCatalog):
    """Literal Productos over the real G6 leaf categories and brands."""

    async def list_categories(self, **kwargs):
        return G6_CATEGORIES

    async def list_brands(self, **kwargs):
        return G6_BRANDS


def g6_literal_catalog():
    port = G6LiteralCatalog(products=PRODUCTS, details={}, prices=PRICES)
    return port, owned_catalog(make_catalog(catalog=port))


def carousel(result):
    return next(b for b in result["bloques"] if b["tipo"] == "CARRUSEL_PRODUCTOS")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected_q", "expected_ids"),
    [
        ("Busco zapatillas adidas", "adidas", {"prod-adidas-run"}),
        ("ver todas las zapatillas", None, RUNNING_IDS),
        ("muéstrame todas las zapatillas puma", "puma", {"prod-puma-run"}),
        ("algo para correr 10K", None, RUNNING_IDS),
    ],
)
async def test_issue_query_finds_products_and_sends_no_filler_to_productos(
    query, expected_q, expected_ids
):
    port, catalog = g6_literal_catalog()

    result = await catalog.search(SearchArguments(q=query), customer_context())

    sent = port.search_calls[0]
    assert sent["category_id"] == "cat-running"
    assert sent["q"] == expected_q
    assert not (set((sent["q"] or "").split()) & FILLER_TOKENS)
    datos = carousel(result)["datos"]
    assert result["total"] == len(expected_ids)
    assert {row["product_id"] for row in datos["productos"]} == expected_ids
    assert "variant" not in datos  # an exact match, not an alternative


@pytest.mark.asyncio
async def test_price_refinement_without_matches_returns_alternatives_not_zero():
    """`tienes zapatillas más baratas?` used to answer "No encontré…"."""
    port, catalog = g6_literal_catalog()

    result = await catalog.search(
        SearchArguments(q="tienes zapatillas más baratas?"), customer_context(),
    )

    assert len(port.search_calls) == 2
    first, retry = port.search_calls
    assert first["category_id"] == "cat-running"
    assert not (set((first["q"] or "").split()) & FILLER_TOKENS)
    assert retry["category_id"] == "cat-running"
    assert retry["q"] is None
    # Nearby alternatives, never an exact-match claim.
    assert result["texto"].startswith("No encontré coincidencias exactas")
    assert result["total"] > 0
    datos = carousel(result)["datos"]
    assert datos["variant"] == "alternativas"
    assert datos["siguiente"] is None
    assert datos["total"] == result["total"]
    assert {row["product_id"] for row in datos["productos"]} == RUNNING_IDS
