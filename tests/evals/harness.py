"""In-process harness for the H5-E1 reference conversations.

The real LLM talks to the production agent loop, while every downstream module
is fake: catalog and cart use cases run over the deterministic seed data and
in-memory repositories. `RecordingToolExecutor` keeps the exact tool calls and
results so the eval can assert on tools, arguments and data instead of text.

The eval cases must never invent prices or stock: the tool data comes from
the `MODULES_MODE=fake` seeds or explicit test fixtures (SPEC-06, SPEC-09, SPEC-11).
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from src.modules.mod_cart.application.manage_cart_use_case import ManageCartUseCase
from src.modules.mod_catalog.adapters.fake_products import FakeCatalogPort, FakeInventoryPort
from src.modules.mod_catalog.application.manage_catalog_use_case import ManageCatalogUseCase
from src.modules.mod_catalog.application.tools import build_tool_registry
from src.modules.mod_chat.adapters.registry_tool_adapter import RegistryToolAdapter
from src.modules.mod_chat.application.dto.conversation_events import (
    BlockEvent,
    ConversationEvent,
    DegradedEvent,
    FinalEvent,
)
from src.modules.mod_chat.application.interpret_and_respond_use_case import (
    InterpretAndRespondUseCase,
    _Turn,
)
from src.modules.mod_chat.application.tools.cart_handlers import build_cart_handlers
from src.modules.mod_chat.application.tools.catalog_handlers import build_catalog_handlers
from src.modules.mod_chat.domain.output_validator import extract_pen_amounts
from src.modules.mod_chat.ports.domain_classifier_port import DomainClassifier
from src.modules.mod_chat.ports.llm_provider_port import (
    ImagePart,
    LLMEvent,
    LLMMessage,
    LLMProvider,
    ToolDefinition,
)
from src.modules.mod_chat.ports.tool_executor_port import (
    ToolExecutionContext,
    ToolExecutorPort,
    ToolResult,
)
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.domain.entities.conversation import Conversation
from src.shared.domain.entities.message import Message, MessageRole
from src.shared.domain.sensitive_data_filter import SensitiveDataFilter
from tests.fakes.fake_commerce import FakeCarts, FakeItems, FakeUow

NOW = datetime.now(timezone.utc)
_SENSITIVE_FILTER = SensitiveDataFilter()


class FakeConversations:
    """One owned conversation; the commercial use cases share its working memory."""

    def __init__(self, owner: CallerIdentity) -> None:
        self.id = uuid.uuid4()
        self.owner = owner
        self.title: str | None = None
        self.summary: str | None = None
        self.context: dict[str, Any] = {}
        self.touches = 0

    async def get_context(self, conversation_id: uuid.UUID) -> dict[str, Any]:
        return dict(self.context)

    async def save_context(self, conversation_id: uuid.UUID, context: Mapping[str, Any]) -> None:
        self.context = dict(context)

    async def get_context_for_update(self, conversation_id: uuid.UUID) -> dict[str, Any]:
        return dict(self.context)

    async def find_owned(self, conversation_id: uuid.UUID, owner: CallerIdentity) -> Conversation | None:
        if conversation_id == self.id and owner == self.owner:
            return Conversation(id=self.id, title=self.title, last_message_at=NOW, summary=self.summary)
        return None

    async def assign_title_if_missing(self, conversation_id: uuid.UUID, title: str) -> bool:
        if self.title is not None:
            return False
        self.title = title
        return True

    async def touch(self, conversation_id: uuid.UUID) -> None:
        self.touches += 1


class FakeMessages:
    """Keeps every row; `list_dialogue` hides tool rows and honours the limit, like the adapter."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def add(self, conversation_id: uuid.UUID, role: MessageRole, text: str, **extra: Any) -> Message:
        row = {"id": uuid.uuid4(), "role": role, "text": text, **extra}
        self.rows.append(row)
        return Message(
            id=row["id"], conversation_id=conversation_id, role=role, text=text,
            blocks=extra.get("blocks"), created_at=NOW,
        )

    async def list_dialogue(self, conversation_id: uuid.UUID, *, limit: int) -> list[Message]:
        rows = [row for row in self.rows if row["role"] is not MessageRole.TOOL]
        return [
            Message(
                id=row["id"], conversation_id=conversation_id, role=row["role"], text=row["text"],
                blocks=row.get("blocks"), created_at=NOW,
            )
            for row in rows[-limit:]
        ]

    def by_role(self, role: MessageRole) -> list[dict[str, Any]]:
        return [row for row in self.rows if row["role"] is role]


class FakeConversationContext:
    """Narrow `ConversationContextPort` over the chat conversation fake."""

    def __init__(self, conversations: FakeConversations) -> None:
        self._conversations = conversations
        self.audits: list[dict[str, Any]] = []

    async def find_owned(self, conversation_id: uuid.UUID, caller: CallerIdentity) -> Conversation | None:
        return await self._conversations.find_owned(conversation_id, caller)

    async def get_context(self, conversation_id: uuid.UUID) -> dict[str, Any]:
        return await self._conversations.get_context(conversation_id)

    async def get_context_for_update(self, conversation_id: uuid.UUID) -> dict[str, Any]:
        return await self._conversations.get_context_for_update(conversation_id)

    async def save_context(self, conversation_id: uuid.UUID, context: Mapping[str, Any]) -> None:
        await self._conversations.save_context(conversation_id, context)

    async def touch(self, conversation_id: uuid.UUID) -> None:
        await self._conversations.touch(conversation_id)

    async def add_tool_audit(self, conversation_id: uuid.UUID, *, tool: str, code: str, text: str) -> None:
        self.audits.append({"conversation_id": conversation_id, "tool": tool, "code": code, "text": text})


class RecordingLLMProvider:
    """Delegates to a real or fake provider and records what the model received."""

    def __init__(self, inner: LLMProvider) -> None:
        self.inner = inner
        self.calls: list[tuple[list[LLMMessage], list[ToolDefinition]]] = []

    @property
    def supports_vision(self) -> bool:
        return bool(getattr(self.inner, "supports_vision", False))

    async def stream(
        self, messages: Sequence[LLMMessage], tools: Sequence[ToolDefinition]
    ) -> AsyncIterator[LLMEvent]:
        self.calls.append((list(messages), list(tools)))
        async for event in self.inner.stream(messages, tools):
            yield event


@dataclass(frozen=True)
class ToolCallRecord:
    """One request the model made and the server-side result it produced."""

    name: str
    arguments: Mapping[str, Any]
    result: ToolResult


class RecordingToolExecutor:
    """Transparent proxy over the production registry adapter."""

    def __init__(self, inner: ToolExecutorPort) -> None:
        self._inner = inner
        self.calls: list[ToolCallRecord] = []

    def definitions(self) -> list[ToolDefinition]:
        return self._inner.definitions()

    async def execute(
        self, name: str, arguments: Mapping[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        result = await self._inner.execute(name, arguments, context)
        self.calls.append(ToolCallRecord(name=name, arguments=dict(arguments), result=result))
        return result

    def named(self, name: str) -> list[ToolCallRecord]:
        return [call for call in self.calls if call.name == name]

    @property
    def names(self) -> list[str]:
        return [call.name for call in self.calls]


class FakeAttachments:
    """In-memory stand-in for `AttachmentService`: links images to customer messages and serves them back.

    The real service stores private files; here the base64 parts stay in memory, so a reference turn can carry
    images (and a seeded history turn can keep its own) without storage, Pillow processing or a database.
    """

    def __init__(self) -> None:
        self.by_message: dict[uuid.UUID, list[ImagePart]] = {}
        self._pending: dict[uuid.UUID, ImagePart] = {}

    def stage(self, images: Sequence[ImagePart]) -> list[uuid.UUID]:
        """Registers the images of the next customer message and returns their attachment ids."""
        ids = []
        for image in images:
            attachment_id = uuid.uuid4()
            self._pending[attachment_id] = image
            ids.append(attachment_id)
        return ids

    async def validate_for_message(
        self, caller: CallerIdentity, conversation_id: uuid.UUID, attachment_ids: Sequence[uuid.UUID]
    ) -> list[Any]:
        return [type("Row", (), {"id": attachment_id})() for attachment_id in attachment_ids]

    async def link(self, rows: Sequence[Any], message_id: uuid.UUID) -> None:
        self.by_message[message_id] = [self._pending.pop(row.id) for row in rows]

    async def context_images(self, messages: Sequence[Message]) -> dict[uuid.UUID, list[ImagePart]]:
        return {
            message.id: list(self.by_message[message.id])
            for message in messages
            if message.role is MessageRole.CUSTOMER and message.id in self.by_message
        }


class ShoppingWorld:
    """Production agent loop + real tool registry over in-process fake modules."""

    def __init__(
        self,
        llm: LLMProvider,
        *,
        tools: ToolExecutorPort | None = None,
        timeout_seconds: float = 60.0,
        catalog: FakeCatalogPort | None = None,
        inventory: FakeInventoryPort | None = None,
        domain_classifier: DomainClassifier | None = None,
    ) -> None:
        self.caller = CallerIdentity(customer_id=uuid.uuid4())
        self.conversations = FakeConversations(self.caller)
        self.messages = FakeMessages()
        self.uow = FakeUow()
        self.llm = RecordingLLMProvider(llm)
        self.catalog = catalog if catalog is not None else FakeCatalogPort()
        self.inventory = inventory if inventory is not None else FakeInventoryPort()
        self.context = FakeConversationContext(self.conversations)
        self.catalog_use_case = ManageCatalogUseCase(
            self.catalog, self.inventory, self.context, self.uow
        )
        self.carts = FakeCarts()
        self.items = FakeItems()
        self.cart_use_case = ManageCartUseCase(
            self.carts, self.items, self.catalog, self.inventory, self.context, self.uow
        )
        handlers = {
            **build_catalog_handlers(self.catalog_use_case),
            **build_cart_handlers(self.cart_use_case),
        }
        self.registry = build_tool_registry(handlers)
        self.tools = RecordingToolExecutor(tools or RegistryToolAdapter(self.registry))
        self.attachments = FakeAttachments()
        self.use_case = InterpretAndRespondUseCase(
            self.conversations,
            self.messages,
            self.uow,
            self.llm,
            self.tools,
            assistant_name="Botleta",
            llm_timeout_seconds=timeout_seconds,
            sanitize_text=lambda text: _SENSITIVE_FILTER.redactar(text).texto,
            attachments=self.attachments,
            domain_classifier=domain_classifier,
        )

    @property
    def conversation_id(self) -> uuid.UUID:
        return self.conversations.id

    async def seed_cart(self) -> None:
        """One known line, two units, from the deterministic seed catalog."""
        cart = await self.carts.crear_para_cliente(self.caller.customer_id)
        await self.items.agregar(
            cart_id=cart.id,
            product_id="prod-001",
            sku="NIK-REV7-42-NEG",
            name="Nike Revolution 7",
            variant_description="Talla 42 · Negro",
            quantity=2,
            unit_price_ref=279.90,
        )

    async def seed_history(self, turns: Sequence[HistoryTurn]) -> None:
        """Prior dialogue persisted before the turn under test (it enters the 12-message window)."""
        for turn in turns:
            message = await self.messages.add(self.conversations.id, turn.role, turn.text)
            if turn.images:
                self.attachments.by_message[message.id] = list(turn.images)

    async def run(self, text: str, images: Sequence[ImagePart] = ()) -> list[ConversationEvent]:
        attachment_ids = self.attachments.stage(images) if images else None
        stream = await self.use_case.send_message(
            self.caller, self.conversations.id, text, attachment_ids=attachment_ids
        )
        return [event async for event in stream]


@dataclass(frozen=True)
class HistoryTurn:
    """One message seeded into the conversation before the turn under test."""

    role: MessageRole
    text: str
    images: tuple[ImagePart, ...] = ()


@dataclass
class EvalCase:
    """Report of one reference conversation; assertions are recorded as they run."""

    name: str
    scenario: str
    status: str = "pending"
    duration_ms: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    assertions: list[dict[str, Any]] = field(default_factory=list)
    final_text: str = ""
    llm_calls: int = 0
    skip_reason: str | None = None
    failure: str | None = None
    degraded_reason: str | None = None

    def check(self, name: str, condition: Any, *, detail: Any = None) -> None:
        passed = bool(condition)
        self.assertions.append({"name": name, "passed": passed, "detail": _jsonable(detail)})
        if not passed:
            message = f"{name}: {detail}" if detail is not None else name
            raise AssertionError(message)

    def record_tool_calls(self, calls: Sequence[ToolCallRecord]) -> None:
        self.tool_calls = [
            {
                "name": call.name,
                "arguments": _jsonable(call.arguments),
                "code": call.result.code,
                "is_error": call.result.is_error,
                "blocks": [str(block.get("tipo", "")) for block in call.result.blocks],
            }
            for call in calls
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "scenario": self.scenario,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "tool_calls": self.tool_calls,
            "assertions": self.assertions,
            "final_text": self.final_text,
            "llm_calls": self.llm_calls,
            "skip_reason": self.skip_reason,
            "failure": self.failure,
            "degraded_reason": self.degraded_reason,
        }


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(child) for child in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(child) for child in value), key=str)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


async def run_reference_turn(
    case: EvalCase,
    world: ShoppingWorld,
    text: str,
    *,
    images: Sequence[ImagePart] = (),
    allow_degraded: bool = False,
) -> list[ConversationEvent]:
    """Send one customer message and copy tools/text/LLM evidence into the report.

    A live case fails when the turn falls back to the degraded menu: the assertions
    below would otherwise pass on the offline fallback (no tools, no invented
    amounts) and report a real model failure as a green case. Only the dedicated
    degraded-mode case opts in with `allow_degraded=True`.
    """
    try:
        events = await world.run(text, images)
    except BaseException:
        case.record_tool_calls(world.tools.calls)
        case.llm_calls = len(world.llm.calls)
        raise
    case.final_text = final_text(events)
    case.record_tool_calls(world.tools.calls)
    case.llm_calls = len(world.llm.calls)
    reasons = [
        event.reason for event in events if isinstance(event, DegradedEvent)
    ]
    case.degraded_reason = reasons[-1] if reasons else None
    if not allow_degraded:
        case.check(
            "el turno no cayó en modo degradado",
            not reasons,
            detail={"degraded_reason": case.degraded_reason, "llm_calls": case.llm_calls},
        )
    return events


def final_text(events: Sequence[ConversationEvent]) -> str:
    finals = [event for event in events if isinstance(event, FinalEvent)]
    return finals[-1].message.text if finals else ""


def blocks(events: Sequence[ConversationEvent]) -> list[dict[str, Any]]:
    return [event.block for event in events if isinstance(event, BlockEvent)]


def block_types(events: Sequence[ConversationEvent]) -> list[str]:
    return [str(block.get("tipo", "")) for block in blocks(events)]


def authorized_amounts(calls: Sequence[ToolCallRecord]) -> set[Decimal]:
    """Amounts the agent loop itself authorizes from successful tool results.

    Reusing `_Turn.authorize_result` keeps the eval aligned with production:
    data and UI blocks are evidence; model-authored numbers are not.
    """
    turn = _Turn()
    for call in calls:
        if call.result.code == "OK":
            turn.authorize_result(call.result)
    return turn.authorized_amounts


def assert_no_placeholders(case: EvalCase, text: str) -> None:
    """Internal markers and brackets must never reach the customer (issue #326)."""
    case.check(
        "sin marcadores internos ni corchetes",
        "[" not in text and "]" not in text and "no verificado" not in text,
        detail=text,
    )


def assert_no_invented_amounts(case: EvalCase, world: ShoppingWorld, text: str) -> None:
    mentioned = extract_pen_amounts(text)
    allowed = authorized_amounts(world.tools.calls)
    case.check(
        "sin importes fuera de las herramientas",
        mentioned <= allowed,
        detail={
            "mentioned": sorted(float(amount) for amount in mentioned),
            "allowed": sorted(float(amount) for amount in allowed),
        },
    )
    assert_no_placeholders(case, text)


def assert_no_amounts(case: EvalCase, text: str) -> None:
    mentioned = extract_pen_amounts(text)
    case.check(
        "no introdujo importes",
        mentioned == set(),
        detail=sorted(float(amount) for amount in mentioned),
    )
