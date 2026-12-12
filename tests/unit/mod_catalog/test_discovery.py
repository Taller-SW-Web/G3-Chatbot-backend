"""H4-F6 behavioral contracts, fake persistence and real HTTP request assertions."""
import asyncio
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.modules.mod_catalog.adapters.fake_products import FakeCatalogPort, FakeInventoryPort
from src.modules.mod_catalog.adapters.http.catalog_router import create_catalog_router
from src.modules.mod_catalog.adapters.inventory_client import InventoryClient
from src.modules.mod_catalog.adapters.products_client import ProductsClient
from src.modules.mod_catalog.application.manage_catalog_use_case import CatalogError, ManageCatalogUseCase
from src.modules.mod_catalog.application.tools import (
    EmptyArguments,
    ProductArguments,
    PromotionArguments,
    RecommendationArguments,
    SearchArguments,
    build_tool_registry,
)
from src.modules.mod_catalog.domain.offer_policy import price_projection, promotion_summaries
from src.modules.mod_chat.application.tools.action_dispatcher import ActionDispatcher
from src.modules.mod_chat.application.tools.catalog_handlers import build_catalog_handlers
from src.shared.application.tools.tool_registry import ExecutionContext
from src.shared.domain.module_errors import ModuleUnavailableError
from src.shared.infrastructure.auth.service_token_provider import SecurityServiceTokenProvider
from src.shared.infrastructure.http.problem import register_problem_handlers
from tests.fakes.fake_commerce import FakeConversationContext, FakeUow

NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
PROMO = {"promotion_id": "sale", "name": "Campaña", "status": "ACTIVA",
         "valid_from": "2026-01-01T00:00:00Z", "valid_until": None, "channels": []}
PRICE = {"precio_regular": "299.90", "precio_oferta": "239.90", "currency": "PEN",
         "valid_from": "2026-01-01T00:00:00Z", "valid_until": "2027-01-01T00:00:00Z"}


def service(statuses=None):
    products = [{"product_id": str(i), "name": f"Running {i}", "category_id": "cat-zapatillas",
                 "marca_id": "a" if i < 6 else "b", "marca": {"name": "Marca A" if i < 6 else "Marca B"}, "sku_base": f"SKU{i}", "precio_regular": 100 + i}
                for i in range(8)]
    catalog = FakeCatalogPort(products=products, details={}, prices={
        f"SKU{i}": {**PRICE, "sku": f"SKU{i}", "precio_regular": 100 + i,
                       "precio_oferta": 80 + i} for i in range(8)})
    conversation_context = FakeConversationContext()
    cid = uuid.uuid4()
    conversation_context.add_conversation(cid, anonymous_sid="owner")
    context = ExecutionContext(conversacion_id=str(cid), chat_sid="owner")
    uc = ManageCatalogUseCase(catalog, FakeInventoryPort(statuses, default="DISPONIBLE"), conversation_context, FakeUow())
    return uc, context


def test_offer_rounding_expiry_and_missing_price():
    result = price_projection(PRICE, NOW)
    assert result["price"] == Decimal("239.90") and result["savings_pct"] == 20
    assert price_projection({**PRICE, "valid_until": "2026-02-01T00:00:00Z"}, NOW)["offer_price"] is None
    assert price_projection({})["price"] is None
    assert price_projection({**PRICE, "valid_from": None})["offer_price"] is None


@pytest.mark.parametrize("change", [{"currency": "USD"}, {"precio_regular": "NaN"},
    {"precio_oferta": -1}, {"valid_until": "invalid"}, {"valid_from": "2026-01-01"}])
def test_invalid_prices_rejected(change):
    with pytest.raises(ValueError):
        price_projection({**PRICE, **change}, NOW)


def test_promotions_only_active_current_channel_and_safe_fields():
    rows = [{**PROMO, "coupon_code": "SECRET", "benefit": "invented"},
            {**PROMO, "channels": ["RETAIL"]}, {**PROMO, "status": "INACTIVA"},
            {**PROMO, "valid_until": "2026-02-01T00:00:00Z"}]
    summaries = promotion_summaries(rows, NOW)
    assert len(summaries) == 1
    assert set(summaries[0]) == {"promotion_id", "name", "valid_from", "valid_until"}
    assert "SECRET" not in str(summaries)
    assert promotion_summaries([], NOW) == []


@pytest.mark.parametrize("budget", [-1, float("inf"), float("nan")])
def test_recommendation_schema_rejects_bad_budget(budget):
    with pytest.raises(ValidationError):
        RecommendationArguments(actividad="running", presupuestoMax=budget)


@pytest.mark.asyncio
async def test_recommendations_budget_diversity_exclusion_and_ordinals():
    uc, ctx = service({"SKU0": "AGOTADO", "SKU1": "INDETERMINADO"})
    result = await uc.recommend(RecommendationArguments(actividad="running", presupuestoMax=100), ctx)
    rows = result["bloques"][0]["datos"]["productos"]
    assert len(rows) == 5 and len({row["brand"] for row in rows}) == 2
    assert all(row["price"] <= 100 and row["product_id"] != "0" for row in rows)
    assert all(row["recommendation_reason"] == f"{row['short_description']} · {row['price_text']}" for row in rows)
    memory = await uc._read_memory(uuid.UUID(ctx.conversacion_id))
    assert memory["ultimoCarrusel"] == [row["product_id"] for row in rows]
    detail = await uc.detail(ProductArguments(productoRef=1), ctx)
    assert detail["bloques"][0]["datos"]["producto"]["product_id"] == rows[0]["product_id"]


@pytest.mark.asyncio
async def test_clarifications_persist_two_max_and_refusal_chip():
    uc, ctx = service()
    args = RecommendationArguments(actividad="fútbol", destinatario="hijo")
    for count in (1, 2):
        result = await uc.recommend(args, ctx)
        actions = result["bloques"][0]["datos"]["acciones"]
        assert actions[-1]["payload"]["omitirPreguntas"]
        assert (await uc._read_memory(uuid.UUID(ctx.conversacion_id)))["recommendationQuestions"] == count
    assert (await uc.recommend(args, ctx))["bloques"] == []


@pytest.mark.asyncio
async def test_outfit_asks_gender_before_recommending():
    uc, ctx = service()
    result = await uc.recommend(
        RecommendationArguments(actividad="running", uso="outfit"), ctx
    )
    actions = result["bloques"][0]["datos"]["acciones"]
    assert [action["etiqueta"] for action in actions] == [
        "Hombre", "Mujer", "Unisex", "Muéstrame opciones",
    ]
    assert (await uc._read_memory(uuid.UUID(ctx.conversacion_id)))["recommendationQuestions"] == 1


@pytest.mark.asyncio
async def test_missing_availability_excludes_recommendations_as_partial():
    uc, ctx = service()
    uc._inventory.get_availability = AsyncMock(return_value=[])
    result = await uc.recommend(RecommendationArguments(actividad="running"), ctx)
    assert result["partial"] is True and result["bloques"] == []


@pytest.mark.asyncio
async def test_cross_sell_persistence_once_silence_resume_and_no_leakage():
    uc, ctx = service({"SKU1": "INDETERMINADO", "SKU2": "AGOTADO"})
    rows = await uc.cross_sell("0", ctx)
    assert len(rows[0]["datos"]["productos"]) == 1
    # Only the carousel: no "No, gracias" chip (#389); the text still silences.
    assert [row["tipo"] for row in rows] == ["CARRUSEL_PRODUCTOS"]
    reloaded = ManageCatalogUseCase(uc._catalog, uc._inventory, uc._conversation_context, uc._uow)
    assert await reloaded.cross_sell("0", ctx) == []
    await reloaded.silence(EmptyArguments(), ctx)
    assert await reloaded.cross_sell("4", ctx) == []
    resumed = await reloaded.recommend(RecommendationArguments(actividad="complementos"), ctx)
    assert resumed["bloques"]
    other = uuid.uuid4()
    uc._conversation_context.add_conversation(other, anonymous_sid="second")
    assert await uc.cross_sell("0", ExecutionContext(conversacion_id=str(other), chat_sid="second"))
    with pytest.raises(CatalogError):
        await uc.cross_sell("0", ExecutionContext(conversacion_id=str(other), chat_sid="owner"))


@pytest.mark.asyncio
async def test_direct_actions_share_tools_and_promotion_errors_are_not_empty():
    uc, ctx = service()
    registry = build_tool_registry(build_catalog_handlers(uc))
    dispatcher = ActionDispatcher(registry)
    result = await dispatcher.despachar({"tipo": "RECOMENDAR_PRODUCTOS", "payload": {"actividad": "running"}}, ctx)
    assert result.code == "OK" and result.data["bloques"][0]["datos"]["variant"] == "recomendacion"
    uc._catalog.list_promotions = AsyncMock(side_effect=ModuleUnavailableError("productos"))
    result = await dispatcher.despachar({"tipo": "VER_OFERTAS", "payload": {}}, ctx)
    assert result.code == "OK"
    assert result.data["bloques"][0]["datos"]["unavailable"] is True


def test_anonymous_rest_promotions_and_offer_page_scope():
    uc, _ = service()
    uc._catalog.list_promotions = AsyncMock(return_value=[PROMO])
    app = FastAPI()
    register_problem_handlers(app)
    app.include_router(create_catalog_router(lambda: uc))
    with TestClient(app) as client:
        assert client.get("/catalogo/promociones").json()["items"][0]["name"] == "Campaña"
        response = client.get("/catalogo/productos?soloOfertas=true")
        assert response.status_code == 200
        body = response.json()
        # Page 1 discovers offers across the catalog instead of only the page.
        assert body["total_scope"] == "catalog" and body["total"] == len(body["items"]) == 8


@pytest.mark.asyncio
async def test_actual_http_bearer_canal_candidates_and_retry_after():
    requests = []
    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/recomendaciones"):
            return httpx.Response(200, json={"recommendations": []})
        if request.url.path.endswith("/productos"):
            return httpx.Response(429, json={"code": "RATE_LIMIT"}, headers={"Retry-After": "12"})
        return httpx.Response(200, json={"items": []})
    client = httpx.AsyncClient(base_url="https://g6/api/v1/", transport=httpx.MockTransport(respond))
    provider = AsyncMock()
    provider.get_token.return_value = "service-token"
    products = ProductsClient("https://g6/api/v1", client=client, service_token_provider=provider)
    inventory = InventoryClient("https://g6/api/v1", client=client, service_token_provider=provider)
    await products.list_promotions(correlation_id=str(uuid.uuid4()))
    await products.get_recommendations("product with spaces")
    await inventory.get_availability(["A"])
    assert all(request.headers["Authorization"] == "Bearer service-token" for request in requests)
    assert dict(requests[0].url.params) == {"canal": "CHATBOT", "vigentes": "true"}
    assert dict(requests[1].url.params) == {"productoId": "product with spaces", "canal": "CHATBOT"}
    from src.shared.domain.module_errors import ModuleRequestError
    with pytest.raises(ModuleRequestError) as error:
        await products.search_products()
    assert error.value.retry_after == "12" and "estado" not in requests[-1].url.params
    await client.aclose()


@pytest.mark.asyncio
async def test_shared_token_provider_single_refresh_under_concurrency():
    requests = []
    async def respond(request):
        requests.append(request)
        await asyncio.sleep(0)
        return httpx.Response(200, json={"accessToken": "service", "expiresIn": 900})
    async with httpx.AsyncClient(base_url="https://g7", transport=httpx.MockTransport(respond)) as client:
        provider = SecurityServiceTokenProvider("https://g7", "modulo-chatbot", "test-secret", client=client)
        assert await asyncio.gather(*(provider.get_token() for _ in range(5))) == ["service"] * 5
        assert len(requests) == 1 and b"grant_type=client_credentials" in requests[0].content


@pytest.mark.asyncio
async def test_offers_filter_products_but_not_promotion_list_and_cache():
    uc, ctx = service()
    uc._catalog.list_promotions = AsyncMock(return_value=[PROMO])
    result = await uc.offers(PromotionArguments(marca="Nike"), ctx)
    assert result["bloques"][0]["datos"]["promociones"][0]["name"] == "Campaña"
    await uc.promotions()
    assert uc._catalog.list_promotions.await_count == 1


@pytest.mark.asyncio
async def test_successful_cart_add_survives_merchandising_failure():
    from tests.unit.mod_cart.test_cart_use_case import CONVERSATION_ID, make_caller, make_cart_use_case, owned
    cart, conversations = make_cart_use_case()
    owned(cart, conversations)
    cart._discovery = AsyncMock()
    cart._discovery.cross_sell.side_effect = ModuleUnavailableError("productos")
    result = await cart.add(make_caller(), CONVERSATION_ID, sku="NIK-REV7-42-NEG")
    assert result["code"] == "OK"
    assert (await cart.view(make_caller(), CONVERSATION_ID))["bloques"][0]["datos"]["lineas"][0]["cantidad"] == 1
    assert cart._uow.commits > 0


@pytest.mark.asyncio
async def test_cart_expired_offer_notice_and_authoritative_evaluation():
    from tests.unit.mod_cart.test_cart_use_case import CONVERSATION_ID, make_caller, make_cart_use_case, owned
    cart, conversations = make_cart_use_case()
    owned(cart, conversations)
    cart._catalog._prices["NIK-REV7-42-NEG"] = {**PRICE, "sku": "NIK-REV7-42-NEG"}
    await cart.add(make_caller(), CONVERSATION_ID, sku="NIK-REV7-42-NEG")
    memory = await conversations.get_context(CONVERSATION_ID)
    memory["cartOfferPrices"]["NIK-REV7-42-NEG"]["offer_valid_until"] = "2026-01-02T00:00:00Z"
    await conversations.save_context(CONVERSATION_ID, memory)
    cart._catalog._prices["NIK-REV7-42-NEG"]["valid_until"] = "2026-01-02T00:00:00Z"
    cart._catalog.evaluate_promotions = AsyncMock(return_value={"original_amount": "299.90",
        "discount_amount": "10.00", "result_amount": "289.90", "currency": "PEN", "reason": "Campaña aplicada"})
    result = await cart.view(make_caller(), CONVERSATION_ID)
    data = result["bloques"][0]["datos"]
    assert data["total"] == 289.9 and data["promotion_reason"] == "Campaña aplicada"
    assert any("La oferta de" in notice and "299.90" in notice for notice in data["avisos"])
    assert data["descuentos"][0]["nombre"] == "Ofertas"


@pytest.mark.asyncio
async def test_streamed_recommendations_reject_model_factual_justification():
    from src.modules.mod_chat.adapters.registry_tool_adapter import RegistryToolAdapter
    from tests.unit.mod_chat.test_interpret_and_respond_use_case import build, reply, run, tool_turn
    discovery, _ = service()
    adapter = RegistryToolAdapter(build_tool_registry(build_catalog_handlers(discovery)))
    engine, conversation, messages, _, _, _ = build([
        tool_turn("need", "recomendar_productos", {"actividad": "running"}),
        reply("Todas son impermeables y tienen suela de carbono.")], tools=adapter)
    discovery._conversation_context = conversation
    events = await run(engine, conversation)
    final = events[-1].message
    assert "impermeables" not in str([getattr(event, "text", "") for event in events])
    assert "impermeables" not in final.text and "carbono" not in final.text
    # Server-derived intro; the cards carry each product (#387).
    assert final.text.startswith("Te dejo ")
    assert final.blocks["blocks"][0]["datos"]["variant"] == "recomendacion"
    assert messages.rows[-1]["text"] == final.text


@pytest.mark.asyncio
@pytest.mark.parametrize("pending,text,expected", [
    (True, "no, gracias", "silenciar_complementos"),
    (False, "no, gracias", None),
    (True, "no quiero ese color", None),
])
async def test_stream_refusal_only_silences_pending_cross_sell(pending, text, expected):
    from src.modules.mod_chat.ports.tool_executor_port import ToolResult
    from tests.fakes.fake_tool_executor import FakeToolExecutor
    from tests.unit.mod_chat.test_interpret_and_respond_use_case import build, reply, run
    tools = FakeToolExecutor({"silenciar_complementos": ToolResult("OK", {"texto": "Silenciado"})})
    engine, conversation, _, _, _, _ = build([reply("Respuesta normal")], tools=tools)
    conversation.context = {"crossSellPending": pending}
    await run(engine, conversation, text)
    assert [value[0] for value in tools.executed] == ([expected] if expected else [])


@pytest.mark.asyncio
async def test_below_budget_reports_only_observed_minimum():
    uc, ctx = service()
    result = await uc.recommend(RecommendationArguments(actividad="running", presupuestoMax=30), ctx)
    assert "S/ 80.00" in result["texto"]
    assert result["bloques"][0]["datos"]["acciones"][0]["payload"]["presupuestoMax"] == 80


@pytest.mark.asyncio
async def test_missing_prices_are_null_and_cannot_be_recommended():
    uc, ctx = service()
    uc._catalog.get_prices = AsyncMock(return_value=[])
    with pytest.raises(CatalogError):
        await uc.search(SearchArguments(q="running"), ctx)
    with pytest.raises(CatalogError):
        await uc.recommend(RecommendationArguments(actividad="running"), ctx)


@pytest.mark.asyncio
async def test_cross_sell_provider_failure_returns_empty_and_logs(caplog):
    uc, ctx = service()
    uc._catalog.get_recommendations = AsyncMock(side_effect=ModuleUnavailableError("productos"))
    with caplog.at_level("WARNING"):
        assert await uc.cross_sell("0", ctx) == []
    assert "cross-sell unavailable" in caplog.text


@pytest.mark.asyncio
async def test_cross_sell_persistence_failure_propagates():
    uc, ctx = service({"SKU1": "INDETERMINADO", "SKU2": "AGOTADO"})
    uc._conversation_context.get_context_for_update = AsyncMock(side_effect=RuntimeError("db down"))
    with pytest.raises(RuntimeError, match="db down"):
        await uc.cross_sell("0", ctx)


@pytest.mark.asyncio
async def test_offers_provider_failure_degrades_branch_and_logs(caplog):
    uc, ctx = service()
    uc.search = AsyncMock(side_effect=ModuleUnavailableError("productos"))
    with caplog.at_level("WARNING"):
        result = await uc.offers(PromotionArguments(), ctx)
    assert result["partial"] and result["bloques"][0]["tipo"] == "LISTA_PROMOCIONES"
    assert "offers branch 'products' degraded" in caplog.text


@pytest.mark.asyncio
async def test_offers_programming_error_in_products_branch_propagates():
    uc, ctx = service()
    uc.search = AsyncMock(side_effect=TypeError("bug"))
    with pytest.raises(TypeError, match="bug"):
        await uc.offers(PromotionArguments(), ctx)


@pytest.mark.asyncio
async def test_running_recommendation_includes_a_garment_besides_footwear():
    """Shirts never say "running": they are searched without it and get a slot (#386)."""
    shoes = [{"product_id": f"z{i}", "name": f"Running {i}", "categoria_id": "cat-zapatillas",
              "marca_id": "a" if i % 2 else "b", "marca": {"name": "Marca A" if i % 2 else "Marca B"},
              "sku_base": f"SKUZ{i}", "precio_regular": 200 + i} for i in range(6)]
    shirts = [{"product_id": "p0", "name": "Camiseta Entrada 22", "categoria_id": "cat-polos",
               "marca_id": "a", "marca": {"name": "Marca A"}, "sku_base": "SKUP0", "precio_regular": 79}]
    prices = {row["sku_base"]: {**PRICE, "sku": row["sku_base"], "precio_regular": row["precio_regular"],
                                "precio_oferta": None} for row in shoes + shirts}
    catalog = FakeCatalogPort(products=shoes + shirts, details={}, prices=prices)
    conversation_context = FakeConversationContext()
    cid = uuid.uuid4()
    conversation_context.add_conversation(cid, anonymous_sid="owner")
    ctx = ExecutionContext(conversacion_id=str(cid), chat_sid="owner")
    uc = ManageCatalogUseCase(catalog, FakeInventoryPort(None, default="DISPONIBLE"), conversation_context, FakeUow())

    result = await uc.recommend(
        RecommendationArguments(actividad="running", uso="outfit", genero="Hombre"), ctx)

    ids = [row["product_id"] for row in result["bloques"][0]["datos"]["productos"]]
    assert len(ids) == 5
    assert "p0" in ids
    assert sum(product_id.startswith("z") for product_id in ids) == 4


def _typed_catalog():
    """Shoes, shirts and bags; the spy records which categories were searched."""
    def row(pid, cat, sku, brand):
        return {"product_id": pid, "name": f"Running {pid}" if cat == "cat-zapatillas" else f"Camiseta {pid}", "categoria_id": cat, "marca_id": brand,
                "marca": {"name": f"Marca {brand}"}, "sku_base": sku, "precio_regular": 100}
    rows = ([row(f"z{i}", "cat-zapatillas", f"SKUZ{i}", "a" if i % 2 else "b") for i in range(6)]
            + [row(f"p{i}", "cat-polos", f"SKUP{i}", "a") for i in range(3)])
    prices = {r["sku_base"]: {**PRICE, "sku": r["sku_base"], "precio_regular": 100, "precio_oferta": None}
              for r in rows}
    catalog = FakeCatalogPort(products=rows, details={}, prices=prices)
    searched = []
    original = catalog.search_products

    async def spy(**kwargs):
        searched.append(kwargs.get("category_id"))
        return await original(**kwargs)
    catalog.search_products = spy
    conversation_context = FakeConversationContext()
    cid = uuid.uuid4()
    conversation_context.add_conversation(cid, anonymous_sid="owner")
    ctx = ExecutionContext(conversacion_id=str(cid), chat_sid="owner")
    uc = ManageCatalogUseCase(catalog, FakeInventoryPort(None, default="DISPONIBLE"), conversation_context, FakeUow())
    return uc, ctx, searched


@pytest.mark.asyncio
async def test_gym_with_product_type_searches_only_that_category():
    uc, ctx, searched = _typed_catalog()
    result = await uc.recommend(RecommendationArguments(actividad="gym", tipoProducto="zapatillas"), ctx)
    ids = [row["product_id"] for row in result["bloques"][0]["datos"]["productos"]]
    assert searched == ["cat-zapatillas"]
    assert len(ids) == 5 and all(i.startswith("z") for i in ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("tipo", [None, "algo inexistente"])
async def test_activity_without_resolvable_type_searches_only_main_category(tipo):
    uc, ctx, searched = _typed_catalog()
    result = await uc.recommend(RecommendationArguments(actividad="correr", tipoProducto=tipo), ctx)
    ids = [row["product_id"] for row in result["bloques"][0]["datos"]["productos"]]
    assert searched == ["cat-zapatillas"]
    assert ids and all(i.startswith("z") for i in ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("actividad", ["jugar fútbol", "para la pichanga", "Fútbol"])
async def test_known_sport_inside_a_phrase_is_never_outside_sports(actividad):
    uc, ctx, _ = _typed_catalog()
    result = await uc.recommend(RecommendationArguments(actividad=actividad), ctx)
    assert "Somos una tienda deportiva" not in result["texto"]
    assert result["texto"] == "¿En qué superficie juega?"


@pytest.mark.asyncio
async def test_running_phrase_recommends_running_instead_of_out_of_sports():
    uc, ctx, searched = _typed_catalog()
    result = await uc.recommend(RecommendationArguments(actividad="ropa para salir a correr"), ctx)
    assert "Somos una tienda deportiva" not in result["texto"]
    assert searched == ["cat-zapatillas"]


@pytest.mark.asyncio
async def test_activity_with_empty_main_category_falls_back_to_its_other_categories():
    # "gym": main category Polos has nothing for "gimnasio"; never answer empty when the
    # activity's other categories have stock.
    uc, ctx, searched = _typed_catalog()
    result = await uc.recommend(RecommendationArguments(actividad="gym"), ctx)
    ids = [row["product_id"] for row in result["bloques"][0]["datos"]["productos"]]
    assert searched[0] == "cat-polos" and "cat-zapatillas" in searched[1:]
    assert ids and all(i.startswith("z") for i in ids)


@pytest.mark.asyncio
async def test_outfit_keeps_activity_categories():
    uc, ctx, searched = _typed_catalog()
    await uc.recommend(RecommendationArguments(actividad="gym", uso="outfit", genero="Mujer"), ctx)
    assert sorted(searched) == ["cat-polos", "cat-zapatillas"]


@pytest.mark.asyncio
async def test_non_sports_activity_without_results_answers_friendly_with_quick_actions():
    uc, ctx, _ = _typed_catalog()
    result = await uc.recommend(RecommendationArguments(actividad="salir de fiesta"), ctx)
    assert "Somos una tienda deportiva" in result["texto"] and "salir de fiesta" in result["texto"]
    assert [b["tipo"] for b in result["bloques"]] == ["ACCIONES_RAPIDAS"]
    assert [a["etiqueta"] for a in result["bloques"][0]["datos"]["acciones"]] == [
        "Ver ropa deportiva", "Ver zapatillas casuales"]


@pytest.mark.asyncio
async def test_complementos_without_cross_sell_context_is_not_out_of_sports():
    uc, ctx, _ = _typed_catalog()
    result = await uc.recommend(RecommendationArguments(actividad="complementos"), ctx)
    assert "Somos una tienda deportiva" not in result["texto"]
