import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.modules.mod_catalog.application.tools import build_tool_registry
from src.modules.mod_chat.application.dispatch_direct_action_use_case import DispatchDirectActionUseCase
from src.modules.mod_chat.application.tools.action_dispatcher import ActionDispatcher
from src.modules.mod_chat.ports.chatbot_service_port import ConversationNotFoundError
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.domain.entities.conversation import Conversation
from src.shared.domain.entities.message import Message, MessageRole

NOW = datetime(2026, 10, 16, tzinfo=timezone.utc)


class FakeConversations:
    def __init__(self, owner):
        self.id = uuid.uuid4()
        self.owner = owner
        self.touched = 0

    async def find_owned(self, conversation_id, owner):
        if conversation_id != self.id or owner != self.owner:
            return None
        return Conversation(self.id, "Cuenta", NOW)

    async def touch(self, conversation_id):
        self.touched += 1


class FakeMessages:
    def __init__(self):
        self.rows = []

    async def add(self, conversation_id, role, text, **extra):
        self.rows.append({"role": role, "text": text, **extra})
        return Message(uuid.uuid4(), conversation_id, role, text, extra.get("blocks"), NOW)


class FakeUow:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def make_use_case(owner):
    conversations, messages, uow = FakeConversations(owner), FakeMessages(), FakeUow()
    use_case = DispatchDirectActionUseCase(
        conversations,
        messages,
        uow,
        ActionDispatcher(build_tool_registry({})),
        sanitize_text=lambda text: text,
    )
    return use_case, conversations, messages, uow


@pytest.mark.asyncio
async def test_direct_action_uses_registry_and_persists_tool_and_assistant_history():
    caller = CallerIdentity(anonymous_sid="sid-hash")
    use_case, conversations, messages, uow = make_use_case(caller)

    result = await use_case.execute(
        caller,
        conversations.id,
        {"tipo": "SOLICITAR_REGISTRO", "payload": {}},
    )

    assert result.code == "OK"
    assert result.blocks == ({"tipo": "FORMULARIO", "formulario": "REGISTRO"},)
    assert [row["role"] for row in messages.rows] == [MessageRole.TOOL, MessageRole.ASSISTANT]
    assert messages.rows[0]["tool_name"] == "SOLICITAR_REGISTRO"
    assert messages.rows[0]["result_code"] == "OK"
    assert messages.rows[1]["blocks"] == {"blocks": list(result.blocks)}
    assert conversations.touched == 1 and uow.commits == 1 and uow.rollbacks == 0


@pytest.mark.asyncio
async def test_ver_detalle_producto_returns_blocks_but_does_not_persist_the_ficha():
    caller = CallerIdentity(anonymous_sid="sid-hash")
    conversations, messages, uow = FakeConversations(caller), FakeMessages(), FakeUow()

    class Dispatcher:
        async def despachar(self, action, context, confirmacion_ui=False):
            return SimpleNamespace(
                code="OK",
                data={
                    "texto": "Adidas Duramo SL: S/ 179.90",
                    "bloques": [
                        {"id": "detalle-1", "tipo": "DETALLE_PRODUCTO", "datos": {"producto": {}}}
                    ],
                },
            )

    use_case = DispatchDirectActionUseCase(
        conversations,
        messages,
        uow,
        Dispatcher(),
        sanitize_text=lambda text: text,
    )

    result = await use_case.execute(
        caller,
        conversations.id,
        {"tipo": "VER_DETALLE_PRODUCTO", "payload": {"product_id": "prod-001"}},
    )

    assert result.code == "OK"
    assert result.blocks[0]["tipo"] == "DETALLE_PRODUCTO"
    # The live REST response carries the block; history only keeps the action + text.
    assert [row["role"] for row in messages.rows] == [MessageRole.TOOL, MessageRole.ASSISTANT]
    assert messages.rows[0]["tool_name"] == "VER_DETALLE_PRODUCTO"
    assert messages.rows[1]["text"] == "Adidas Duramo SL: S/ 179.90"
    assert messages.rows[1]["blocks"] is None
    assert uow.commits == 1 and uow.rollbacks == 0


@pytest.mark.asyncio
async def test_direct_action_hides_missing_or_foreign_conversation():
    caller = CallerIdentity(anonymous_sid="sid-hash")
    other = CallerIdentity(anonymous_sid="other-hash")
    use_case, conversations, messages, uow = make_use_case(caller)

    with pytest.raises(ConversationNotFoundError):
        await use_case.execute(
            other,
            conversations.id,
            {"tipo": "SOLICITAR_REGISTRO", "payload": {}},
        )

    assert messages.rows == [] and uow.commits == uow.rollbacks == 0


@pytest.mark.asyncio
async def test_direct_action_reports_unregistered_tools_without_fabricating_results():
    caller = CallerIdentity(anonymous_sid="sid-hash")
    use_case, conversations, messages, _ = make_use_case(caller)

    result = await use_case.execute(
        caller,
        conversations.id,
        {"tipo": "VER_CARRITO", "payload": {}},
    )

    assert result.code == "ACCION_DESCONOCIDA"
    assert result.blocks[0] == {
        "id": result.blocks[0]["id"],
        "tipo": "ERROR",
        "code": "ACCION_DESCONOCIDA",
        "mensaje": "No se pudo completar la acción.",
    }
    assert messages.rows[-1]["blocks"] == {"blocks": list(result.blocks)}


@pytest.mark.asyncio
async def test_confirmed_click_clears_the_cart_but_unconfirmed_actions_do_not():
    from unittest.mock import AsyncMock

    from src.shared.application.tools.tool_registry import ToolResult

    caller = CallerIdentity(customer_id=uuid.uuid4())
    handler = AsyncMock(return_value=ToolResult("OK", {"texto": "Vaciamos tu carrito."}))
    conversations, messages, uow = FakeConversations(caller), FakeMessages(), FakeUow()
    use_case = DispatchDirectActionUseCase(
        conversations, messages, uow,
        ActionDispatcher(build_tool_registry({"vaciar_carrito": handler})),
        sanitize_text=lambda text: text,
    )

    pending = await use_case.execute(
        caller, conversations.id, {"tipo": "VACIAR_CARRITO", "payload": {}})
    assert pending.code == "REQUIERE_CONFIRMACION" and handler.await_count == 0

    falsy = await use_case.execute(
        caller, conversations.id, {"tipo": "VACIAR_CARRITO", "payload": {"confirmado": "true"}})
    assert falsy.code == "ARGUMENTOS_INVALIDOS" and handler.await_count == 0

    confirmed = await use_case.execute(
        caller, conversations.id, {"tipo": "VACIAR_CARRITO", "payload": {"confirmado": True}})
    assert confirmed.code == "OK" and handler.await_count == 1
