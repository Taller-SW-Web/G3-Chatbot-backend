"""Catalog use case flows (SPEC-06, SPEC-09, SPEC-10). Fakes only: no network, no database."""
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from src.modules.mod_catalog.adapters.fake_products import load_seed
from src.modules.mod_catalog.application.manage_catalog_use_case import (
    CatalogError,
    ManageCatalogUseCase,
)
from src.modules.mod_catalog.application.tools import (
    AvailabilityArguments,
    ProductArguments,
    SearchArguments,
)
from src.shared.application.tools.tool_registry import ExecutionContext
from tests.fakes.fake_commerce import (
    FakeCatalogPort,
    FakeConversationContext,
    FakeInventoryPort,
    FakeUow,
)

CONVERSATION_ID = uuid.uuid4()
CUSTOMER_ID = uuid.uuid4()
STOPWORDS = {"de", "para", "con", "el", "la", "en", "y"}
G6_CATEGORIES = [
    {"category_id": "cat-calzado", "name": "Calzado"},
    {"category_id": "cat-running", "name": "Running"},
    {"category_id": "cat-futbol", "name": "Fútbol"},
    {"category_id": "cat-ropa", "name": "Ropa"},
]
G6_BRANDS = [{"brand_id": "brand-adidas", "name": "Adidas"}]


def make_catalog(statuses=None, products=None, catalog=None, inventory=None):
    return ManageCatalogUseCase(
        catalog or FakeCatalogPort(products=products),
        inventory or FakeInventoryPort(statuses or {}, default="DISPONIBLE"),
        FakeConversationContext(),
        FakeUow(),
    )


def customer_context(conversation_id=CONVERSATION_ID):
    return ExecutionContext(
        conversacion_id=str(conversation_id), cliente_id=str(CUSTOMER_ID),
        chat_sid=None,
    )


def owned_catalog(catalog, conversation_id=CONVERSATION_ID):
    catalog._conversation_context.add_conversation(
        conversation_id, customer_id=CUSTOMER_ID, context={}
    )
    return catalog


@pytest.mark.asyncio
async def test_search_returns_carousel_and_saves_memory():
    catalog = owned_catalog(make_catalog())
    result = await catalog.search(
        SearchArguments(q="Nike"), customer_context()
    )
    assert result["code"] == "OK"
    assert result["bloques"][0]["tipo"] == "CARRUSEL_PRODUCTOS"
    memory = catalog._conversation_context.rows[CONVERSATION_ID].context
    assert memory["ultimoCarrusel"]
    assert memory["filtrosVigentes"]["q"] == "Nike"


@pytest.mark.asyncio
async def test_search_unknown_brand_asks_with_real_brand_chips():
    catalog = owned_catalog(make_catalog())
    result = await catalog.search(
        SearchArguments(marca="Inexistente"), customer_context()
    )
    assert "No trabajamos la marca Inexistente" in result["texto"]
    block = result["bloques"][0]
    assert block["tipo"] == "ACCIONES_RAPIDAS"
    actions = block["datos"]["acciones"]
    assert [action["etiqueta"] for action in actions] == ["Nike", "Adidas", "Andes"]
    assert block["acciones"] == actions
    assert all(action["payload"]["marca"] == action["etiqueta"] for action in actions)


class OptionCatalog(FakeCatalogPort):
    """Catalog whose category/brand lists are independent of product data."""

    def __init__(self, categories, brands):
        super().__init__(products=[], details={}, prices={})
        self._categories = categories
        self._brands = brands

    async def list_categories(self, **kwargs):
        return self._categories

    async def list_brands(self, **kwargs):
        return self._brands


def option_catalog(category_count=0, brand_count=0):
    categories = [
        {"name": f"Categoría {index}", "categoria_id": f"cat-{index}"}
        for index in range(category_count)
    ]
    brands = [
        {"name": f"Marca {index}", "marca_id": f"brand-{index}"}
        for index in range(brand_count)
    ]
    return owned_catalog(make_catalog(catalog=OptionCatalog(categories, brands)))


def option_chips(result):
    return result["bloques"][0]["datos"]["acciones"]


@pytest.mark.asyncio
async def test_unknown_brand_returns_real_chips_capped_at_six():
    catalog = option_catalog(brand_count=8)

    result = await catalog.search(SearchArguments(marca="Inexistente"), customer_context())

    chips = option_chips(result)
    assert len(chips) == 6
    assert [chip["etiqueta"] for chip in chips] == [f"Marca {index}" for index in range(6)]
    assert {chip["payload"]["marca"] for chip in chips} == {
        f"Marca {index}" for index in range(6)
    }
    assert not {"Nike", "Adidas", "Andes"} & {chip["etiqueta"] for chip in chips}


@pytest.mark.asyncio
async def test_unknown_category_returns_real_chips_capped_at_six():
    catalog = option_catalog(category_count=8)

    result = await catalog.search(
        SearchArguments(categoria="Inexistente"), customer_context()
    )

    chips = option_chips(result)
    assert len(chips) == 6
    assert [chip["etiqueta"] for chip in chips] == [
        f"Categoría {index}" for index in range(6)
    ]
    assert all(chip["id"] == "BUSCAR_POR_CATEGORIA" for chip in chips)


@pytest.mark.asyncio
async def test_unknown_category_and_brand_share_the_six_chip_budget():
    catalog = option_catalog(category_count=4, brand_count=4)

    result = await catalog.search(
        SearchArguments(categoria="Inexistente", marca="Inexistente"), customer_context()
    )

    chips = option_chips(result)
    assert len(chips) == 6
    assert [chip["etiqueta"] for chip in chips] == [
        "Categoría 0", "Categoría 1", "Categoría 2", "Categoría 3",
        "Marca 0", "Marca 1",
    ]


@pytest.mark.asyncio
async def test_search_empty_results_hint():
    catalog = owned_catalog(make_catalog(products=[]))
    result = await catalog.search(SearchArguments(q="zzz"), customer_context())
    assert "No encontré" in result["texto"]


@pytest.mark.asyncio
async def test_search_unknown_conversation_raises_not_found():
    with pytest.raises(CatalogError) as error:
        await make_catalog().search(SearchArguments(q="x"), customer_context())
    assert error.value.code == "RECURSO_NO_ENCONTRADO"


@pytest.mark.asyncio
async def test_detail_by_carousel_ordinal():
    catalog = owned_catalog(make_catalog())
    await catalog.search(SearchArguments(q="Revolution"), customer_context())
    result = await catalog.detail(
        ProductArguments(productoRef=1), customer_context()
    )
    assert result["bloques"][0]["tipo"] == "DETALLE_PRODUCTO"
    assert "prod-001" in result["bloques"][0]["datos"]["producto"]["product_id"]


@pytest.mark.asyncio
async def test_detail_adds_full_description_gallery_and_characteristics():
    data = load_seed("product_detail.json")
    data["description"] = " ".join(["Descripción completa del producto"] * 6)
    catalog = owned_catalog(make_catalog())
    catalog._catalog.get_product_detail = AsyncMock(return_value=data)

    result = await catalog.detail(
        ProductArguments(product_id="prod-001"), customer_context()
    )
    producto = result["bloques"][0]["datos"]["producto"]

    assert producto["description"] == data["description"]
    assert producto["short_description"] == data["description"][:90]
    assert producto["images"] == data["images"]
    assert producto["characteristics"] == [
        {"nombre": "Uso", "valor": "Running"},
        {"nombre": "Cierre", "valor": "Cordones"},
        {"nombre": "Material", "valor": "Malla"},
    ]
    # The selector consumes sku/talla/color; no unconsumed variant image is published.
    assert producto["variants"] == [
        {"sku": "NIK-REV7-42-NEG", "talla": "42", "color": "negro"},
        {"sku": "NIK-REV7-42-BLA", "talla": "42", "color": "blanco"},
        {"sku": "NIK-REV7-43-NEG", "talla": "43", "color": "negro"},
    ]
    assert all("image" not in variant for variant in producto["variants"])


@pytest.mark.asyncio
async def test_detail_missing_product_maps_to_unavailable():
    catalog = owned_catalog(make_catalog())
    with pytest.raises(CatalogError) as error:
        await catalog.detail(
            ProductArguments(product_id="prod-missing"), customer_context()
        )
    assert error.value.code == "PRODUCTO_NO_DISPONIBLE"


@pytest.mark.asyncio
async def test_availability_in_stock_answers_text():
    catalog = owned_catalog(make_catalog(
        {"NIK-REV7-42-NEG": "DISPONIBLE"}
    ))
    result = await catalog.availability(
        AvailabilityArguments(product_id="prod-001", talla="42", color="negro"),
        customer_context(),
    )
    assert "stock" in result["texto"]


@pytest.mark.asyncio
async def test_availability_out_of_stock_suggests_similar():
    catalog = owned_catalog(make_catalog(
        {"NIK-REV7-42-NEG": "AGOTADO", "NIK-REV7-42-BLA": "AGOTADO",
         "NIK-REV7-43-NEG": "AGOTADO"}
    ))
    result = await catalog.availability(
        AvailabilityArguments(product_id="prod-001", talla="42", color="negro"),
        customer_context(),
    )
    assert "agotado" in result["texto"]


@pytest.mark.asyncio
async def test_availability_missing_size_asks_for_it():
    catalog = owned_catalog(make_catalog())

    result = await catalog.availability(
        AvailabilityArguments(product_id="prod-001"), customer_context()
    )
    assert result["bloques"][0]["tipo"] == "SELECTOR_VARIANTE"
    assert result["bloques"][0]["datos"]["seleccion"] == {}


@pytest.mark.asyncio
async def test_availability_keeps_known_size_in_selector():
    catalog = owned_catalog(make_catalog())

    result = await catalog.availability(
        AvailabilityArguments(product_id="prod-001", talla=" 42 "),
        customer_context(),
    )
    datos = result["bloques"][0]["datos"]
    assert datos["faltantes"] == ["color"]
    assert datos["seleccion"] == {"talla": "42"}


class CountingCatalog(FakeCatalogPort):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.price_calls = 0
        self.price_batches = []

    async def get_prices(self, skus, **kwargs):
        self.price_calls += 1
        self.price_batches.append(skus)
        return await super().get_prices(skus, **kwargs)


class CountingInventory(FakeInventoryPort):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.availability_calls = 0

    async def get_availability(self, skus, **kwargs):
        self.availability_calls += 1
        return await super().get_availability(skus, **kwargs)


class RecordingCatalog(FakeCatalogPort):
    """Fake Productos that records the arguments received from the BFF."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.search_calls = []

    async def search_products(self, **kwargs):
        self.search_calls.append(kwargs)
        return await super().search_products(**kwargs)


class G6RecordingCatalog(RecordingCatalog):
    """Fake G6 whose options are the real leaf categories and brands."""

    async def list_categories(self, **kwargs):
        return G6_CATEGORIES

    async def list_brands(self, **kwargs):
        return G6_BRANDS


class LiteralCatalog(FakeCatalogPort):
    """Fake G6 that only matches the literal words it receives.

    Unlike `FakeCatalogPort`, it does not drop filler words or translate
    `correr` to `running`, so it exposes queries that only pass because of
    test-only synonym handling.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.search_calls = []

    async def search_products(self, **kwargs):
        self.search_calls.append(kwargs)
        q = kwargs.get("q")
        category_id = kwargs.get("category_id")
        brand_id = kwargs.get("brand_id")
        page = kwargs.get("page", 1)
        size = kwargs.get("size", 10)
        words = [word for word in (q or "").casefold().split() if word]
        items = [
            item for item in self._products
            if all(word in self._searchable_text(item) for word in words)
            and (category_id is None or (item.get("categoria_id") or item.get("category_id")) == category_id)
            and (brand_id is None or (item.get("marca_id") or item.get("brand_id")) == brand_id)
            and self._within_price(item, kwargs.get("min_price"), kwargs.get("max_price"))
        ]
        start = (page - 1) * size
        return {
            "items": [{"product_id": item["product_id"]} for item in items[start:start + size]],
            "pagina": page,
            "tamanio": size,
            "total": len(items),
        }


@pytest.mark.asyncio
async def test_search_batches_prices_and_availability_in_bulk():
    catalog_port = CountingCatalog()
    inventory_port = CountingInventory()
    catalog = owned_catalog(make_catalog(catalog=catalog_port, inventory=inventory_port))

    result = await catalog.search(SearchArguments(tamanio=10), customer_context())

    assert result["bloques"][0]["tipo"] == "CARRUSEL_PRODUCTOS"
    assert len(result["bloques"][0]["datos"]["productos"]) > 1
    assert all(len(batch) <= 5 for batch in catalog_port.price_batches)
    expected = {v["sku"] for row in result["bloques"][0]["datos"]["productos"] for v in row["variants"]}
    expected.update(row["single_sku"] for row in result["bloques"][0]["datos"]["productos"] if row["single_sku"])
    assert {sku for batch in catalog_port.price_batches for sku in batch} == expected
    assert inventory_port.availability_calls == 1


@pytest.mark.asyncio
async def test_out_of_stock_suggests_similar_with_real_reference_price():
    products = [
        {"product_id": "prod-a", "name": "Runner A", "category_id": "cat-zapatillas",
         "sku_base": "A-BASE", "precio_regular": 100.0, "precio_oferta": 100.0},
        {"product_id": "prod-b", "name": "Runner B", "category_id": "cat-zapatillas",
         "sku_base": "B-BASE", "precio_regular": 105.0, "precio_oferta": 105.0},
    ]
    details = {
        "prod-a": {"product_id": "prod-a", "name": "Runner A",
                   "category_id": "cat-zapatillas", "tiene_variantes": True,
                   "variants": [{"sku": "A-BASE-42", "talla": "42", "color": "negro",
                                 "precio_regular": 100.0, "precio_oferta": 100.0}]},
    }
    catalog = owned_catalog(make_catalog(
        catalog=FakeCatalogPort(products=products, details=details),
        inventory=FakeInventoryPort({"A-BASE-42": "AGOTADO"}, default="DISPONIBLE"),
    ))

    result = await catalog.availability(
        AvailabilityArguments(product_id="prod-a", talla="42", color="negro"),
        customer_context(),
    )

    productos = result["bloques"][0]["datos"]["productos"]
    assert [p["product_id"] for p in productos] == ["prod-b"]


@pytest.mark.asyncio
async def test_option_cache_is_not_shared_between_use_cases():
    first = owned_catalog(make_catalog())
    await first.search(SearchArguments(q="Nike"), customer_context())

    assert first._option_cache.get("categories") is not None
    assert make_catalog()._option_cache.get("categories") is None


def make_seeded_catalog():
    from src.modules.mod_catalog.adapters import fake_products

    return ManageCatalogUseCase(
        fake_products.FakeCatalogPort(),
        fake_products.FakeInventoryPort(),
        FakeConversationContext(),
        FakeUow(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("q", ["zapatillas Nike correr", "zapatillas para correr"])
async def test_search_with_use_brand_and_max_price_finds_nike_revolution(q):
    catalog = owned_catalog(make_seeded_catalog())
    result = await catalog.search(
        SearchArguments(q=q, marca="Nike", precioMax=350), customer_context()
    )
    products = result["bloques"][0]["datos"]["productos"]
    assert "prod-001" in [p["product_id"] for p in products]


@pytest.mark.asyncio
async def test_g6_zapatillas_filters_running_by_brand_and_max_price():
    def price(value: float) -> dict:
        return {
            "precio_regular": value, "precio_oferta": None, "currency": "PEN",
            "channel_id": "CHATBOT", "valid_from": "2020-01-01T00:00:00Z",
            "valid_until": None,
        }

    products = [
        {"product_id": "prod-running-200", "name": "Adidas Duramo SL",
         "categoria_id": "cat-running", "marca_id": "brand-adidas",
         "sku_base": "ADI-DUR"},
        {"product_id": "prod-running-400", "name": "Adidas Supernova Rise",
         "categoria_id": "cat-running", "marca_id": "brand-adidas",
         "sku_base": "ADI-SUP"},
        {"product_id": "prod-futbol-200", "name": "Adidas Predator",
         "categoria_id": "cat-futbol", "marca_id": "brand-adidas",
         "sku_base": "ADI-PRED"},
        {"product_id": "prod-ropa-100", "name": "Adidas Polo",
         "categoria_id": "cat-ropa", "marca_id": "brand-adidas",
         "sku_base": "ADI-POLO"},
    ]
    prices = {
        "ADI-DUR": price(200), "ADI-SUP": price(400),
        "ADI-PRED": price(200), "ADI-POLO": price(100),
    }
    catalog_port = G6RecordingCatalog(products=products, details={}, prices=prices)
    catalog = owned_catalog(make_catalog(catalog=catalog_port))

    result = await catalog.search(
        SearchArguments(q="zapatillas", marca="Adidas", precioMax=300),
        customer_context(),
    )

    sent = catalog_port.search_calls[0]
    assert sent["category_id"] == "cat-running"
    assert sent["brand_id"] == "brand-adidas"
    assert sent["max_price"] == 300
    products_out = result["bloques"][0]["datos"]["productos"]
    assert [product["product_id"] for product in products_out] == ["prod-running-200"]


@pytest.mark.asyncio
async def test_search_uso_is_applied_to_the_query():
    catalog = owned_catalog(make_seeded_catalog())
    result = await catalog.search(
        SearchArguments(q="zapatillas", uso="correr"), customer_context()
    )
    names = [p["name"] for p in result["bloques"][0]["datos"]["productos"]]
    assert names == ["Nike Revolution 7"]


@pytest.mark.asyncio
async def test_search_unmatched_uso_falls_back_to_plain_query():
    catalog = owned_catalog(make_seeded_catalog())
    result = await catalog.search(
        SearchArguments(q="zapatillas", uso="uso diario zzz"), customer_context()
    )
    assert result["total"] == 34


@pytest.mark.asyncio
async def test_plain_zapatillas_still_returns_every_shoe():
    catalog = owned_catalog(make_seeded_catalog())
    result = await catalog.search(SearchArguments(q="zapatillas"), customer_context())
    assert result["total"] == 34


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected_q", "expected_category"),
    [
        ("zapatillas de running", "running", "cat-zapatillas"),
        ("zapatillas para correr", "running", "cat-zapatillas"),
        ("zapatillas", None, "cat-zapatillas"),
        ("running", "running", None),
        ("correr", "running", None),
        ("CORRER", "running", None),
        ("trotar", "running", None),
        ("ZAPATILLAS DE RUNNING", "running", "cat-zapatillas"),
        ("Zapatillas Para Correr", "running", "cat-zapatillas"),
        ("polo de algodón", "algodon", "cat-polos"),
    ],
)
async def test_search_sends_normalized_q_without_stopwords(query, expected_q, expected_category):
    catalog_port = RecordingCatalog()
    catalog = owned_catalog(make_catalog(catalog=catalog_port))

    result = await catalog.search(SearchArguments(q=query), customer_context())

    assert result["bloques"][0]["tipo"] == "CARRUSEL_PRODUCTOS"
    assert result["bloques"][0]["datos"]["productos"]
    sent = catalog_port.search_calls[0]
    assert sent["q"] == expected_q
    assert sent["category_id"] == expected_category
    assert not (set((sent["q"] or "").split()) & STOPWORDS)


@pytest.mark.asyncio
async def test_literal_productos_needs_running_instead_of_correr():
    literal = LiteralCatalog()
    # This is the real G6 behavior the old test was hiding: "correr" is not in
    # the product descriptions, so the normalizer must translate it.
    assert (await literal.search_products(q="correr", category_id="cat-zapatillas"))["total"] == 0
    assert (await literal.search_products(q="running", category_id="cat-zapatillas"))["total"] > 0
    literal.search_calls.clear()

    catalog = owned_catalog(make_catalog(catalog=literal))
    result = await catalog.search(SearchArguments(q="zapatillas para correr"), customer_context())

    assert result["bloques"][0]["tipo"] == "CARRUSEL_PRODUCTOS"
    assert result["bloques"][0]["datos"]["productos"]
    sent = literal.search_calls[0]
    assert sent["q"] == "running"
    assert sent["category_id"] == "cat-zapatillas"


@pytest.mark.asyncio
async def test_offer_discovery_sends_normalized_q_without_stopwords():
    catalog_port = RecordingCatalog()
    catalog = owned_catalog(make_catalog(catalog=catalog_port))

    await catalog.search(
        SearchArguments(q="zapatillas de running", soloOfertas=True),
        customer_context(),
        discover_offers=True,
    )

    assert catalog_port.search_calls
    for sent in catalog_port.search_calls:
        assert sent["q"] == "running"
        assert sent["category_id"] == "cat-zapatillas"
        assert not (set((sent["q"] or "").split()) & STOPWORDS)


@pytest.mark.asyncio
async def test_availability_by_product_name_without_a_carousel():
    catalog = owned_catalog(make_seeded_catalog())
    result = await catalog.availability(
        AvailabilityArguments(nombre="Nike Revolution 7", talla="42", color="negro"),
        customer_context(),
    )
    assert result["texto"] == "Sí, hay stock disponible."


@pytest.mark.asyncio
async def test_detail_by_product_name_returns_the_product():
    catalog = owned_catalog(make_seeded_catalog())
    result = await catalog.detail(ProductArguments(nombre="la nike revolution 7"), customer_context())
    assert result["bloques"][0]["datos"]["producto"]["product_id"] == "prod-001"


@pytest.mark.asyncio
async def test_detail_by_ambiguous_name_offers_a_carousel_and_keeps_ordinals():
    catalog = owned_catalog(make_seeded_catalog())
    result = await catalog.detail(ProductArguments(nombre="Nike"), customer_context())
    assert result["bloques"][0]["tipo"] == "CARRUSEL_PRODUCTOS"
    assert "varios" in result["texto"]
    assert catalog._conversation_context.rows[CONVERSATION_ID].context["ultimoCarrusel"]


@pytest.mark.asyncio
async def test_detail_by_unknown_name_asks_for_more_detail():
    catalog = owned_catalog(make_seeded_catalog())
    result = await catalog.detail(ProductArguments(nombre="zzz inexistente"), customer_context())
    assert result["bloques"] == []
    assert "No encontré" in result["texto"]


def test_product_arguments_require_exactly_one_reference():
    with pytest.raises(ValueError):
        ProductArguments()
    with pytest.raises(ValueError):
        ProductArguments(nombre="Nike", productoRef=1)


@pytest.mark.asyncio
async def test_detail_text_summarizes_the_product_in_two_lines():
    """Not only name and price: sizes, colors and a question to move on (#388)."""
    catalog = owned_catalog(make_catalog())
    result = await catalog.detail(ProductArguments(product_id="prod-001"), customer_context())

    first, second = result["texto"].split("\n\n")
    assert first.startswith("Nike Revolution 7")
    assert second == "Tallas: 42 y 43 · Colores: negro y blanco. ¿En qué talla lo quieres?"


def _summary(**extra):
    return {"name": "Adidas Duramo SL", "price_text": "S/ 179.90", "availability": "DISPONIBLE",
            "offer_price": None, "regular_price": None, "variants": [], **extra}


@pytest.mark.parametrize(("summary", "expected"), [
    (_summary(offer_price=Decimal("179.90"), regular_price=Decimal("229.00"), variants=[
        {"talla": "42", "color": "Negro"}, {"talla": "38", "color": "Negro"}, {"talla": "40", "color": "Negro"}]),
     "Adidas Duramo SL está en oferta a S/ 179.90 (precio regular S/ 229.00).\n\n"
     "Tallas: 38, 40 y 42 · Colores: Negro. ¿En qué talla lo quieres?"),
    (_summary(variants=[{"talla": "M", "color": "Azul"}, {"talla": "S", "color": "Azul"}]),
     "Adidas Duramo SL: S/ 179.90.\n\nTallas: M y S · Colores: Azul. ¿En qué talla lo quieres?"),
    (_summary(), "Adidas Duramo SL: S/ 179.90.\n\n¿Lo agrego al carrito?"),
    (_summary(availability="AGOTADO", variants=[{"talla": "42", "color": None}]),
     "Adidas Duramo SL: S/ 179.90.\n\nTallas: 42. Ahora está agotado."),
])
def test_detail_text_variants(summary, expected):
    from src.modules.mod_catalog.application.manage_catalog_use_case import ManageCatalogUseCase

    assert ManageCatalogUseCase._detail_text(summary) == expected
