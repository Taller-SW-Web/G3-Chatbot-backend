"""A broken G6 collection is a 503, never a 404 (#294).

The catalog is the entry point of the demo and of the purchase flow: when the
Productos host answers a proxy 404/HTML page or times out, the customer must
read "service unavailable" (retryable) instead of "resource not found". Resource
reads keep their contract 404 (`RECURSO_NO_ENCONTRADO` on detail), and a single
stale product never empties a valid page.

HTTP evidence here is `respx`/`MockTransport` only: it never claims a live G6
call.
"""
import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.modules.mod_catalog.adapters.http.catalog_router import create_catalog_router
from src.modules.mod_catalog.adapters.inventory_client import InventoryClient
from src.modules.mod_catalog.adapters.products_client import ProductsClient
from src.modules.mod_catalog.application.manage_catalog_use_case import ManageCatalogUseCase
from src.shared.domain.module_errors import ModuleRequestError, ModuleUnavailableError
from src.shared.infrastructure.http.correlation import CorrelationMiddleware
from src.shared.infrastructure.http.problem import register_problem_handlers

BASE = "http://g6.test"
CORRELATION_ID = "5d1b1c62-2a3f-4d1e-9d33-9c1f4a3c1a11"

NOT_FOUND_JSON = {"code": "RECURSO_NO_ENCONTRADO", "title": "No encontrado"}
HTML_404 = "<html><body>Azure Container App - Unavailable</body></html>"


def make_products(client=None) -> ProductsClient:
    return ProductsClient(BASE, client=client)


def collection_calls(catalog: ProductsClient, inventory: InventoryClient):
    """Every Productos read whose 404 cannot mean "this row does not exist"."""
    return {
        "search_products": lambda: catalog.search_products(q="zapatillas"),
        "list_categories": catalog.list_categories,
        "list_brands": catalog.list_brands,
        "get_prices": lambda: catalog.get_prices(["SKU-1"]),
        "list_promotions": catalog.list_promotions,
        "evaluate_promotions": lambda: catalog.evaluate_promotions(
            [{"sku": "SKU-1", "quantity": 1}]
        ),
        "get_availability": lambda: inventory.get_availability(["SKU-1"]),
        "verify_quantities": lambda: inventory.verify_quantities(
            [{"sku": "SKU-1", "quantity": 1}]
        ),
    }


def resource_calls(catalog: ProductsClient):
    """Resource reads: a 404 with a contract body is a real "not found"."""
    return {
        "get_product_detail": lambda: catalog.get_product_detail("prod-missing"),
        "get_price": lambda: catalog.get_price("SKU-MISSING"),
    }


def _collection_client() -> tuple[ProductsClient, InventoryClient]:
    return make_products(), InventoryClient(BASE)


@pytest.mark.asyncio
@respx.mock
async def test_collection_404_json_is_upstream_unavailable_for_every_read():
    respx.route(method="GET", url__regex=rf"^{BASE}/.*").mock(
        return_value=httpx.Response(404, json=NOT_FOUND_JSON)
    )
    respx.route(method="POST", url__regex=rf"^{BASE}/.*").mock(
        return_value=httpx.Response(404, json=NOT_FOUND_JSON)
    )
    catalog, inventory = _collection_client()
    for name, call in collection_calls(catalog, inventory).items():
        with pytest.raises(ModuleUnavailableError) as error:
            await call()
        assert error.value.module == "productos", name
        assert error.value.detail, name


@pytest.mark.asyncio
@respx.mock
async def test_collection_404_html_is_upstream_unavailable_and_keeps_retry_after():
    respx.route(method="GET", url__regex=rf"^{BASE}/.*").mock(
        return_value=httpx.Response(
            404, text=HTML_404, headers={"Retry-After": "30"}
        )
    )
    catalog, inventory = _collection_client()
    for name in ("search_products", "list_promotions", "get_availability"):
        with pytest.raises(ModuleUnavailableError) as error:
            await collection_calls(catalog, inventory)[name]()
        assert error.value.retry_after == "30", name


@pytest.mark.asyncio
@respx.mock
async def test_timeout_on_a_collection_read_is_upstream_unavailable():
    respx.route(method="GET", url__regex=rf"^{BASE}/.*").mock(
        side_effect=httpx.ReadTimeout("G6 took longer than the stage budget")
    )
    catalog, inventory = _collection_client()
    for name in ("search_products", "list_categories", "get_availability"):
        with pytest.raises(ModuleUnavailableError):
            await collection_calls(catalog, inventory)[name]()


@pytest.mark.asyncio
@respx.mock
async def test_resource_reads_keep_their_contract_404():
    respx.route(method="GET", url__regex=rf"^{BASE}/(productos|precios)/.*").mock(
        return_value=httpx.Response(404, json=NOT_FOUND_JSON)
    )
    catalog = make_products()
    for name, call in resource_calls(catalog).items():
        with pytest.raises(ModuleRequestError) as error:
            await call()
        assert (error.value.status, error.value.code) == (404, "RECURSO_NO_ENCONTRADO"), name


# -- Router: the published contract of the collection endpoints ------------------


def _use_case(transport: httpx.MockTransport) -> ManageCatalogUseCase:
    client = httpx.AsyncClient(transport=transport, base_url=BASE)
    return ManageCatalogUseCase(
        catalog=ProductsClient(BASE, client=client),
        inventory=InventoryClient(BASE, client=client),
        conversation_context=object(),
        uow=object(),
    )


def _client(use_case: ManageCatalogUseCase) -> TestClient:
    app = FastAPI()
    app.add_middleware(CorrelationMiddleware)
    register_problem_handlers(app)
    app.include_router(create_catalog_router(lambda: use_case), prefix="/api/v1")
    return TestClient(app)


def _routed(routes: dict[str, httpx.Response]) -> httpx.MockTransport:
    """Exact-path answers; anything else is an empty valid Productos page."""

    def handler(request: httpx.Request) -> httpx.Response:
        response = routes.get(request.url.path)
        if response is None:
            return httpx.Response(200, json={"items": [], "categories": [], "brands": []})
        return response

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    ("path", "upstream_path"),
    [
        ("/api/v1/catalogo/productos", "/productos"),
        ("/api/v1/catalogo/promociones", "/promociones"),
    ],
)
def test_collection_endpoint_answers_503_instead_of_404(path, upstream_path):
    transport = _routed({
        upstream_path: httpx.Response(
            404, json=NOT_FOUND_JSON, headers={"Retry-After": "45"}
        ),
    })
    response = _client(_use_case(transport)).get(path, headers={"X-Correlation-Id": CORRELATION_ID})

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["code"] == "SERVICIO_NO_DISPONIBLE"
    assert body["code"] != "RECURSO_NO_ENCONTRADO"
    assert response.headers["Retry-After"] == "45"
    assert body["correlationId"] == CORRELATION_ID


def test_collection_endpoint_answers_503_when_g6_serves_html():
    transport = _routed({"/productos": httpx.Response(404, text=HTML_404)})
    response = _client(_use_case(transport)).get("/api/v1/catalogo/productos")

    assert response.status_code == 503, response.text
    assert response.json()["code"] == "SERVICIO_NO_DISPONIBLE"


def test_collection_endpoint_answers_503_when_g6_times_out():
    transport = httpx.MockTransport(lambda request: (_ for _ in ()).throw(
        httpx.ConnectTimeout("G6 unreachable")
    ))
    response = _client(_use_case(transport)).get("/api/v1/catalogo/promociones")

    assert response.status_code == 503, response.text
    assert response.json()["code"] == "SERVICIO_NO_DISPONIBLE"


def test_resource_endpoint_keeps_the_product_not_found_answer():
    transport = _routed({"/productos/prod-missing": httpx.Response(404, json=NOT_FOUND_JSON)})
    response = _client(_use_case(transport)).get("/api/v1/catalogo/productos/prod-missing")

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "PRODUCTO_NO_DISPONIBLE"


def test_one_stale_product_does_not_turn_the_page_into_an_error():
    transport = _routed({
        "/productos": httpx.Response(200, json={
            "items": [{"product_id": "gone"}, {"product_id": "good"}], "total": 2,
        }),
        "/productos/gone": httpx.Response(404, json=NOT_FOUND_JSON),
        "/productos/good": httpx.Response(200, json={
            "product_id": "good", "name": "Zapatilla good", "slug": "good",
            "marca": {"name": "Marca"}, "images": [], "tiene_variantes": True,
            "variants": [{"sku": "GOOD-42", "identifying_attributes": [
                {"nombre": "Talla", "valor": "42"},
            ]}],
        }),
        "/precios": httpx.Response(200, json={"items": [
            {"sku": "GOOD-42", "precio_regular": "100.00", "precio_oferta": None,
             "currency": "PEN", "valid_from": "2026-01-01T00:00:00Z", "valid_until": None},
        ]}),
        "/inventario/disponibilidad/comercial": httpx.Response(200, json={"items": [
            {"sku": "GOOD-42", "status": "DISPONIBLE"},
        ]}),
    })
    response = _client(_use_case(transport)).get("/api/v1/catalogo/productos")

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["product_id"] for item in body["items"]] == ["good"]


def test_partial_page_still_answers_200_with_partial_true():
    """A detail 5xx degrades the page (partial) instead of failing the collection."""
    detail = {
        "product_id": "good", "name": "Zapatilla good", "slug": "good",
        "marca": {"name": "Marca"}, "images": [], "tiene_variantes": True,
        "variants": [{"sku": "GOOD-42", "identifying_attributes": [
            {"nombre": "Talla", "valor": "42"},
        ]}],
    }
    transport = _routed({
        "/productos": httpx.Response(200, json={
            "items": [{"product_id": "flaky"}, {"product_id": "good"}], "total": 2,
        }),
        "/productos/flaky": httpx.Response(500, json={"code": "ERROR_INTERNO"}),
        "/productos/good": httpx.Response(200, json=detail),
        "/precios": httpx.Response(200, json={"items": [
            {"sku": "GOOD-42", "precio_regular": "100.00", "precio_oferta": None,
             "currency": "PEN", "valid_from": "2026-01-01T00:00:00Z", "valid_until": None},
        ]}),
        "/inventario/disponibilidad/comercial": httpx.Response(200, json={"items": [
            {"sku": "GOOD-42", "status": "DISPONIBLE"},
        ]}),
    })
    response = _client(_use_case(transport)).get("/api/v1/catalogo/productos")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["partial"] is True
    assert [item["product_id"] for item in body["items"]] == ["good"]
