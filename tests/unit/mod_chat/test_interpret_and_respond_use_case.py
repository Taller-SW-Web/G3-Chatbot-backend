"""Agent loop of SPEC-05 Req. 3 and 4 with the fake provider and fake tools (ADR-0002, ADR-0005)."""
import asyncio
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.modules.mod_chat.application.attachment_service import AttachmentError
from src.modules.mod_chat.application.dto.conversation_events import (
    BlockEvent,
    DegradedEvent,
    FinalEvent,
    MessageAcceptedEvent,
    TokenEvent,
)
from src.modules.mod_chat.application.interpret_and_respond_use_case import (
    CONTEXT_MESSAGES,
    DEGRADED_NO_ACTIONS_TEXT,
    MAX_ITERATIONS,
    InterpretAndRespondUseCase,
    InvalidMessageError,
    _Turn,
    derive_title,
)
from src.modules.mod_chat.ports.chatbot_service_port import ConversationNotFoundError
from src.modules.mod_chat.ports.llm_provider_port import (
    Completed,
    ImagePart,
    LLMRole,
    LLMTimeoutError,
    LLMUnavailableError,
    TextDelta,
    TextPart,
    TokenUsage,
    ToolCall,
    ToolCallRequested,
)
from src.modules.mod_chat.ports.tool_executor_port import INVALID_ARGUMENTS, ToolResult
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.domain.entities.conversation import Conversation
from src.shared.domain.entities.message import Message, MessageRole
from tests.fakes.fake_llm_provider import FakeLLMProvider
from tests.fakes.fake_tool_executor import FakeToolExecutor

NOW = datetime(2026, 10, 1, tzinfo=timezone.utc)
ANA = CallerIdentity(customer_id=uuid.uuid4())
OTHER = CallerIdentity(anonymous_sid="hash-of-someone-else")


class FakeConversations:
    def __init__(self, owner=ANA, title=None, summary=None):
        self.id = uuid.uuid4()
        self.owner = owner
        self.title = title
        self.summary = summary
        self.touches = 0
        self.context = {}

    async def get_context(self, conversation_id):
        return dict(self.context)

    async def save_context(self, conversation_id, context):
        self.context = dict(context)

    async def get_context_for_update(self, conversation_id):
        return dict(self.context)

    async def find_owned(self, conversation_id, owner):
        if conversation_id == self.id and owner == self.owner:
            return Conversation(id=self.id, title=self.title, last_message_at=NOW, summary=self.summary)
        return None

    async def assign_title_if_missing(self, conversation_id, title):
        if self.title is not None:
            return False
        self.title = title
        return True

    async def touch(self, conversation_id):
        self.touches += 1


class FakeMessages:
    """Keeps every row; `list_dialogue` hides tool rows and honours the limit, like the real adapter."""

    def __init__(self, history=()):
        self.rows: list[dict] = []
        for role, text in history:
            self._append(role, text)

    def _append(self, role, text, **extra):
        row = {"id": uuid.uuid4(), "role": role, "text": text, **extra}
        self.rows.append(row)
        return row

    async def add(self, conversation_id, role, text, **extra):
        row = self._append(role, text, **extra)
        return Message(id=row["id"], conversation_id=conversation_id, role=role, text=text,
                       blocks=extra.get("blocks"), created_at=NOW)

    async def list_dialogue(self, conversation_id, *, limit):
        rows = [r for r in self.rows if r["role"] is not MessageRole.TOOL]
        return [Message(id=r["id"], conversation_id=conversation_id, role=r["role"], text=r["text"],
                        blocks=r.get("blocks"), created_at=NOW) for r in rows[-limit:]]

    def by_role(self, role):
        return [r for r in self.rows if r["role"] is role]


class FakeUow:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def build(turns, *, tools=None, history=(), conversation=None, sanitize=None, timeout=5.0, attachments=None,
          classifier_timeout=3.0):
    conversation = conversation or FakeConversations()
    messages = FakeMessages(history)
    uow = FakeUow()
    llm = FakeLLMProvider(turns)
    tools = tools or FakeToolExecutor()
    use_case = InterpretAndRespondUseCase(
        conversation, messages, uow, llm, tools,
        assistant_name="Botleta", llm_timeout_seconds=timeout, sanitize_text=sanitize,
        attachments=attachments, domain_classifier_timeout_seconds=classifier_timeout,
    )
    return use_case, conversation, messages, uow, llm, tools


async def run(use_case, conversation, text="hola", caller=ANA, attachment_ids=None):
    return [
        e async for e in await use_case.send_message(
            caller, conversation.id, text, attachment_ids=attachment_ids
        )
    ]


def reply(*texts, usage=None):
    return [*(TextDelta(t) for t in texts), Completed("stop", usage)]


def tool_turn(call_id, name, arguments):
    return [ToolCallRequested(ToolCall(call_id, name, arguments)), Completed("tool_calls")]


def kinds(events):
    return [type(e) for e in events]


@pytest.mark.asyncio
async def test_plain_reply_is_streamed_and_persisted():
    """SPEC-05 Req. 4 · Scenario: Envío y streaming normal."""
    uc, conv, messages, uow, _, _ = build([reply("Hola, ", "te ayudo", usage=TokenUsage(30, 7))])
    events = await run(uc, conv, "  quiero zapatillas ")
    assert kinds(events) == [MessageAcceptedEvent, TokenEvent, FinalEvent]
    assert [e.text for e in events if isinstance(e, TokenEvent)] == ["Hola, te ayudo"]
    final = events[-1].message
    assert final.role is MessageRole.ASSISTANT and final.text == "Hola, te ayudo"
    assert [(r["role"], r["text"]) for r in messages.rows] == [
        (MessageRole.CUSTOMER, "quiero zapatillas"), (MessageRole.ASSISTANT, "Hola, te ayudo"),
    ]
    assert (messages.rows[1]["input_tokens"], messages.rows[1]["output_tokens"]) == (30, 7)
    assert uow.commits == 2 and uow.rollbacks == 0  # customer message, then the reply


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["comprar", "quiero algo"])
async def test_generic_purchase_asks_one_question_with_category_actions_without_tools(text):
    search = FakeToolExecutor({"buscar_productos": ToolResult("OK", {"total": 0})})
    uc, conv, messages, _, llm, tools = build(
        [tool_turn("c1", "buscar_productos", {}), reply("No encontré resultados.")], tools=search,
    )

    events = await run(uc, conv, text)

    assert tools.executed == []
    assert llm.calls == []
    assert messages.by_role(MessageRole.TOOL) == []
    assert kinds(events) == [MessageAcceptedEvent, TokenEvent, BlockEvent, FinalEvent]
    assert events[1].text == events[-1].message.text == "¿Qué tipo de producto buscas?"
    block = events[2].block
    assert block["tipo"] == "ACCIONES_RAPIDAS"
    assert block["acciones"] == [
        {"id": "BUSCAR_POR_CATEGORIA", "etiqueta": label, "payload": {"categoria": category}}
        for category, label in [("zapatillas", "Zapatillas"), ("polos", "Polos"), ("chimpunes", "Chimpunes")]
    ]
    assert block["datos"]["acciones"] == block["acciones"]
    assert messages.by_role(MessageRole.ASSISTANT)[0]["blocks"] == {"blocks": [block]}
    assert events[-1].message.blocks == {"blocks": [block]}


@pytest.mark.asyncio
async def test_purchase_with_category_still_searches():
    search = FakeToolExecutor({"buscar_productos": ToolResult("OK", {"total": 0})})
    uc, conv, _, _, llm, tools = build(
        [tool_turn("c1", "buscar_productos", {"q": "zapatillas"}), reply("No encontré resultados.")],
        tools=search,
    )

    events = await run(uc, conv, "comprar zapatillas")

    assert len(llm.calls) == 2
    assert [(name, args) for name, args, _ in tools.executed] == [
        ("buscar_productos", {"q": "zapatillas"}),
    ]
    assert events[-1].message.text == "No encontré resultados."


@pytest.mark.asyncio
async def test_tool_call_then_final_answer():
    """SPEC-05 Req. 3 · Scenario: Intención clara con parámetros."""
    block = {"type": "CARRUSEL_PRODUCTOS", "items": []}
    tools = FakeToolExecutor({"buscar_productos": ToolResult("OK", {"total": 2}, blocks=(block,))})
    uc, conv, messages, _, llm, tools = build(
        [tool_turn("c1", "buscar_productos", {"marca": "Nike"}), reply("Encontré 2 opciones")], tools=tools
    )
    events = await run(uc, conv, "zapatillas Nike")
    assert kinds(events) == [MessageAcceptedEvent, BlockEvent, TokenEvent, FinalEvent]
    assert events[1].block == block
    assert tools.executed[0][0:2] == ("buscar_productos", {"marca": "Nike"})
    assert tools.executed[0][2].customer_id == ANA.customer_id  # identity from the caller, not the model
    # second LLM call sees the assistant tool call and the delimited tool result
    second = llm.calls[1][0]
    assert second[-2].tool_calls[0].id == "c1"
    assert second[-1].role is LLMRole.TOOL and second[-1].tool_call_id == "c1"
    assert second[-1].content[0].text.startswith("<datos_herramienta>")
    [tool_row] = messages.by_role(MessageRole.TOOL)
    assert (tool_row["tool_name"], tool_row["arguments"], tool_row["result_code"]) == (
        "buscar_productos", {"marca": "Nike"}, "OK")
    assert messages.by_role(MessageRole.ASSISTANT)[0]["blocks"] == {"blocks": [block]}


@pytest.mark.asyncio
async def test_final_output_only_keeps_amounts_authorized_by_successful_tools():
    tools = FakeToolExecutor({
        "ver_carrito": ToolResult("OK", {"currency": "PEN", "total": "199.90"}),
    })
    uc, conv, _, _, _, _ = build(
        [tool_turn("c1", "ver_carrito", {}), reply("Total S/ 199.90; envío S/ 25.00")],
        tools=tools,
    )

    events = await run(uc, conv)

    assert events[-1].message.text == "Total S/ 199.90; envío ese importe"


@pytest.mark.asyncio
async def test_amounts_in_tool_blocks_and_texto_are_authorized_in_the_same_turn():
    detail = {"id": "d1", "tipo": "DETALLE_PRODUCTO", "datos": {"producto": {
        "price": 279.9, "regular_price": "329.90", "offer_price": "279.90"}}}
    tools = FakeToolExecutor({
        "ver_detalle_producto": ToolResult(
            "OK", {"texto": "Nike Revolution 7: S/ 279.90"}, blocks=(detail,)),
    })
    uc, conv, _, _, _, _ = build(
        [tool_turn("c1", "ver_detalle_producto", {"productoRef": 1}),
         reply("Cuesta S/ 279.90 (antes S/ 329.90), no S/ 99.00")],
        tools=tools,
    )

    events = await run(uc, conv)

    assert events[-1].message.text == (
        "Cuesta S/ 279.90 (antes S/ 329.90), no ese importe")


@pytest.mark.asyncio
async def test_cart_block_totals_and_line_products_are_authorized():
    cart = {"id": "k1", "tipo": "CARRITO", "datos": {
        "lineas": [{"nombre": "Nike", "cantidad": 2, "precio": 279.9}],
        "subtotal": 659.8, "descuentos": [{"nombre": "Oferta", "monto": 100.0}], "total": 559.8}}
    tools = FakeToolExecutor({"ver_carrito": ToolResult("OK", {"texto": "Tu carrito"}, blocks=(cart,))})
    uc, conv, _, _, _, _ = build(
        [tool_turn("c1", "ver_carrito", {}),
         reply("El total es S/ 559.80: 2 x S/ 279.90 = S/ 559.80, descuento S/ 100.00; envío S/ 12.00")],
        tools=tools,
    )

    events = await run(uc, conv)

    assert events[-1].message.text == (
        "El total es S/ 559.80: 2 x S/ 279.90 = S/ 559.80, descuento S/ 100.00; envío ese importe")


@pytest.mark.asyncio
async def test_amounts_from_recent_persisted_blocks_stay_quotable_in_later_turns():
    uc, conv, messages, _, _, _ = build([reply("Sigue en S/ 279.90 y no en S/ 1.11")])
    await messages.add(conv.id, MessageRole.ASSISTANT, "Mira esta",
                       blocks={"blocks": [{"tipo": "DETALLE_PRODUCTO",
                                           "datos": {"producto": {"offer_price": "279.90"}}}]})

    events = await run(uc, conv, "¿cuánto cuesta?")

    assert events[-1].message.text == "Sigue en S/ 279.90 y no en ese importe"


@pytest.mark.asyncio
async def test_never_seen_amount_is_still_replaced_with_history_present():
    uc, conv, messages, _, _, _ = build([reply("Cuesta S/ 500.00")])
    await messages.add(conv.id, MessageRole.ASSISTANT, "Antes S/ 279.90")

    events = await run(uc, conv)

    assert events[-1].message.text == "Cuesta ese importe"


@pytest.mark.asyncio
async def test_last_cart_block_of_the_turn_replaces_earlier_snapshots():
    full = {"id": "k1", "tipo": "CARRITO", "datos": {"lineas": [{"nombre": "Nike", "cantidad": 2}]}}
    empty = {"id": "k2", "tipo": "CARRITO", "datos": {"lineas": []}}
    tools = FakeToolExecutor({
        "ver_carrito": ToolResult("OK", {"texto": "Tu carrito"}, blocks=(full,)),
        "quitar_del_carrito": ToolResult("OK", {"texto": "Quité Nike"}, blocks=(empty,)),
    })
    uc, conv, messages, _, _, _ = build(
        [tool_turn("c1", "ver_carrito", {}), tool_turn("c2", "quitar_del_carrito", {"itemRef": 1}),
         reply("Listo")],
        tools=tools,
    )

    events = await run(uc, conv)

    assert [e.block for e in events if isinstance(e, BlockEvent)] == [empty]
    assert messages.by_role(MessageRole.ASSISTANT)[0]["blocks"] == {"blocks": [empty]}


@pytest.mark.asyncio
async def test_failed_tool_result_does_not_authorize_commercial_amounts():
    tools = FakeToolExecutor({
        "ver_carrito": ToolResult("SERVICIO_NO_DISPONIBLE", {"currency": "PEN", "total": "199.90"}),
    })
    uc, conv, _, _, _, _ = build(
        [tool_turn("c1", "ver_carrito", {}), reply("Total S/ 199.90")],
        tools=tools,
    )

    events = await run(uc, conv)

    assert events[-1].message.text == "Total ese importe"


@pytest.mark.asyncio
async def test_degraded_mode_runs_only_registered_read_only_keyword_search():
    result_block = {"id": "p1", "tipo": "CARRUSEL_PRODUCTOS", "datos": {"productos": []}}
    tools = FakeToolExecutor({
        "buscar_productos": ToolResult("OK", {}, blocks=(result_block,)),
    })
    uc, conv, _, _, _, _ = build([LLMUnavailableError("offline")], tools=tools)

    events = await run(uc, conv, "busco zapatillas")

    assert tools.executed[0][0:2] == ("buscar_productos", {"q": "zapatillas"})
    assert any(isinstance(event, DegradedEvent) for event in events)
    assert any(isinstance(event, BlockEvent) and event.block == result_block for event in events)


@pytest.mark.asyncio
async def test_degraded_keyword_search_does_not_repeat_a_product_block_of_the_turn():
    """The degraded fallback goes through the same per-turn dedupe as the agent loop."""
    carousel = _carousel("a")
    tools = FakeToolExecutor({
        "ver_detalle_producto": ToolResult("OK", {}, blocks=(carousel,)),
        "buscar_productos": ToolResult("OK", {}, blocks=(carousel,)),
    })
    uc, conv, messages, *_ = build(
        [tool_turn("c1", "ver_detalle_producto", {}), LLMUnavailableError("offline")], tools=tools
    )

    events = await run(uc, conv, "busco zapatillas")

    assert tools.executed[1][0:2] == ("buscar_productos", {"q": "zapatillas"})
    product_blocks = [e.block for e in events if isinstance(e, BlockEvent) and e.block["tipo"] == "CARRUSEL_PRODUCTOS"]
    assert product_blocks == [carousel]
    stored = messages.by_role(MessageRole.ASSISTANT)[0]["blocks"]["blocks"]
    assert [b for b in stored if b["tipo"] == "CARRUSEL_PRODUCTOS"] == [carousel]


@pytest.mark.asyncio
async def test_tool_error_is_fed_back_to_the_model():
    """SPEC-05 Req. 6 · Scenario: Herramienta protegida sin sesión."""
    tools = FakeToolExecutor({"listar_pedidos": ToolResult("REQUIERE_SESION", is_error=True)})
    uc, conv, messages, _, llm, _ = build(
        [tool_turn("c1", "listar_pedidos", {}), reply("Primero inicia sesión")], tools=tools
    )
    events = await run(uc, conv)
    assert isinstance(events[-1], FinalEvent) and events[-1].message.text == "Primero inicia sesión"
    fed_back = llm.calls[1][0][-1].content[0].text
    assert "REQUIERE_SESION" in fed_back and '"error": true' in fed_back
    assert messages.by_role(MessageRole.TOOL)[0]["result_code"] == "REQUIERE_SESION"


@pytest.mark.asyncio
async def test_crashing_tool_is_reported_to_the_model_as_a_generic_error():
    def boom(_):
        raise RuntimeError("secret internals")

    uc, conv, _, _, llm, _ = build(
        [tool_turn("c1", "buscar_productos", {}), reply("Hubo un problema")],
        tools=FakeToolExecutor({"buscar_productos": boom}),
    )
    events = await run(uc, conv)
    assert isinstance(events[-1], FinalEvent)
    fed_back = llm.calls[1][0][-1].content[0].text
    assert "ERROR_INTERNO" in fed_back and "secret internals" not in fed_back


@pytest.mark.asyncio
async def test_iteration_cap_ends_with_a_safe_fallback_and_skips_the_last_tool_calls():
    """ADR-0005: at most 5 LLM iterations per customer message."""
    tools = FakeToolExecutor({"ver_carrito": ToolResult("OK")})
    uc, conv, messages, _, llm, tools = build(
        [tool_turn(f"c{i}", "ver_carrito", {}) for i in range(MAX_ITERATIONS)], tools=tools
    )
    events = await run(uc, conv)
    assert len(llm.calls) == MAX_ITERATIONS == 5
    assert len(tools.executed) == MAX_ITERATIONS - 1  # the 5th request has no iteration left to use its result
    assert DegradedEvent("iteration_limit") in events
    final = events[-1]
    assert isinstance(final, FinalEvent) and "reformularla" in final.message.text
    assert messages.by_role(MessageRole.ASSISTANT)[0]["text"] == final.message.text


@pytest.mark.asyncio
async def test_repeated_invalid_arguments_stop_after_one_retry():
    """SPEC-05 Req. 6 · Scenario: Argumentos inválidos del LLM (máx. 1 reintento)."""
    tools = FakeToolExecutor({"cambiar_cantidad": ToolResult(INVALID_ARGUMENTS, is_error=True)})
    uc, conv, _, _, llm, tools = build(
        [tool_turn("c1", "cambiar_cantidad", {"cantidad": -3}),
         tool_turn("c2", "cambiar_cantidad", {"cantidad": -3}), reply("nunca")],
        tools=tools,
    )
    events = await run(uc, conv)
    assert len(llm.calls) == 2 and len(tools.executed) == 2
    assert DegradedEvent("invalid_arguments") in events and isinstance(events[-1], FinalEvent)


@pytest.mark.asyncio
@pytest.mark.parametrize("error, reason", [
    (LLMTimeoutError("slow"), "timeout"), (LLMUnavailableError("down"), "unavailable"),
])
async def test_provider_failure_keeps_the_customer_message_and_replies_degraded(error, reason):
    """SPEC-05 Req. 10 · Scenario: El LLM no responde."""
    uc, conv, messages, uow, _, _ = build([error])
    events = await run(uc, conv, "zapatillas")
    assert kinds(events) == [MessageAcceptedEvent, DegradedEvent, TokenEvent, FinalEvent]
    assert events[1] == DegradedEvent(reason)
    # The fallback text is streamed after `degradado`, so the live message equals the stored one.
    assert events[2] == TokenEvent(DEGRADED_NO_ACTIONS_TEXT)
    assert not any(isinstance(event, BlockEvent) for event in events)
    assert events[-1].message.text == DEGRADED_NO_ACTIONS_TEXT
    assert [r["text"] for r in messages.rows] == ["zapatillas", DEGRADED_NO_ACTIONS_TEXT]
    assert uow.rollbacks == 0 and uow.commits == 2


def test_degraded_menu_contains_only_quick_actions_with_registered_handlers():
    _, blocks, search_query = InterpretAndRespondUseCase._degraded_reply(
        "unavailable",
        available_tools={"buscar_productos", "ver_carrito"},
    )
    assert search_query is None
    assert [a["id"] for a in blocks[0]["acciones"]] == [
        "BUSCAR_POR_CATEGORIA", "VER_CARRITO",
    ]


def test_degraded_menu_is_omitted_when_no_quick_action_has_a_handler():
    text, blocks, search_query = InterpretAndRespondUseCase._degraded_reply(
        "unavailable", available_tools=set(),
    )
    assert "aún no están disponibles" in text
    assert blocks == []
    assert search_query is None


@pytest.mark.asyncio
async def test_failure_mid_stream_replaces_the_partial_text_with_the_fallback():
    class Breaking(FakeLLMProvider):
        async def stream(self, messages, tools):
            yield TextDelta("Hola, te")
            raise LLMUnavailableError("connection reset")

    uc, conv, messages, _, _, _ = build([])
    uc._llm = Breaking([])
    events = await run(uc, conv)
    assert kinds(events)[:3] == [MessageAcceptedEvent, DegradedEvent, TokenEvent]
    assert events[2] == TokenEvent(DEGRADED_NO_ACTIONS_TEXT)
    assert messages.by_role(MessageRole.ASSISTANT)[0]["text"] == DEGRADED_NO_ACTIONS_TEXT


@pytest.mark.asyncio
async def test_a_stalled_provider_is_cut_by_the_overall_deadline():
    class Stalled(FakeLLMProvider):
        async def stream(self, messages, tools):
            yield TextDelta("a")
            await asyncio.sleep(10)
            yield Completed("stop")

    uc, conv, messages, _, _, _ = build([], timeout=0.05)
    uc._llm = Stalled([])
    events = await asyncio.wait_for(run(uc, conv), 2)
    assert DegradedEvent("timeout") in events
    assert [r["role"] for r in messages.rows] == [MessageRole.CUSTOMER, MessageRole.ASSISTANT]


@pytest.mark.asyncio
async def test_empty_model_answer_degrades():
    uc, conv, _, _, _, _ = build([[Completed("stop")]])
    events = await run(uc, conv)
    assert DegradedEvent("unavailable") in events
    assert events[-1].message.text == DEGRADED_NO_ACTIONS_TEXT


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [OTHER, None])
async def test_foreign_missing_or_anonymous_conversation_is_not_found_and_stores_nothing(owner):
    """SPEC-05 Req. 1 · Scenario: Retomar una conversación (no es del solicitante)."""
    uc, conv, messages, uow, llm, _ = build([reply("x")])
    with pytest.raises(ConversationNotFoundError):
        await uc.send_message(owner, conv.id, "hola")
    with pytest.raises(ConversationNotFoundError):
        await uc.send_message(ANA, uuid.uuid4(), "hola")
    assert messages.rows == [] and uow.commits == 0 and llm.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", "   ", "x" * 1001])
async def test_blank_or_oversized_message_is_rejected(text):
    uc, conv, messages, _, _, _ = build([reply("x")])
    with pytest.raises(InvalidMessageError):
        await uc.send_message(ANA, conv.id, text)
    assert messages.rows == []


@pytest.mark.asyncio
async def test_title_is_assigned_only_on_the_first_message():
    """SPEC-05 Req. 1 · Scenario: Listado (título derivado del primer mensaje, máx. 40 caracteres)."""
    uc, conv, _, _, _, _ = build([reply("uno"), reply("dos")])
    await run(uc, conv, "Busco   zapatillas Nike para correr")
    assert conv.title == "zapatillas Nike para correr"
    await run(uc, conv, "otra cosa")
    assert conv.title == "zapatillas Nike para correr"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("hola, busco zapatillas adidas para correr", "zapatillas adidas para correr"),
        ("Hola, buenas", "Nueva conversación"),
        ("  HOLA:  buenos días!!!  necesito   zapatillas  ", "zapatillas"),
        ("quiero comprar", "comprar"),
        ("me gustaría, por favor, ver polos", "ver polos"),
        ("qué tal, hey, busco chimpunes", "chimpunes"),
        ("buenas noches, quisiera unas zapatillas", "unas zapatillas"),
        ("zapatillas adidas para correr con amortiguación máxima", "zapatillas adidas para correr con amorti"),
        ("", "Nueva conversación"),
        ("...,,,", "Nueva conversación"),
        ("holanda", "holanda"),
        ("buscando zapatillas", "buscando zapatillas"),
        ("[tarjeta oculta]", "[tarjeta oculta]"),
    ],
)
def test_derive_title_strips_greetings_fillers_and_truncates(text, expected):
    """SPEC-05 Req. 1 · Scenario: Título derivado de la intención del primer mensaje.

    Deterministic, no LLM call, at most 40 characters and a useful fallback.
    """
    title = derive_title(text)
    assert title == expected
    assert len(title) <= 40


@pytest.mark.asyncio
async def test_title_falls_back_when_the_first_message_has_no_intention():
    """SPEC-05 Req. 1 · Scenario: Primer mensaje sin contenido útil."""
    uc, conv, _, _, _, _ = build([reply("ok")])
    await run(uc, conv, "Hola, buenas")
    assert conv.title == "Nueva conversación"


@pytest.mark.asyncio
async def test_title_never_contains_sensitive_data():
    """SPEC-05 Req. 1 y 9 / RN-CNV-14: el título se deriva después de la redacción."""
    from src.shared.domain.sensitive_data_filter import SensitiveDataFilter

    uc, conv, _, _, _, _ = build(
        [reply("ok")], sanitize=lambda t: SensitiveDataFilter().redactar(t).texto
    )
    await run(uc, conv, "hola, mi tarjeta es 4111111111111111")
    assert conv.title == "mi tarjeta es [tarjeta oculta]"
    assert "4111" not in conv.title


@pytest.mark.asyncio
async def test_an_existing_title_is_never_replaced():
    uc, conv, _, _, _, _ = build([reply("ok")], conversation=FakeConversations(title="Ya tenía título"))
    await run(uc, conv, "mensaje nuevo")
    assert conv.title == "Ya tenía título"


@pytest.mark.asyncio
async def test_context_is_summary_plus_last_12_messages_without_tool_rows():
    """ADR-0005 / SPEC-05 RNF Contexto."""
    history = [(MessageRole.CUSTOMER if i % 2 == 0 else MessageRole.ASSISTANT, f"m{i}") for i in range(30)]
    history.insert(5, (MessageRole.TOOL, "tool row"))
    conv = FakeConversations(title="t", summary="El cliente busca zapatillas")
    uc, conv, _, _, llm, _ = build([reply("ok")], history=history, conversation=conv)
    await run(uc, conv, "nuevo")
    sent = llm.calls[0][0]
    assert sent[0].role is LLMRole.SYSTEM
    assert "El cliente busca zapatillas" in sent[0].content[0].text
    texts = [m.content[0].text for m in sent[1:]]
    assert len(texts) == CONTEXT_MESSAGES == 12
    assert texts[-1] == "nuevo" and texts[0] == "m19" and "tool row" not in texts


@pytest.mark.asyncio
async def test_system_prompt_routing_precedence_between_tools():
    """Routing contract by order: a named purchase and a tracking query are
    routed before the generic search / order-list tools are mentioned."""
    uc, conv, _, _, llm, _ = build([reply("ok")])
    await run(uc, conv, "hola")

    prompt = llm.calls[0][0][0].content[0].text
    for tool in ("agregar_al_carrito", "buscar_productos",
                 "consultar_seguimiento", "consultar_pedidos"):
        assert tool in prompt
    assert prompt.index("agregar_al_carrito") < prompt.index("buscar_productos")
    assert prompt.index("consultar_seguimiento") < prompt.index("consultar_pedidos")


@pytest.mark.asyncio
async def test_system_prompt_introduces_the_assistant_only_on_the_first_reply():
    """SPEC-05 Req. 12 · Scenario: Presentación en la primera respuesta."""
    uc, conv, _, _, llm, _ = build([reply("a")])
    await run(uc, conv)
    assert "primera respuesta" in llm.calls[0][0][0].content[0].text
    assert "Botleta" in llm.calls[0][0][0].content[0].text
    uc, conv, _, _, llm, _ = build([reply("b")], history=[(MessageRole.CUSTOMER, "hi"), (MessageRole.ASSISTANT, "hello")])
    await run(uc, conv)
    assert "Primera respuesta" not in llm.calls[0][0][0].content[0].text


@pytest.mark.asyncio
async def test_sanitizer_runs_before_persisting_prompting_and_titling():
    """SPEC-05 Req. 9: the filter of the tools module plugs in as `sanitize_text`."""
    from src.shared.domain.sensitive_data_filter import SensitiveDataFilter

    uc, conv, messages, _, llm, _ = build(
        [reply("ok")], sanitize=lambda t: SensitiveDataFilter().redactar(t).texto
    )
    text = "mi tarjeta 4111111111111111 y mi contraseña es Secreta123!"
    expected = "mi tarjeta [tarjeta oculta] y mi contraseña es [contraseña oculta]!"
    await run(uc, conv, text)
    assert messages.rows[0]["text"] == expected
    assert llm.calls[0][0][-1].content == (TextPart(expected),)
    assert conv.title == expected[:40]


@pytest.mark.asyncio
async def test_unexpected_persistence_failure_rolls_back_and_raises():
    uc, conv, messages, uow, _, _ = build([reply("x")])
    original_add = messages.add

    async def failing_add(conversation_id, role, text, **extra):
        if role is MessageRole.ASSISTANT:
            raise RuntimeError("db down")
        return await original_add(conversation_id, role, text, **extra)

    messages.add = failing_add
    with pytest.raises(RuntimeError):
        await run(uc, conv)
    assert uow.rollbacks == 1 and uow.commits == 1  # customer message stayed committed


@pytest.mark.asyncio
async def test_each_block_of_a_tool_result_is_streamed_and_stored_in_order():
    first, second = {"type": "CARRUSEL_PRODUCTOS"}, {"type": "FORMULARIO"}
    tools = FakeToolExecutor({"buscar_productos": ToolResult("OK", blocks=(first, second))})
    uc, conv, messages, _, _, _ = build([tool_turn("c1", "buscar_productos", {}), reply("listo")], tools=tools)
    events = await run(uc, conv)
    assert [e.block for e in events if isinstance(e, BlockEvent)] == [first, second]
    assert messages.by_role(MessageRole.ASSISTANT)[0]["blocks"]["blocks"] == [first, second]


def _detail(product_id):
    return {"tipo": "DETALLE_PRODUCTO", "datos": {"producto": {"product_id": product_id, "name": product_id}}}


def _carousel(*product_ids):
    return {"tipo": "CARRUSEL_PRODUCTOS", "datos": {"productos": [{"product_id": p} for p in product_ids]}}


async def _run_with_tool_blocks(*blocks_per_call):
    results = iter(ToolResult("OK", {}, blocks=tuple(b)) for b in blocks_per_call)
    tools = FakeToolExecutor({"ver_detalle_producto": lambda _args: next(results)})
    turns = [tool_turn(f"c{i}", "ver_detalle_producto", {}) for i in range(len(blocks_per_call))]
    uc, conv, messages, *_ = build([*turns, reply("listo")], tools=tools)
    events = await run(uc, conv)
    stored = messages.by_role(MessageRole.ASSISTANT)[0]["blocks"]["blocks"]
    return [e.block for e in events if isinstance(e, BlockEvent)], stored


@pytest.mark.asyncio
async def test_duplicate_product_detail_is_emitted_and_stored_once():
    emitted, stored = await _run_with_tool_blocks([_detail("prod-1")], [_detail("prod-1")])
    assert emitted == [_detail("prod-1")] and stored == [_detail("prod-1")]


@pytest.mark.asyncio
async def test_different_product_details_are_both_kept():
    emitted, stored = await _run_with_tool_blocks([_detail("prod-1")], [_detail("prod-2")])
    assert emitted == stored == [_detail("prod-1"), _detail("prod-2")]


@pytest.mark.asyncio
async def test_carousel_with_the_same_product_set_is_emitted_once_but_other_sets_are_kept():
    emitted, stored = await _run_with_tool_blocks(
        [_carousel("a", "b")], [_carousel("b", "a")], [_carousel("a", "c")]
    )
    assert emitted == stored == [_carousel("a", "b"), _carousel("a", "c")]


@pytest.mark.asyncio
async def test_detail_and_carousel_of_the_same_product_do_not_collide():
    emitted, _ = await _run_with_tool_blocks([_carousel("a")], [_detail("a")])
    assert [b["tipo"] for b in emitted] == ["CARRUSEL_PRODUCTOS", "DETALLE_PRODUCTO"]


@pytest.mark.asyncio
async def test_follow_up_turn_shows_the_detail_again_because_dedupe_is_per_turn():
    """#333 dedupes one answer; a later question about the same product may show its card again."""
    tools = FakeToolExecutor({"ver_detalle_producto": ToolResult("OK", {}, blocks=(_detail("prod-1"),))})
    uc, conv, messages, *_ = build([
        tool_turn("c1", "ver_detalle_producto", {}), reply("Aquí está el detalle."),
        tool_turn("c2", "ver_detalle_producto", {}), reply("Te lo muestro otra vez."),
    ], tools=tools)

    first = await run(uc, conv, "detalle de las Duramo")
    second = await run(uc, conv, "¿para qué me servirían?")

    assert [e.block for e in first if isinstance(e, BlockEvent)] == [_detail("prod-1")]
    assert [e.block for e in second if isinstance(e, BlockEvent)] == [_detail("prod-1")]
    assert [row["blocks"]["blocks"] for row in messages.by_role(MessageRole.ASSISTANT)] == [
        [_detail("prod-1")], [_detail("prod-1")],
    ]


@pytest.mark.asyncio
async def test_cart_block_still_streams_once_with_the_latest_snapshot():
    first, last = {"tipo": "CARRITO", "datos": {"n": 1}}, {"tipo": "CARRITO", "datos": {"n": 2}}
    emitted, stored = await _run_with_tool_blocks([first], [last])
    assert emitted == stored == [last]


@pytest.mark.asyncio
async def test_text_of_different_iterations_is_separated():
    tools = FakeToolExecutor({"buscar_productos": ToolResult("OK", {})})
    first = [TextDelta("Voy a buscar."), *tool_turn("c1", "buscar_productos", {})]
    uc, conv, messages, *_ = build([first, reply("Encontré dos.")], tools=tools)
    events = await run(uc, conv)
    assert events[-1].message.text == "Voy a buscar. Encontré dos."
    assert [e.text for e in events if isinstance(e, TokenEvent)] == ["Voy a buscar. Encontré dos."]


@pytest.mark.asyncio
async def test_degraded_reply_keeps_blocks_of_executed_tools_before_the_quick_actions():
    block = {"type": "CARRUSEL_PRODUCTOS", "items": []}
    tools = FakeToolExecutor({"buscar_productos": ToolResult("OK", blocks=(block,))})
    uc, conv, messages, _, _, _ = build(
        [tool_turn("c1", "buscar_productos", {}), LLMUnavailableError("down")], tools=tools
    )
    events = await run(uc, conv)
    streamed = [e.block for e in events if isinstance(e, BlockEvent)]
    stored = messages.by_role(MessageRole.ASSISTANT)[0]["blocks"]["blocks"]
    assert streamed == stored and stored[0] == block and stored[1]["tipo"] == "ACCIONES_RAPIDAS"


@pytest.mark.asyncio
async def test_closing_the_stream_after_a_tool_ran_commits_its_row():
    tools = FakeToolExecutor({"vaciar_carrito": ToolResult("OK", blocks=({"type": "CARRITO"},))})
    uc, conv, messages, uow, _, _ = build([tool_turn("c1", "vaciar_carrito", {}), reply("listo")], tools=tools)
    stream = await uc.send_message(ANA, conv.id, "vacía mi carrito")
    seen = []
    async for event in stream:
        seen.append(event)
        if isinstance(event, BlockEvent):
            break
    await stream.aclose()
    assert len(messages.by_role(MessageRole.TOOL)) == 1
    assert uow.commits == 2 and uow.rollbacks == 0  # customer message, then the executed tool row
    assert messages.by_role(MessageRole.ASSISTANT) == []


@pytest.mark.asyncio
async def test_closing_the_stream_before_any_tool_ran_rolls_back():
    uc, conv, messages, uow, _, _ = build([reply("hola")])
    stream = await uc.send_message(ANA, conv.id, "hola")
    await stream.__anext__()  # MessageAcceptedEvent
    await stream.aclose()
    assert uow.commits == 1 and uow.rollbacks == 1
    assert [r["role"] for r in messages.rows] == [MessageRole.CUSTOMER]


@pytest.mark.asyncio
async def test_cancelling_the_turn_ends_the_unit_of_work_and_is_not_swallowed():
    class Stalled(FakeLLMProvider):
        async def stream(self, messages, tools):
            await asyncio.sleep(10)
            yield Completed("stop")

    uc, conv, _, uow, _, _ = build([], timeout=30)
    uc._llm = Stalled([])
    task = asyncio.ensure_future(run(uc, conv))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert uow.rollbacks == 1


class FakeAttachments:
    def __init__(self, *, valid=True, images=None):
        self.valid = valid
        self.images = images or {}
        self.linked: list[tuple[list, uuid.UUID]] = []

    async def validate_for_message(self, caller, conversation_id, attachment_ids):
        if not self.valid:
            raise AttachmentError("RECURSO_NO_ENCONTRADO", "Adjunto no encontrado.", status=404)
        return [type("Row", (), {"id": attachment_id})() for attachment_id in attachment_ids]

    async def link(self, rows, message_id):
        self.linked.append(([row.id for row in rows], message_id))

    async def context_images(self, messages):
        return self.images


@pytest.mark.asyncio
async def test_message_with_attachments_validates_and_links_them():
    attachments = FakeAttachments()
    uc, conv, messages, _, _, _ = build([reply("Veo la imagen")], attachments=attachments)
    attachment_id = uuid.uuid4()

    events = await run(uc, conv, "", attachment_ids=[attachment_id])

    assert isinstance(events[0], MessageAcceptedEvent)
    assert attachments.linked[0][0] == [attachment_id]
    assert attachments.linked[0][1] == events[0].message.id


@pytest.mark.asyncio
async def test_invalid_attachment_is_propagated_before_persisting_the_message():
    attachments = FakeAttachments(valid=False)
    uc, conv, messages, uow, _, _ = build([reply("x")], attachments=attachments)

    with pytest.raises(AttachmentError):
        await uc.send_message(ANA, conv.id, "hola", attachment_ids=[uuid.uuid4()])

    assert messages.rows == []
    assert uow.commits == 0


@pytest.mark.asyncio
async def test_image_only_message_is_sent_to_the_llm_as_base64_parts():
    image = ImagePart(media_type="image/png", data_base64="aGVsbG8=")
    attachments = FakeAttachments()
    uc, conv, _, _, llm, _ = build([reply("Veo zapatillas")], attachments=attachments)
    attachment_id = uuid.uuid4()
    stream = await uc.send_message(ANA, conv.id, "", attachment_ids=[attachment_id])
    first = await stream.__anext__()
    attachments.images = {first.message.id: [image]}

    events = [first, *[event async for event in stream]]

    assert any(isinstance(event, FinalEvent) for event in events)
    user_messages = [m for m in llm.calls[0][0] if m.role is LLMRole.USER]
    assert any(any(isinstance(part, ImagePart) for part in message.content) for message in user_messages)


@pytest.mark.asyncio
async def test_image_only_without_vision_degrades_but_text_still_works():
    attachments = FakeAttachments()
    uc, conv, _, _, _, _ = build(
        [reply("respuesta de texto")], attachments=attachments,
    )
    uc._llm._supports_vision = False
    attachment_id = uuid.uuid4()
    stream = await uc.send_message(ANA, conv.id, "", attachment_ids=[attachment_id])
    await stream.__anext__()  # accepted; the image is not in context_images

    events = [event async for event in stream]

    assert any(isinstance(event, DegradedEvent) and event.reason == "image_unavailable" for event in events)
    final = next(event for event in events if isinstance(event, FinalEvent))
    assert "No pude analizar la imagen" in final.message.text


def _search_world(reply_text, arguments, *, code="OK"):
    tools = FakeToolExecutor({"buscar_productos": ToolResult(code, {"total": 0})})
    return build(
        [tool_turn("c1", "buscar_productos", arguments), reply(reply_text)], tools=tools
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("customer_text,arguments", [
    ("tienes zapatillas de menos de 300 soles?", {"q": "zapatillas", "precioMax": 300}),
    ("zapatillas por debajo de 300", {"q": "zapatillas", "precioMax": 300}),
    ("zapatillas hasta S/ 300", {"q": "zapatillas", "precioMax": "300.00"}),
    ("zapatillas desde 100", {"q": "zapatillas", "precio_min": 100}),
])
async def test_price_filter_echoed_from_customer_message_is_kept(customer_text, arguments):
    amount = "S/ 100" if "precio_min" in arguments else "S/ 300"
    uc, conv, _, _, _, _ = _search_world(f"No encontré zapatillas por menos de {amount}", arguments)

    events = await run(uc, conv, customer_text)

    assert events[-1].message.text == f"No encontré zapatillas por menos de {amount}"


def test_budget_argument_is_kept_apart_from_tool_amounts():
    turn = _Turn()
    turn.set_customer_text("tengo un presupuesto de S/ 300")
    turn.authorize_filter_arguments({"presupuestoMax": 300, "precioMax": 450, "precio_min": "x"})
    # The budget is filter evidence only; `authorized_amounts` stays tool-only.
    assert turn.customer_filter_amounts == {Decimal("300")}
    assert turn.authorized_amounts == set()


@pytest.mark.asyncio
async def test_price_filter_not_in_customer_message_is_replaced():
    uc, conv, _, _, _, _ = _search_world(
        "No encontré zapatillas por menos de S/ 500", {"q": "zapatillas", "precioMax": 500}
    )

    events = await run(uc, conv, "zapatillas por debajo de 300")

    assert events[-1].message.text == "No encontré zapatillas por menos de ese importe"


@pytest.mark.asyncio
async def test_customer_amount_in_another_argument_is_not_authorized():
    uc, conv, _, _, _, _ = _search_world("Cuesta S/ 300", {"q": "300", "talla": "300"})

    events = await run(uc, conv, "zapatillas por debajo de 300")

    assert events[-1].message.text == "Cuesta ese importe"


@pytest.mark.asyncio
async def test_invented_product_price_is_still_replaced_with_a_customer_filter():
    uc, conv, _, _, _, _ = _search_world(
        "Menos de S/ 300 hay las Nike a S/ 199.90", {"q": "zapatillas", "precioMax": 300}
    )

    events = await run(uc, conv, "zapatillas por debajo de 300")

    assert events[-1].message.text == "Menos de S/ 300 hay las Nike a ese importe"


@pytest.mark.asyncio
async def test_customer_budget_is_never_authorized_as_a_product_price():
    """RN-CNV-12 / SPEC-05 Req. 7: "300" as budget does not authorize "S/ 300" as price."""
    uc, conv, _, _, _, _ = _search_world(
        "Sí, hay una a S/ 300", {"q": "zapatillas", "precioMax": 300}
    )

    events = await run(uc, conv, "tengo 300 de presupuesto")

    assert events[-1].message.text == "Sí, hay una a ese importe"


@pytest.mark.asyncio
async def test_budget_filter_echo_survives_next_to_a_tool_price():
    tools = FakeToolExecutor({
        "buscar_productos": ToolResult("OK", {"texto": "Nike Revolution 7: S/ 279.90"}),
    })
    uc, conv, _, _, _, _ = build(
        [tool_turn("c1", "buscar_productos", {"q": "zapatillas", "precioMax": 300}),
         reply("Con tu presupuesto de S/ 300: Nike Revolution 7 a S/ 279.90")],
        tools=tools,
    )

    events = await run(uc, conv, "menos de 300")

    assert events[-1].message.text == (
        "Con tu presupuesto de S/ 300: Nike Revolution 7 a S/ 279.90")


@pytest.mark.asyncio
async def test_size_number_is_not_authorized_as_a_price():
    uc, conv, _, _, _, _ = _search_world(
        "La talla 42 cuesta S/ 42", {"q": "zapatillas", "talla": "42", "precioMax": 300}
    )

    events = await run(uc, conv, "talla 42 por menos de 300")

    assert events[-1].message.text == "La talla 42 cuesta ese importe"


@pytest.mark.asyncio
async def test_failed_tool_call_does_not_authorize_its_price_filter():
    uc, conv, _, _, _, _ = _search_world(
        "No encontré nada por menos de S/ 300", {"q": "zapatillas", "precioMax": 300},
        code="SERVICIO_NO_DISPONIBLE",
    )

    events = await run(uc, conv, "zapatillas por debajo de 300")

    assert events[-1].message.text == "No encontré nada por menos de ese importe"


@pytest.mark.asyncio
async def test_price_filter_authorization_does_not_leak_to_the_next_turn():
    uc, conv, _, _, _, _ = _search_world(
        "Menos de S/ 300", {"q": "zapatillas", "precioMax": 300}
    )
    await run(uc, conv, "zapatillas por debajo de 300")
    # A fresh turn without a tool call has no filter evidence.
    uc2, conv2, _, _, _, _ = build([reply("Sigue siendo S/ 300")])

    events = await run(uc2, conv2, "gracias")

    assert events[-1].message.text == "Sigue siendo ese importe"


@pytest.mark.asyncio
async def test_corrected_replies_never_expose_placeholders():
    tools = FakeToolExecutor({"ver_carrito": ToolResult("OK", {"currency": "PEN", "total": "1.00"})})
    uc, conv, _, _, _, _ = build(
        [tool_turn("c1", "ver_carrito", {}),
         reply("Total S/ 999.00 con 40% de descuento y envío S/ 25.00")],
        tools=tools,
    )

    events = await run(uc, conv)

    text = events[-1].message.text
    assert text == "Total ese importe con ese descuento y envío ese importe"
    assert "[" not in text and "no verificado" not in text
