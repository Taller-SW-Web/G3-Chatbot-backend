"""Unit tests for `mod_chat` order lookup handlers (backend#337, RN-SGT-02, RN-SGT-03)."""

import base64
import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest

from src.modules.mod_catalog.application.tools import OrderQueryArguments, TrackingArguments
from src.modules.mod_chat.application.prompts.system_prompt import build_system_prompt
from src.modules.mod_chat.application.tools.order_handlers import (
    INVALID_ORDER_ID_TEXT,
    NOT_FOUND_TEXT,
    build_order_handlers,
)
from src.modules.mod_orders.public import NotificationError
from src.shared.application.tools.tool_registry import ExecutionContext
from src.shared.domain.module_errors import ModuleRequestError, ModuleUnavailableError

CUSTOMER_ID = uuid.UUID("11111111-2222-3333-4444-555555555555")


def _jwt(sub: uuid.UUID) -> str:
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part({'sub': str(sub)})}.signature"


def _authenticated_context() -> ExecutionContext:
    return ExecutionContext(
        conversacion_id=str(uuid.uuid4()),
        cliente_id=str(CUSTOMER_ID),
        access_token=_jwt(CUSTOMER_ID),
    )


def _mock_orders_port() -> Any:
    port = AsyncMock()
    port.list_orders = AsyncMock(return_value={"items": []})
    port.get_order_detail = AsyncMock()
    port.get_order_tracking = AsyncMock()
    return port


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_id", ["RN-SGT-03", "hola", "12345", "PED-XX-1"])
async def test_malformed_order_id_reprompts_without_calling_sales_or_asking_login(
    malformed_id: str,
):
    orders = _mock_orders_port()
    handler = build_order_handlers(orders)["consultar_pedidos"]

    result = await handler(OrderQueryArguments(pedidoId=malformed_id), _authenticated_context())

    assert result.code == "OK"
    assert result.data["texto"] == INVALID_ORDER_ID_TEXT
    assert "No puedo consultar" not in result.data["texto"]
    assert "Inicia sesión" not in result.data["texto"]
    assert result.data["bloques"][0]["datos"]["acciones"][0]["id"] == "CONSULTAR_PEDIDOS"
    orders.get_order_detail.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_id", ["RN-SGT-03", "no-es-pedido"])
async def test_tracking_malformed_order_id_reprompts_without_calling_sales(malformed_id: str):
    orders = _mock_orders_port()
    handler = build_order_handlers(orders)["consultar_seguimiento"]

    result = await handler(TrackingArguments(pedidoId=malformed_id), _authenticated_context())

    assert result.code == "OK"
    assert result.data["texto"] == INVALID_ORDER_ID_TEXT
    orders.get_order_detail.assert_not_awaited()
    orders.get_order_tracking.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pedido_id", "status"),
    [
        ("PED-2026-99999", 404),  # inexistente
        ("PED-2026-00002", 403),  # pedido de otra cuenta
    ],
)
async def test_nonexistent_or_foreign_order_returns_rn_sgt_03(
    pedido_id: str, status: int
):
    orders = _mock_orders_port()
    orders.get_order_detail.side_effect = ModuleRequestError(
        "sales", status, "NOT_FOUND", "not found"
    )
    handler = build_order_handlers(orders)["consultar_pedidos"]

    result = await handler(OrderQueryArguments(pedidoId=pedido_id), _authenticated_context())

    assert result.code == "OK"
    assert result.data["texto"] == NOT_FOUND_TEXT
    assert "No puedo consultar" not in result.data["texto"]
    assert result.data["bloques"][0]["datos"]["acciones"][0]["id"] == "CONSULTAR_PEDIDOS"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 422])
async def test_sales_validation_rejection_reprompts_instead_of_claiming_not_found(status: int):
    orders = _mock_orders_port()
    orders.get_order_detail.side_effect = ModuleRequestError(
        "sales", status, "VALIDACION", "invalid"
    )
    handler = build_order_handlers(orders)["consultar_pedidos"]

    result = await handler(
        OrderQueryArguments(pedidoId="PED-2026-00891"), _authenticated_context()
    )

    assert result.code == "OK"
    assert result.data["texto"] == INVALID_ORDER_ID_TEXT
    assert "No encontré" not in result.data["texto"]


@pytest.mark.asyncio
async def test_foreign_order_detected_by_ownership_returns_rn_sgt_03():
    orders = _mock_orders_port()
    orders.get_order_detail.side_effect = NotificationError(
        "RECURSO_NO_ENCONTRADO", "No encontré ese pedido en tu cuenta."
    )
    handler = build_order_handlers(orders)["consultar_pedidos"]

    result = await handler(
        OrderQueryArguments(pedidoId="PED-2026-00002"), _authenticated_context()
    )

    assert result.code == "OK"
    assert result.data["texto"] == NOT_FOUND_TEXT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pedido_id",
    ["PED-2026-00891", "123e4567-e89b-12d3-a456-426614174000"],
)
async def test_valid_order_ids_are_forwarded_to_sales(pedido_id: str):
    orders = _mock_orders_port()
    orders.get_order_detail.return_value = {
        "pedidoId": pedido_id,
        "estado": "CREADO",
        "estadoEtiqueta": "Pedido creado",
        "total": 10.0,
        "fechaCreacion": "2026-12-01T00:00:00Z",
        "historial": [],
        "items": [],
    }
    handler = build_order_handlers(orders)["consultar_pedidos"]

    result = await handler(OrderQueryArguments(pedidoId=pedido_id), _authenticated_context())

    assert result.code == "OK"
    orders.get_order_detail.assert_awaited_once()
    assert orders.get_order_detail.await_args.args[1] == pedido_id


@pytest.mark.asyncio
async def test_sales_5xx_with_valid_id_stays_unavailable():
    orders = _mock_orders_port()
    orders.get_order_detail.side_effect = ModuleRequestError(
        "sales", 503, "SERVICIO_NO_DISPONIBLE", "down"
    )
    handler = build_order_handlers(orders)["consultar_pedidos"]

    result = await handler(
        OrderQueryArguments(pedidoId="PED-2026-00891"), _authenticated_context()
    )

    assert result.code == "OK"
    assert result.data["texto"] == "No puedo consultar tus pedidos en este momento. ¿Quieres reintentar?"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 422])
async def test_tracking_rejected_id_reprompts(status: int):
    orders = _mock_orders_port()
    orders.get_order_detail.side_effect = ModuleRequestError(
        "sales", status, "VALIDACION", "invalid"
    )
    handler = build_order_handlers(orders)["consultar_seguimiento"]

    result = await handler(
        TrackingArguments(pedidoId="PED-2026-00891"), _authenticated_context()
    )

    assert result.code == "OK"
    assert result.data["texto"] == INVALID_ORDER_ID_TEXT


@pytest.mark.asyncio
async def test_tracking_foreign_order_returns_rn_sgt_03():
    orders = _mock_orders_port()
    orders.get_order_detail.side_effect = NotificationError(
        "RECURSO_NO_ENCONTRADO", "No encontré ese pedido en tu cuenta."
    )
    handler = build_order_handlers(orders)["consultar_seguimiento"]

    result = await handler(
        TrackingArguments(pedidoId="PED-2026-00002"), _authenticated_context()
    )

    assert result.code == "OK"
    assert result.data["texto"] == NOT_FOUND_TEXT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_name", "args"),
    [
        ("consultar_pedidos", OrderQueryArguments(pedidoId="PED-2026-00891")),
        ("consultar_seguimiento", TrackingArguments(pedidoId="PED-2026-00891")),
    ],
)
async def test_module_unavailable_keeps_retry_message(handler_name, args):
    orders = _mock_orders_port()
    orders.get_order_detail.side_effect = ModuleUnavailableError("sales down")
    handler = build_order_handlers(orders)[handler_name]

    result = await handler(args, _authenticated_context())

    assert result.code == "OK"
    assert result.data["texto"] == "No puedo consultar tus pedidos en este momento. ¿Quieres reintentar?"


@pytest.mark.asyncio
async def test_expired_token_401_still_requests_session():
    orders = _mock_orders_port()
    orders.get_order_detail.side_effect = ModuleRequestError(
        "sales", 401, "TOKEN_INVALIDO", "expired"
    )
    handler = build_order_handlers(orders)["consultar_pedidos"]

    result = await handler(
        OrderQueryArguments(pedidoId="PED-2026-00891"), _authenticated_context()
    )

    assert result.code == "REQUIERE_SESION"


def test_system_prompt_instructs_calling_consultar_pedidos_directly_without_preemptive_login():
    prompt = build_system_prompt("SportBot", first_reply=False)
    assert "no llames solicitar_login ni pidas iniciar sesión por adelantado" in prompt
    assert "REQUIERE_SESION" in prompt
    # #347: distingue un pedido inexistente de un código con formato inválido; PED-2026-00891 es válido.
    assert (
        "Si el número no existe (ej. PED-2026-99999) o no tiene formato de pedido (ej. RN-SGT-03)"
        in prompt
    )
    assert (
        'nunca digas "no pude consultar" ante un código inválido ni inventes un estado' in prompt
    )
