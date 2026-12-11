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
from src.shared.application.tools.tool_registry import ExecutionContext
from src.shared.domain.module_errors import ModuleRequestError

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
        ("PED-2026-00003", 400),  # rechazo de formato/validación por Ventas
        ("PED-2026-00004", 422),  # rechazo semántico por Ventas
    ],
)
async def test_nonexistent_foreign_or_rejected_order_returns_rn_sgt_03(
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
