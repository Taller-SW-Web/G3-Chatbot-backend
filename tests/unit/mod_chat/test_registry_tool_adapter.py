"""RegistryToolAdapter: ToolExecutorPort over the ToolRegistry (SPEC-05 Req. 3 and 6)."""
import uuid
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, ConfigDict

from src.infrastructure.discovery import configure_modules
from src.modules.mod_catalog.application.tools import build_tool_registry
from src.modules.mod_chat import module as chat_module
from src.modules.mod_chat.adapters.registry_tool_adapter import RegistryToolAdapter
from src.modules.mod_chat.module import provide_tool_executor
from src.modules.mod_chat.ports.tool_executor_port import ToolExecutionContext, ToolExecutorPort
from src.shared.application.tools.tool_registry import (
    ExecutionContext,
    ToolDefinition,
    ToolRegistry,
)
from src.shared.application.tools.tool_registry import (
    ToolResult as RegistryResult,
)
from src.shared.infrastructure.di.registry import registry as capabilities

CONVERSATION = uuid.uuid4()
CUSTOMER = uuid.uuid4()
ANA = ToolExecutionContext(CONVERSATION, CUSTOMER, None)
ANONYMOUS = ToolExecutionContext(CONVERSATION, None, "sid-1")


class _NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


def adapter_with(**handlers):
    return RegistryToolAdapter(build_tool_registry(handlers))


def test_definitions_map_the_catalog_to_llm_tool_definitions():
    adapter = adapter_with(ver_carrito=AsyncMock())
    definitions = {d.name: d for d in adapter.definitions()}
    assert set(definitions) == {"solicitar_registro", "ver_carrito"}
    assert definitions["ver_carrito"].description.startswith("Ver el carrito")
    assert definitions["ver_carrito"].parameters["additionalProperties"] is False


def test_default_wiring_exposes_registration_plus_commercial_tools():
    configure_modules(capabilities)
    executor: ToolExecutorPort = provide_tool_executor(object())
    assert [d.name for d in executor.definitions()] == [
        "solicitar_registro",
        "consultar_promociones",
        "recomendar_productos",
        "silenciar_complementos",
        "buscar_productos",
        "ver_detalle_producto",
        "consultar_disponibilidad",
        "agregar_al_carrito",
        "ver_carrito",
        "cambiar_cantidad",
        "quitar_del_carrito",
        "vaciar_carrito",
        "aplicar_cupon",
        "quitar_cupon",
        "iniciar_checkout",
        "consultar_pedidos",
        "consultar_seguimiento",
        "preparar_reclamo",
        "listar_reclamos",
        "consultar_reclamo",
        "preparar_devolucion",
        "listar_devoluciones",
        "consultar_devolucion",
        "solicitar_login",
        "reenviar_verificacion",
        "cerrar_sesion",
        "nueva_conversacion",
        "buscar_conversaciones",
        "verificar_celular",
    ]


@pytest.mark.asyncio
async def test_direct_action_dispatcher_uses_session_scoped_commercial_handlers(monkeypatch):
    session = object()
    catalog = object()
    cart = object()
    catalog_handler = AsyncMock(return_value=RegistryResult("OK"))
    cart_handler = AsyncMock(return_value=RegistryResult("OK", {"texto": "Carrito"}))

    def catalog_service(actual_session):
        assert actual_session is session
        return catalog

    def cart_service(actual_session):
        assert actual_session is session
        return cart

    monkeypatch.setattr(chat_module, "provide_catalog_service", catalog_service)
    monkeypatch.setattr(chat_module, "provide_cart_service", cart_service)
    monkeypatch.setattr(chat_module, "build_catalog_handlers", lambda service: {
        "buscar_productos": catalog_handler,
    })
    monkeypatch.setattr(chat_module, "build_cart_handlers", lambda service: {
        "ver_carrito": cart_handler,
    })
    monkeypatch.setattr(chat_module, "provide_orders_service", lambda session: object())
    monkeypatch.setattr(chat_module, "provide_postventa_service", lambda session: object())
    monkeypatch.setattr(chat_module, "provide_phone_service", lambda session: object())
    monkeypatch.setattr(chat_module, "build_order_handlers", lambda service: {})
    monkeypatch.setattr(chat_module, "build_phone_handlers", lambda service: {})
    monkeypatch.setattr(chat_module, "build_account_handlers", lambda: {})
    monkeypatch.setattr(chat_module, "build_postventa_handlers", lambda service, orders: {})
    monkeypatch.setattr(chat_module, "build_postventa_confirmation_tools", lambda service: ())

    dispatcher = chat_module.provide_action_dispatcher(session)
    result = await dispatcher.despachar(
        {"tipo": "VER_CARRITO", "payload": {}},
        ExecutionContext(str(CONVERSATION), str(CUSTOMER), None),
    )

    assert result.code == "OK"
    cart_handler.assert_awaited_once()
    catalog_handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context, expected",
    [
        (ANA, ExecutionContext(str(CONVERSATION), str(CUSTOMER), None)),
        (ANONYMOUS, ExecutionContext(str(CONVERSATION), None, "sid-1")),
    ],
)
async def test_execute_converts_the_context_for_the_handler(context, expected):
    handler = AsyncMock(return_value=RegistryResult("OK"))
    await adapter_with(ver_carrito=handler).execute("ver_carrito", {}, context)
    assert handler.await_args.args[1] == expected


@pytest.mark.asyncio
async def test_handler_result_passes_through_as_non_error():
    handler = AsyncMock(return_value=RegistryResult("SIN_RESULTADOS", {"total": 0}))
    result = await adapter_with(ver_carrito=handler).execute("ver_carrito", {}, ANA)
    assert (result.code, dict(result.data), result.is_error, result.blocks) == ("SIN_RESULTADOS", {"total": 0}, False, ())


@pytest.mark.asyncio
async def test_blocks_are_extracted_and_stripped_from_the_data_for_the_model():
    block = {"tipo": "CARRUSEL_PRODUCTOS", "items": []}
    handler = AsyncMock(return_value=RegistryResult("OK", {"total": 2, "bloques": [block, "ignored"]}))
    result = await adapter_with(ver_carrito=handler).execute("ver_carrito", {}, ANA)
    assert [{k: v for k, v in b.items() if k != "id"} for b in result.blocks] == [block]
    assert dict(result.data) == {"total": 2}


@pytest.mark.asyncio
async def test_blocks_without_id_get_a_unique_one_and_existing_ids_are_kept():
    blocks = [{"tipo": "A"}, {"tipo": "B"}, {"id": "keep-me", "tipo": "C"}]
    handler = AsyncMock(return_value=RegistryResult("OK", {"bloques": blocks}))
    result = await adapter_with(ver_carrito=handler).execute("ver_carrito", {}, ANA)
    first, second, third = result.blocks
    assert uuid.UUID(first["id"]) != uuid.UUID(second["id"])
    assert third["id"] == "keep-me"
    assert "id" not in blocks[0]  # the handler's payload is not mutated


@pytest.mark.asyncio
async def test_registration_form_block_is_emitted_without_leaking_into_data():
    result = await adapter_with().execute("solicitar_registro", {}, ANONYMOUS)
    assert result.code == "OK" and not result.is_error
    (block,) = result.blocks
    assert uuid.UUID(block["id"])
    assert {k: v for k, v in block.items() if k != "id"} == {"tipo": "FORMULARIO", "formulario": "REGISTRO"}
    assert "bloques" not in result.data and result.data["texto"]


def test_registration_tool_description_restricts_it_to_account_creation():
    (registration,) = adapter_with().definitions()
    assert "solo cuando" in registration.description and "productos" in registration.description


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, arguments, context, code",
    [
        ("no_existe", {}, ANA, "HERRAMIENTA_DESCONOCIDA"),
        ("ver_carrito", {"extra": 1}, ANA, "ARGUMENTOS_INVALIDOS"),
    ],
)
async def test_registry_rejections_are_errors_and_never_reach_the_handler(name, arguments, context, code):
    handlers = {"ver_carrito": AsyncMock(), "vaciar_carrito": AsyncMock()}
    result = await adapter_with(**handlers).execute(name, arguments, context)
    assert result.code == code and result.is_error and result.blocks == ()
    assert all(h.await_count == 0 for h in handlers.values())


@pytest.mark.asyncio
async def test_vaciar_carrito_asks_for_confirmation_with_buttons_and_never_runs():
    handler = AsyncMock()
    result = await adapter_with(vaciar_carrito=handler).execute("vaciar_carrito", {}, ANA)
    assert result.code == "REQUIERE_CONFIRMACION" and not result.is_error
    assert handler.await_count == 0
    (block,) = result.blocks
    assert block["tipo"] == "ACCIONES_RAPIDAS" and block["pregunta"]
    confirm, cancel = block["acciones"]
    assert confirm == {"id": "VACIAR_CARRITO", "etiqueta": "Sí, vaciar", "payload": {"confirmado": True}}
    assert cancel["id"] == "VER_CARRITO" and cancel["etiqueta"] == "Cancelar"
    assert block["datos"]["acciones"] == block["acciones"]
    assert "bloques" not in result.data and "accionPendiente" not in result.data


@pytest.mark.asyncio
async def test_registration_for_a_logged_in_customer_is_text_only():
    result = await adapter_with().execute("solicitar_registro", {}, ANA)
    assert result.code == "OK" and result.blocks == ()
    assert "sesión iniciada" in result.data["texto"]


@pytest.mark.asyncio
async def test_session_required_rejection_is_an_error():
    registry = ToolRegistry()
    registry.registrar(ToolDefinition("cerrar_sesion", "x", _NoArgs, AsyncMock(), requiere_sesion=True))
    result = await RegistryToolAdapter(registry).execute("cerrar_sesion", {}, ANONYMOUS)
    assert result.code == "REQUIERE_SESION" and result.is_error


@pytest.mark.asyncio
async def test_handler_exceptions_propagate_to_the_agent_loop():
    handler = AsyncMock(side_effect=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        await adapter_with(ver_carrito=handler).execute("ver_carrito", {}, ANA)


def _detail_handler(summary, *, extra_blocks=()):
    async def handler(args, context):
        return RegistryResult("OK", {
            "texto": "Adidas Duramo: S/ 179.90",
            "bloques": [{"tipo": "DETALLE_PRODUCTO", "datos": {"producto": summary}}, *extra_blocks],
        })
    return handler


@pytest.mark.asyncio
async def test_detail_block_exposes_name_and_description_without_prices_to_the_model():
    summary = {
        "product_id": "prod-075", "name": " Adidas Duramo ",
        "description": "Calzado deportivo para entrenamiento diario",
        "short_description": "Calzado deportivo para entrenamiento diario",
        "price_text": "S/ 179.90", "price": 179.9, "availability": "DISPONIBLE",
    }
    adapter = adapter_with(ver_detalle_producto=_detail_handler(summary))
    result = await adapter.execute("ver_detalle_producto", {"nombre": "Adidas Duramo"}, ANA)
    assert result.data["producto"] == {
        "nombre": "Adidas Duramo", "descripcion": "Calzado deportivo para entrenamiento diario",
    }
    assert "bloques" not in result.data and result.blocks[0]["tipo"] == "DETALLE_PRODUCTO"
    assert "179" not in str(result.data["producto"])


@pytest.mark.asyncio
async def test_detail_block_uses_the_full_description_not_the_90_char_card_cut():
    long_description = (
        "adidas Duramo SL, referencia IE7261, color negro. Amortiguación ligera para el día a día. "
        "Zapatillas para running y entrenamiento."
    )
    summary = {
        "name": "Adidas Duramo SL",
        "description": long_description,
        "short_description": long_description[:90],
    }
    adapter = adapter_with(ver_detalle_producto=_detail_handler(summary))

    result = await adapter.execute("ver_detalle_producto", {"nombre": "Adidas Duramo SL"}, ANA)

    assert result.data["producto"]["descripcion"] == long_description
    assert result.data["producto"]["descripcion"].endswith("running y entrenamiento.")


@pytest.mark.asyncio
async def test_product_without_description_does_not_pose_its_name_as_a_description():
    summary = {"name": "Adidas Duramo SL", "description": None, "short_description": "Adidas Duramo SL"}
    adapter = adapter_with(ver_detalle_producto=_detail_handler(summary))

    result = await adapter.execute("ver_detalle_producto", {"nombre": "Adidas Duramo SL"}, ANA)

    assert result.data["producto"] == {"nombre": "Adidas Duramo SL"}


@pytest.mark.asyncio
async def test_product_facts_are_absent_without_a_detail_block_or_usable_strings():
    async def carousel(args, context):
        return RegistryResult("OK", {"texto": "ok", "bloques": [
            {"tipo": "CARRUSEL_PRODUCTOS", "datos": {"productos": [{"name": "Nike", "short_description": "x"}]}},
        ]})

    no_detail = await adapter_with(ver_detalle_producto=carousel).execute("ver_detalle_producto", {"nombre": "Adidas Duramo"}, ANA)
    assert "producto" not in no_detail.data
    odd = await adapter_with(
        ver_detalle_producto=_detail_handler({"name": 5, "short_description": "  "})
    ).execute("ver_detalle_producto", {"nombre": "Adidas Duramo"}, ANA)
    assert "producto" not in odd.data
