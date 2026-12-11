"""SPEC-06 Req. 4 · Scenario «Alternativas cercanas sin coincidencias exactas». Fakes only."""
import pytest

from src.modules.mod_catalog.application.tools import SearchArguments
from tests.unit.mod_catalog.test_catalog_use_case import (
    LiteralCatalog,
    RecordingCatalog,
    customer_context,
    make_catalog,
    owned_catalog,
)

ALTERNATIVES_TEXT = "No encontré coincidencias exactas; te muestro opciones cercanas."


class NoAndesSneakersCatalog(RecordingCatalog):
    """Seed catalog without Andes sneakers: category and brand exist, the pair is empty."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._products = [
            item for item in self._products
            if not (item.get("marca_id") == "brand-andes" and item.get("categoria_id") == "cat-zapatillas")
        ]


def search_catalog():
    port = NoAndesSneakersCatalog()
    return port, owned_catalog(make_catalog(catalog=port))


def carousel(result):
    return next(b for b in result["bloques"] if b["tipo"] == "CARRUSEL_PRODUCTOS")


def kinds(result):
    return [b["tipo"] for b in result["bloques"]]


@pytest.mark.asyncio
async def test_empty_brand_in_category_shows_alternatives_with_relaxation_chips():
    port, catalog = search_catalog()

    result = await catalog.search(
        SearchArguments(categoria="Zapatillas", marca="Andes", precioMax=600),
        customer_context(),
    )

    assert result["texto"].startswith(ALTERNATIVES_TEXT)
    assert kinds(result) == ["CARRUSEL_PRODUCTOS", "ACCIONES_RAPIDAS"]
    datos = carousel(result)["datos"]
    assert datos["variant"] == "alternativas"
    assert datos["productos"]
    assert datos["siguiente"] is None
    # The retry keeps category and price, drops the brand and the free text.
    assert len(port.search_calls) == 2
    retry = port.search_calls[1]
    assert retry["category_id"] == "cat-zapatillas"
    assert retry["brand_id"] is None
    assert retry["q"] is None
    assert retry["max_price"] == 600
    # Chips come from the ORIGINAL filters: first chip removes the max price, brand chip stays.
    chips = result["bloques"][1]["datos"]["acciones"]
    assert chips[0]["payload"]["marcaId"] == "brand-andes"
    assert any("Andes" in chip["etiqueta"] for chip in chips)


@pytest.mark.asyncio
async def test_alternatives_are_remembered_for_ordinal_references():
    _, catalog = search_catalog()

    result = await catalog.search(
        SearchArguments(categoria="Zapatillas", marca="Andes"), customer_context(),
    )

    memory = catalog._conversation_context.rows[next(iter(catalog._conversation_context.rows))].context
    assert memory["ultimoCarrusel"] == [p["product_id"] for p in carousel(result)["datos"]["productos"]]
    assert memory["filtrosVigentes"]["brand_id"] is None


@pytest.mark.asyncio
async def test_local_color_filter_emptying_the_page_also_shows_alternatives():
    port, catalog = search_catalog()

    result = await catalog.search(
        SearchArguments(categoria="Zapatillas", color="color-inexistente"), customer_context(),
    )

    assert result["texto"].startswith(ALTERNATIVES_TEXT)
    assert carousel(result)["datos"]["variant"] == "alternativas"
    assert len(port.search_calls) == 2


@pytest.mark.asyncio
async def test_no_retry_without_category():
    port, catalog = search_catalog()

    result = await catalog.search(SearchArguments(q="zzz-sin-resultados", color="negro"), customer_context())

    assert "No encontré productos" in result["texto"]
    assert result["bloques"][0]["tipo"] != "CARRUSEL_PRODUCTOS"
    assert len(port.search_calls) == 1


@pytest.mark.asyncio
async def test_no_retry_when_only_category_and_price_filters():
    port, catalog = search_catalog()

    result = await catalog.search(
        SearchArguments(categoria="Zapatillas", precioMax=1), customer_context(),
    )

    assert "No encontré productos" in result["texto"]
    assert "CARRUSEL_PRODUCTOS" not in kinds(result)
    assert len(port.search_calls) == 1


@pytest.mark.asyncio
async def test_text_only_narrowing_shows_alternatives_instead_of_no_results():
    """Issue #332: category + leftover text (an image search) also retries once."""
    port = LiteralCatalog()
    catalog = owned_catalog(make_catalog(catalog=port))

    result = await catalog.search(
        SearchArguments(q="zapatillas orbital", precioMax=600, orden="precio_asc"),
        customer_context(),
    )

    # Not an exact match: the alternatives text and the variant say so.
    assert result["texto"].startswith(ALTERNATIVES_TEXT)
    assert "No encontré productos" not in result["texto"]
    assert kinds(result) == ["CARRUSEL_PRODUCTOS", "ACCIONES_RAPIDAS"]
    datos = carousel(result)["datos"]
    assert datos["variant"] == "alternativas"
    assert datos["productos"]
    assert datos["siguiente"] is None
    assert datos["total"] == result["total"] > 0
    # The retry keeps category, price and order; drops q and brand/size/color.
    assert len(port.search_calls) == 2
    first, retry = port.search_calls
    assert first["q"] == "orbital"
    assert first["category_id"] == "cat-zapatillas"
    assert retry["q"] is None
    assert retry["category_id"] == "cat-zapatillas"
    assert retry["brand_id"] is None
    assert retry["max_price"] == 600
    # Chips still come from the ORIGINAL filters (the text query included).
    chips = result["bloques"][1]["datos"]["acciones"]
    assert any(chip["etiqueta"] == "Quitar la búsqueda por texto" for chip in chips)


@pytest.mark.asyncio
async def test_text_only_retry_also_empty_keeps_classic_no_results():
    port = LiteralCatalog()
    catalog = owned_catalog(make_catalog(catalog=port))

    result = await catalog.search(
        SearchArguments(q="zapatillas orbital", precioMax=1), customer_context(),
    )

    assert result["texto"].startswith("No encontré productos con esos filtros")
    assert "CARRUSEL_PRODUCTOS" not in kinds(result)
    assert len(port.search_calls) == 2  # exactly one retry, no recursion


@pytest.mark.asyncio
async def test_retry_also_empty_keeps_classic_no_results():
    port, catalog = search_catalog()

    result = await catalog.search(
        SearchArguments(categoria="Zapatillas", marca="Andes", precioMax=1), customer_context(),
    )

    assert result["texto"].startswith("No encontré productos con esos filtros")
    assert result["total"] == 0
    assert kinds(result) == ["ACCIONES_RAPIDAS"]
    assert len(port.search_calls) == 2  # exactly one retry, no recursion


@pytest.mark.asyncio
async def test_exact_matches_never_trigger_the_retry():
    port, catalog = search_catalog()

    result = await catalog.search(
        SearchArguments(categoria="Zapatillas", marca="Nike"), customer_context(),
    )

    assert "variant" not in carousel(result)["datos"]
    assert len(port.search_calls) == 1
