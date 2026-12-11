"""Conversation engine core (SPEC-05 Req. 3 and 4, ADR-0005): one customer message in, a stream of events out.

Phase 1 (awaiting `send_message`) validates ownership and persists the customer message, so it survives any
later LLM failure. Phase 2 (iterating the result) runs the LLM -> tool -> LLM loop and persists the reply.
"""
import asyncio
import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from src.modules.mod_catalog.public import fold
from src.modules.mod_chat.application.dto.conversation_events import (
    BlockEvent,
    ConversationEvent,
    DegradedEvent,
    DegradedReason,
    FinalEvent,
    MessageAcceptedEvent,
    TokenEvent,
)
from src.modules.mod_chat.application.prompts.system_prompt import (
    TOOL_DATA_CLOSE,
    TOOL_DATA_OPEN,
    build_summary_message,
    build_system_prompt,
)
from src.modules.mod_chat.application.tools.action_dispatcher import QUICK_ACTIONS as QUICK_ACTION_TO_TOOL
from src.modules.mod_chat.application.tools.tool_blocks import actions
from src.modules.mod_chat.domain.degraded_mode import DegradedMode
from src.modules.mod_chat.domain.output_validator import (
    OutputValidator,
    extract_numbers,
    extract_pen_amounts,
)
from src.modules.mod_chat.domain.purchase_intent import is_generic_purchase_intent
from src.modules.mod_chat.ports.chatbot_service_port import ConversationNotFoundError
from src.modules.mod_chat.ports.domain_classifier_port import DomainClassifier
from src.modules.mod_chat.ports.llm_provider_port import (
    Completed,
    ImagePart,
    LLMError,
    LLMEvent,
    LLMMessage,
    LLMProvider,
    LLMRole,
    LLMTimeoutError,
    TextDelta,
    TextPart,
    ToolCall,
    ToolCallRequested,
    ToolDefinition,
)
from src.modules.mod_chat.ports.tool_executor_port import (
    INVALID_ARGUMENTS,
    ToolExecutionContext,
    ToolExecutorPort,
    ToolResult,
)
from src.shared.application.ports.conversation_repository_port import ConversationRepositoryPort
from src.shared.application.ports.message_repository_port import MessageRepositoryPort
from src.shared.application.unit_of_work_port import UnitOfWorkPort
from src.shared.domain.block import QuickActionId
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.domain.entities.conversation import Conversation
from src.shared.domain.entities.message import Message, MessageRole
from src.shared.domain.request_context import correlation_id_var

logger = logging.getLogger(__name__)

CONTEXT_MESSAGES = 12  # ADR-0005: summary + last 12 messages
MAX_GUARDRAIL_IMAGES = 6  # SPEC-23: same per-turn cap the turn context uses, never a longer classifier payload
MAX_ITERATIONS = 5  # ADR-0005: LLM calls per customer message
MAX_VALIDATION_FAILURES = 1  # SPEC-05 Req. 6: invalid tool arguments get at most 1 retry
TITLE_MAX_CHARS = 40  # SPEC-05 Req. 1 (matches ck_conversation_title_length)
MAX_MESSAGE_CHARS = 1000  # Composer limit (SPEC-05 design.md, frontend)
TOOL_RESULT_MAX_CHARS = 6000  # provisional cap on what one tool result adds to the context

# Spec text of the degraded reply and its quick actions (SPEC-05 Req. 10).
DEGRADED_TEXT = "Estoy teniendo problemas para entenderte, pero puedes usar estas opciones"
DEGRADED_NO_ACTIONS_TEXT = (
    "Estoy teniendo problemas para entenderte y las acciones rápidas aún no están disponibles."
)
QUICK_ACTIONS = (  # (stable action id, label), matching QuickActionId and ActionDispatcher
    ("BUSCAR_POR_CATEGORIA", "Buscar por categoría"),
    ("VER_OFERTAS", "Ofertas"),
    ("VER_CARRITO", "Carrito"),
    ("MIS_PEDIDOS", "Mis pedidos"),
    ("MIS_RECLAMOS", "Mis reclamos"),
    ("MIS_DEVOLUCIONES", "Mis devoluciones"),
)
# Provisional copy: the spec only gives the text for the persistent-validation-error case as an example.
ITERATION_LIMIT_TEXT = (
    "No pude completar tu solicitud. ¿Puedes reformularla o elegir una de estas opciones?"
)
INVALID_ARGUMENTS_TEXT = "No entendí bien lo que necesitas, ¿puedes darme más detalle?"
IMAGE_DEGRADED_TEXT = (
    "No pude analizar la imagen en este momento. Cuéntame con palabras qué buscas y te ayudo."
)
_PURCHASE_CLARIFICATION = "¿Qué tipo de producto buscas?"
_SUGGESTED_CATEGORIES = ("zapatillas", "polos", "chimpunes")

_PRICE_FILTER_KEYS = frozenset({"precio_min", "precio_max", "presupuesto_max"})

# Canonical refusal of the image domain guardrail (#327, SPEC-05 Req. 3). It is persisted verbatim instead of any
# model text, so an off-domain image turn leaves no precedent in the history that later turns could follow.
OUT_OF_DOMAIN_TEXT = (
    "Solo puedo ayudarte con compras en nuestra tienda deportiva: productos, pedidos y postventa. "
    "¿Qué te gustaría hacer?"
)

_MONEY_EVIDENCE_KEYS = frozenset({
    "amount", "coupon_discount", "descuento", "descuento_monto", "discount_amount",
    "line_total", "list_price", "monto", "offer_price", "price", "precio", "precio_lista",
    "precio_oferta", "precio_regular", "precio_total", "precio_unitario", "regular_price",
    "shipping_cost", "subtotal", "total", "unit_price",
})
_UNIT_PRICE_KEYS = frozenset({"precio", "price", "unit_price", "precio_unitario"})
_QUANTITY_KEYS = frozenset({"cantidad", "quantity"})
_PERCENT_EVIDENCE_KEYS = frozenset({
    "discount_percent", "discount_percentage", "percent", "percentage", "porcentaje",
    "porcentaje_descuento", "savings_pct",
})

_WHITESPACE = re.compile(r"\s+")
CONVERSATION_TITLE_FALLBACK = "Nueva conversación"

# SPEC-05 Req. 1 / RN-CNV-01: closed list of greetings and fillers removed from the start of the title.
# Longest phrases come first so "buenas tardes" wins over "buenas". The match must end at a word
# boundary, so "holanda" and "buscando" stay untouched.
_TITLE_FILLERS = (
    "buenos días",
    "buenos dias",
    "buenas tardes",
    "buenas noches",
    "me gustaría",
    "me gustaria",
    "qué tal",
    "que tal",
    "por favor",
    "hola",
    "buenas",
    "hey",
    "quiero",
    "quisiera",
    "busco",
    "necesito",
)
_TITLE_SEPARATORS = " \t,:;.!?…—–-"
# Edge punctuation only: square brackets stay so redaction placeholders like "[tarjeta oculta]" survive.
_TITLE_EDGE_PUNCTUATION = re.compile(r"^[\s.,;:!?¡¿…—–\-'\"«»]+|[\s.,;:!?¡¿…—–\-'\"«»]+$")


def _sin_muletilla_inicial(title: str) -> str:
    """Remove one leading greeting/filler when it ends at a word boundary."""
    folded = title.casefold()
    for filler in _TITLE_FILLERS:
        if not folded.startswith(filler):
            continue
        end = len(filler)
        if end < len(title) and (title[end].isalnum() or title[end] == "_"):
            continue
        return title[end:].lstrip(_TITLE_SEPARATORS)
    return title


class InvalidMessageError(ValueError):
    """Blank or too long customer message."""


def derive_title(text: str) -> str:
    """Title of a conversation derived from the customer's intention (SPEC-05 Req. 1, RN-CNV-01).

    Deterministic and LLM-free: it receives the text already redacted by `SensitiveDataFilter`
    (RN-CNV-14), drops leading greetings/fillers with their separators, trims edge punctuation,
    collapses whitespace, truncates to `TITLE_MAX_CHARS` and falls back to "Nueva conversación"
    when nothing useful remains.
    """
    title = _WHITESPACE.sub(" ", text).strip()
    while title:
        title = _TITLE_EDGE_PUNCTUATION.sub("", title).strip()
        stripped = _sin_muletilla_inicial(title)
        if stripped == title:
            break
        title = stripped
    if not title:
        return CONVERSATION_TITLE_FALLBACK
    return title[:TITLE_MAX_CHARS].rstrip()


class InterpretAndRespondUseCase:
    def __init__(
        self,
        conversations: ConversationRepositoryPort,
        messages: MessageRepositoryPort,
        uow: UnitOfWorkPort,
        llm: LLMProvider,
        tools: ToolExecutorPort,
        *,
        assistant_name: str,
        llm_timeout_seconds: float,
        sanitize_text: Callable[..., str] | None = None,
        output_validator: OutputValidator | None = None,
        degraded_mode: DegradedMode | None = None,
        attachments=None,
        domain_classifier: DomainClassifier | None = None,
        domain_classifier_timeout_seconds: float = 3.0,
    ):
        """`sanitize_text` redacts sensitive data (SPEC-05 Req. 9) before persistence or prompting.

        The production container supplies SensitiveDataFilter. The identity default keeps direct
        constructions explicit and convenient for tests and adapters that do not use the container.
        `domain_classifier_timeout_seconds` is the guardrail's own budget, independent of `llm_timeout_seconds`.
        """
        self._conversations = conversations
        self._messages = messages
        self._uow = uow
        self._llm = llm
        self._tools = tools
        self._assistant_name = assistant_name
        self._timeout = llm_timeout_seconds
        self._sanitize: Callable[..., str] = sanitize_text or (lambda text, **_kw: text)
        self._sanitize_accepts_otp = self._supports_otp_kwarg(self._sanitize)
        self._output_validator = output_validator or OutputValidator()
        self._degraded_mode = degraded_mode or DegradedMode()
        self._attachments = attachments
        self._domain_classifier = domain_classifier
        self._classifier_timeout = domain_classifier_timeout_seconds

    @staticmethod
    def _supports_otp_kwarg(fn: Callable[..., str]) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        return "otp_solicitado" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    def _sanitize_input(self, text: str, *, otp_solicitado: bool) -> str:
        if self._sanitize_accepts_otp:
            return self._sanitize(text, otp_solicitado=otp_solicitado)
        return self._sanitize(text)

    async def _is_otp_pending(self, conversation_id: uuid.UUID) -> bool:
        """Detect whether the conversation is awaiting a phone/MFA OTP (SPEC-05, ADR-0006)."""
        otp_forms = {"OTP_CELULAR", "OTP_MFA", "MFA", "VERIFICAR_CELULAR"}
        otp_states = {"OTP_PENDIENTE", "MFA_PENDIENTE", "ESPERA_OTP"}
        context: dict[str, Any] = {}
        try:
            raw_ctx = await self._conversations.get_context(conversation_id)
            if isinstance(raw_ctx, dict):
                context = raw_ctx
        except Exception as exc:
            logger.warning(
                "otp_pending_context_read_failed conversation_id=%s error=%s",
                conversation_id,
                type(exc).__name__,
            )
            context = {}

        if (
            context.get("otpPendiente")
            or context.get("mfaPendiente")
            or context.get("otp_solicitado")
            or str(context.get("estado") or "").upper() in otp_states
            or str(context.get("formularioPendiente") or "").upper() in otp_forms
        ):
            return True

        try:
            recent = await self._messages.list_dialogue(conversation_id, limit=4)
        except Exception as exc:
            logger.warning(
                "otp_pending_dialogue_read_failed conversation_id=%s error=%s",
                conversation_id,
                type(exc).__name__,
            )
            return False

        for msg in reversed(recent):
            if msg.role == MessageRole.ASSISTANT:
                raw_blocks = msg.blocks
                blocks = (
                    raw_blocks.get("blocks", ())
                    if isinstance(raw_blocks, dict)
                    else (raw_blocks or ())
                )
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    if str(block.get("tipo") or "").upper() != "FORMULARIO":
                        continue
                    form_name = (
                        block.get("formulario")
                        or (block.get("datos") or {}).get("formulario")
                        or (block.get("datos") or {}).get("tipo")
                    )
                    if str(form_name or "").upper() in otp_forms:
                        return True
                break
        return False

    async def send_message(
        self,
        caller: CallerIdentity | None,
        conversation_id: uuid.UUID,
        text: str,
        attachment_ids: list[uuid.UUID] | None = None,
    ) -> AsyncIterator[ConversationEvent]:
        """Raises ConversationNotFoundError or InvalidMessageError. Awaiting persists the customer message;
        iterating the returned stream produces the assistant turn."""
        text = (text or "").strip()
        attachment_ids = list(attachment_ids or [])
        if (not text and not attachment_ids) or len(text) > MAX_MESSAGE_CHARS:
            raise InvalidMessageError(
                f"message must have 1 to {MAX_MESSAGE_CHARS} characters or at least one image"
            )
        if caller is None:
            raise ConversationNotFoundError(conversation_id)
        conversation = await self._conversations.find_owned(conversation_id, caller)
        if conversation is None:
            raise ConversationNotFoundError(conversation_id)

        if attachment_ids and self._attachments is None:
            raise InvalidMessageError("attachments are not available")
        attachment_rows = (
            await self._attachments.validate_for_message(caller, conversation_id, attachment_ids)
            if attachment_ids
            else []
        )
        otp_pending = await self._is_otp_pending(conversation_id) if text else False
        clean = self._sanitize_input(text, otp_solicitado=otp_pending) if text else ""
        try:
            customer_message = await self._messages.add(conversation_id, MessageRole.CUSTOMER, clean)
            if attachment_rows:
                await self._attachments.link(attachment_rows, customer_message.id)
            if conversation.title is None:  # first customer message of the conversation
                await self._conversations.assign_title_if_missing(
                    conversation_id, derive_title(clean or "Imagen adjunta")
                )
            await self._conversations.touch(conversation_id)
            await self._uow.commit()
        except Exception:
            await self._uow.rollback()
            raise
        return self._run_turn(caller, conversation, customer_message, has_images=bool(attachment_ids))

    async def _run_turn(
        self,
        caller: CallerIdentity,
        conversation: Conversation,
        customer_message: Message,
        *,
        has_images: bool = False,
    ) -> AsyncIterator[ConversationEvent]:
        started = time.monotonic()
        turn = _Turn()
        correlation_token = correlation_id_var.set(str(uuid.uuid4()))
        try:
            yield MessageAcceptedEvent(customer_message)
            async for event in self._loop(
                caller, conversation, turn, started, customer_message.text, has_images
            ):
                yield event
        except (GeneratorExit, asyncio.CancelledError):
            # Consumer gone (WebSocket closed) or task cancelled: leave the unit of work in a defined state.
            # Tool rows record real side effects, so they are kept; with nothing executed there is nothing to keep.
            if turn.tool_names:
                await self._uow.commit()
            else:
                await self._uow.rollback()
            raise
        finally:
            correlation_id_var.reset(correlation_token)

    async def _loop(
        self,
        caller: CallerIdentity,
        conversation: Conversation,
        turn: "_Turn",
        started: float,
        customer_text: str,
        has_images: bool = False,
    ) -> AsyncIterator[ConversationEvent]:
        try:
            dialogue = await self._messages.list_dialogue(conversation.id, limit=CONTEXT_MESSAGES)
            images = (
                await self._attachments.context_images(dialogue)
                if self._attachments is not None
                else {}
            )
            vision = bool(getattr(self._llm, "supports_vision", False))
            if images and not vision:
                # The model has no vision: process the text only (SPEC-23 Req. 8).
                images = {}
            if (has_images or any(images.values())) and not images and not customer_text.strip():
                reply, fallback_blocks, _ = self._degraded_reply(
                    "image_unavailable", self._degraded_mode, customer_text,
                    available_tools={tool.name for tool in self._tools.definitions()},
                )
                yield DegradedEvent("image_unavailable")
                final = await self._persist_reply(conversation.id, reply, fallback_blocks, turn, started)
                if final.message.text:
                    yield TokenEvent(final.message.text)
                for block in fallback_blocks:
                    yield BlockEvent(block)
                yield FinalEvent(final.message)
                return
            if images and await self._is_off_domain(conversation.id, customer_text, dialogue, images):
                reply, refusal_blocks = self._out_of_domain_reply(
                    {tool.name for tool in self._tools.definitions()}
                )
                final = await self._persist_reply(conversation.id, reply, refusal_blocks, turn, started)
                logger.info("conversation %s turn refused: off-domain image guardrail", conversation.id)
                yield TokenEvent(final.message.text)
                for block in refusal_blocks:
                    yield BlockEvent(block)
                yield FinalEvent(final.message)
                return
            memory = await self._conversations.get_context(conversation.id)
            normalized = fold(customer_text).strip(" .!,;¿?¡")
            forced = None
            if memory.get("crossSellPending") and normalized not in {"no gracias", "no, gracias", "no"}:
                memory["crossSellPending"] = False
                await self._conversations.save_context(conversation.id, memory)
            if not has_images and is_generic_purchase_intent(customer_text):
                category_actions = actions(*(
                    {
                        "id": QuickActionId.BUSCAR_POR_CATEGORIA.value,
                        "etiqueta": category.capitalize(),
                        "payload": {"categoria": category},
                    }
                    for category in _SUGGESTED_CATEGORIES
                ))
                # Existing quick-action clients read the top-level list.
                category_actions["acciones"] = category_actions["datos"]["acciones"]
                final = await self._persist_reply(
                    conversation.id, _PURCHASE_CLARIFICATION, [category_actions], turn, started
                )
                yield TokenEvent(final.message.text)
                yield BlockEvent(category_actions)
                yield FinalEvent(final.message)
                return
            context = self._build_context(conversation, dialogue, images)
            turn.authorize_history(dialogue)
            turn.set_customer_text(customer_text)
            tool_definitions = self._tools.definitions()
            execution = ToolExecutionContext(
                conversation_id=conversation.id,
                customer_id=caller.customer_id,
                anonymous_sid=caller.anonymous_sid,
                access_token=caller.access_token,
            )
            if memory.get("crossSellLastProduct") and normalized in {
                "quiero complementos", "ver complementos", "muestrame complementos", "complementos"}:
                forced = ("recomendar_productos", {"actividad": "complementos", "omitirPreguntas": True})
            if memory.get("crossSellPending") and normalized in {"no gracias", "no, gracias", "no"}:
                forced = ("silenciar_complementos", {})
            elif memory.get("recommendationPending") and normalized in {
                "no se", "no se, muestrame algo", "muestrame algo", "sin preguntas", "no gracias", "no, gracias"}:
                forced = ("recomendar_productos", {**memory.get("recommendationProfile", {}), "omitirPreguntas": True})
            if forced and forced[0] in {tool.name for tool in tool_definitions}:
                result = await self._execute_tool(ToolCall(id=str(uuid.uuid4()), name=forced[0], arguments=forced[1]),
                                                  execution, turn, conversation.id)
                reply = str(result.data.get("texto", ""))
                for item in result.blocks:
                    yield BlockEvent(dict(item))
                final = await self._persist_reply(
                    conversation.id, reply, [dict(item) for item in result.blocks], turn, started
                )
                if final.message.text:
                    yield TokenEvent(final.message.text)
                yield FinalEvent(final.message)
                return
            degraded: DegradedReason | None = None
            try:
                for iteration in range(MAX_ITERATIONS):
                    iteration_text: list[str] = []
                    calls: list[ToolCall] = []
                    async for event in self._stream_llm(context, tool_definitions):
                        if isinstance(event, TextDelta):
                            iteration_text.append(event.text)
                        elif isinstance(event, ToolCallRequested):
                            calls.append(event.call)
                        elif isinstance(event, Completed) and event.usage is not None:
                            turn.input_tokens += event.usage.prompt_tokens
                            turn.output_tokens += event.usage.completion_tokens
                    turn.add_text(iteration_text)

                    if not calls:
                        if not "".join(turn.text_parts).strip():
                            degraded = "unavailable"  # the model answered nothing usable
                        break
                    if iteration == MAX_ITERATIONS - 1:
                        degraded = "iteration_limit"  # requested tools are not executed: no iteration left
                        break

                    context.append(
                        LLMMessage(
                            role=LLMRole.ASSISTANT,
                            content=(TextPart("".join(iteration_text)),) if iteration_text else (),
                            tool_calls=tuple(calls),
                        )
                    )
                    for call in calls:
                        result = await self._execute_tool(call, execution, turn, conversation.id)
                        context.append(
                            LLMMessage(
                                role=LLMRole.TOOL,
                                content=(TextPart(_wrap_tool_data(_serialize(result))),),
                                tool_call_id=call.id,
                            )
                        )
                        for tool_block in result.blocks:
                            block = dict(tool_block)
                            if not turn.add_block(block):
                                continue  # same product already on screen this turn
                            if block.get("tipo") != "CARRITO":
                                yield BlockEvent(block)  # carts stream once, after the last tool ran
                    if turn.validation_failures > MAX_VALIDATION_FAILURES:
                        degraded = "invalid_arguments"
                        break
            except LLMTimeoutError:
                degraded = "timeout"
            except LLMError:
                degraded = "unavailable"

            final_cart = next((b for b in reversed(turn.blocks) if b.get("tipo") == "CARRITO"), None)
            if final_cart is not None:
                yield BlockEvent(final_cart)

            if degraded is not None:
                reply, fallback_blocks, search_query = self._degraded_reply(
                    degraded, self._degraded_mode, customer_text,
                    available_tools={tool.name for tool in tool_definitions},
                )
                logger.warning("conversation %s turn degraded: %s", conversation.id, degraded)
                yield DegradedEvent(degraded)
                if search_query is not None:
                    search_call = ToolCall(
                        id=f"degraded-{uuid.uuid4()}",
                        name="buscar_productos",
                        arguments={"q": search_query},
                    )
                    search_result = await self._execute_tool(
                        search_call, execution, turn, conversation.id,
                    )
                    if search_result.code == "OK":
                        for search_block in search_result.blocks:
                            block = dict(search_block)
                            if not turn.add_block(block):
                                continue  # same product already on screen this turn
                            yield BlockEvent(block)
                    else:
                        reply = self._degraded_mode.responder("").texto
                # Persist the validated text before publishing it, including on degraded turns.
                blocks = [*turn.blocks, *fallback_blocks]
                final = await self._persist_reply(conversation.id, reply, blocks, turn, started)
                if final.message.text:
                    yield TokenEvent(final.message.text)
                for block in fallback_blocks:
                    yield BlockEvent(block)
            else:
                reply = "".join(turn.text_parts)
                final = await self._persist_reply(
                    conversation.id, reply, turn.blocks, turn, started
                )
                if final.message.text:
                    yield TokenEvent(final.message.text)
        except Exception:
            await self._uow.rollback()
            raise
        logger.info(
            "conversation %s turn done: tools=%s in=%s out=%s latency_ms=%s",
            conversation.id,
            turn.tool_names,
            turn.input_tokens,
            turn.output_tokens,
            final.latency_ms,
        )
        yield FinalEvent(final.message)

    async def _is_off_domain(
        self,
        conversation_id: uuid.UUID,
        customer_text: str,
        dialogue: Sequence[Message],
        images: Mapping[uuid.UUID, Sequence[ImagePart]],
    ) -> bool:
        """Domain guardrail for turns whose context carries images (#327).

        Judges the current customer text with the most recent images the model would see, capped at
        `MAX_GUARDRAIL_IMAGES` per turn (SPEC-23). The classifier has its own budget
        (`DOMAIN_CLASSIFIER_TIMEOUT_SECONDS`), so it never spends the main turn's `llm_timeout_seconds`.
        Fails open: a classifier error, timeout or unusable output logs a warning and lets the normal turn
        (hardened prompt) run.
        """
        if self._domain_classifier is None:
            return False
        ordered = [part for message in dialogue for part in images.get(message.id, ())]
        if not ordered:
            return False
        try:
            verdict = await asyncio.wait_for(
                self._domain_classifier.classify(customer_text, ordered[-MAX_GUARDRAIL_IMAGES:]),
                self._classifier_timeout,
            )
        except Exception as exc:  # fail open, never surface a classifier failure to the customer
            logger.warning(
                "domain_classifier_failed conversation_id=%s error=%s", conversation_id, type(exc).__name__
            )
            return False
        if not verdict.in_domain:
            logger.info(
                "domain_classifier_off_domain conversation_id=%s category=%s", conversation_id, verdict.category
            )
        return not verdict.in_domain

    @staticmethod
    def _out_of_domain_reply(available_tools: set[str]) -> tuple[str, list[dict[str, Any]]]:
        """Canonical refusal plus the quick actions whose tools are available (same filter as the degraded menu)."""
        actions = [
            {"id": action_id, "etiqueta": label}
            for action_id, label in QUICK_ACTIONS
            if QUICK_ACTION_TO_TOOL.get(action_id) in available_tools
        ]
        if not actions:
            return OUT_OF_DOMAIN_TEXT, []
        return OUT_OF_DOMAIN_TEXT, [
            {"id": str(uuid.uuid4()), "tipo": "ACCIONES_RAPIDAS", "acciones": actions}
        ]

    def _build_context(
        self,
        conversation: Conversation,
        dialogue: Sequence[Message],
        images: dict[uuid.UUID, list] | None = None,
    ) -> list[LLMMessage]:
        images = images or {}
        first_reply = not any(m.role is MessageRole.ASSISTANT for m in dialogue)
        system = build_system_prompt(self._assistant_name, first_reply=first_reply)
        if conversation.summary:
            system += "\n" + build_summary_message(conversation.summary)
        context = [LLMMessage(role=LLMRole.SYSTEM, content=(TextPart(system),))]
        for message in dialogue:
            if not message.text and not images.get(message.id):
                continue
            role = LLMRole.USER if message.role is MessageRole.CUSTOMER else LLMRole.ASSISTANT
            parts: list = []
            if message.text:
                parts.append(TextPart(message.text))
            if role is LLMRole.USER:
                parts.extend(images.get(message.id, []))
            context.append(LLMMessage(role=role, content=tuple(parts)))
        return context

    async def _stream_llm(
        self, messages: Sequence[LLMMessage], tools: Sequence[ToolDefinition]
    ) -> AsyncIterator[LLMEvent]:
        """One provider call under a strict deadline. Only time spent waiting on the provider counts,
        not the time the consumer takes between events."""
        remaining = self._timeout
        iterator = self._llm.stream(messages, tools).__aiter__()
        try:
            while True:
                if remaining <= 0:
                    raise LLMTimeoutError("LLM call exceeded the configured deadline")
                waited_from = time.monotonic()
                try:
                    event = await asyncio.wait_for(iterator.__anext__(), remaining)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    raise LLMTimeoutError("LLM call exceeded the configured deadline") from None
                remaining -= time.monotonic() - waited_from
                yield event
        finally:
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()

    async def _execute_tool(
        self, call: ToolCall, execution: ToolExecutionContext, turn: "_Turn", conversation_id: uuid.UUID
    ) -> ToolResult:
        try:
            result = await self._tools.execute(call.name, call.arguments, execution)
        except Exception:
            # Unexpected tool failure: the model hears a generic error; details stay in the log.
            logger.exception("tool %s failed in conversation %s", call.name, conversation_id)
            result = ToolResult(code="ERROR_INTERNO", is_error=True)
        if result.code == "OK":
            turn.authorize_result(result)
            turn.authorize_filter_arguments(call.arguments)
        if result.code == INVALID_ARGUMENTS:
            turn.validation_failures += 1
        turn.tool_names.append(call.name)
        if call.name == "recomendar_productos":
            turn.recommendation_text = str(result.data.get("texto") or "No pude consultar recomendaciones en este momento.")
        await self._messages.add(
            conversation_id,
            MessageRole.TOOL,
            _serialize(result),
            tool_name=call.name,
            arguments=dict(call.arguments),
            result_code=result.code,
        )
        return result

    @staticmethod
    def _degraded_reply(
        reason: DegradedReason, degraded_mode: DegradedMode | None = None,
        customer_text: str = "", *, available_tools: set[str] | None = None,
    ) -> tuple[str, list[dict[str, Any]], str | None]:
        if reason == "invalid_arguments":
            return INVALID_ARGUMENTS_TEXT, [], None
        actions: tuple[tuple[str, str], ...]
        if reason == "image_unavailable":
            text = IMAGE_DEGRADED_TEXT
            actions = tuple(QUICK_ACTIONS)
            search_query = None
        elif reason == "iteration_limit":
            text = ITERATION_LIMIT_TEXT
            actions = tuple(QUICK_ACTIONS)
            search_query = None
        else:
            mode = degraded_mode or DegradedMode()
            response = mode.responder(customer_text)
            search_query = response.consulta if (
                response.herramienta == "buscar_productos"
                and "buscar_productos" in (available_tools or set())
            ) else None
            if search_query is None:
                response = mode.responder("")
            text = response.texto
            actions = tuple((action.tipo, action.etiqueta) for action in response.acciones)
        if available_tools is not None:
            actions = tuple(
                (action_id, label)
                for action_id, label in actions
                if QUICK_ACTION_TO_TOOL.get(action_id) in available_tools
            )
        if not actions:
            if reason == "image_unavailable":
                return IMAGE_DEGRADED_TEXT, [], search_query
            return DEGRADED_NO_ACTIONS_TEXT, [], search_query
        block = {
            "id": str(uuid.uuid4()),
            "tipo": "ACCIONES_RAPIDAS",
            "acciones": [{"id": action_id, "etiqueta": label} for action_id, label in actions],
        }
        return text, [block], search_query

    async def _persist_reply(
        self, conversation_id: uuid.UUID, text: str, blocks: list[dict[str, Any]], turn: "_Turn", started: float
    ) -> "_Persisted":
        # The final stored reply is authoritative over streamed token fragments. Only successful
        # tool results can authorize commercial amounts; values from the LLM are never evidence.
        # Customer budgets travel apart: they are quotable only as a filter echo.
        text = self._output_validator.validar(
            text,
            montos=turn.authorized_amounts,
            porcentajes=turn.authorized_percentages,
            montos_filtro=turn.customer_filter_amounts,
        ).texto
        recommendation_rows = [row for item in blocks if item.get("tipo") == "CARRUSEL_PRODUCTOS"
                               and item.get("datos", {}).get("variant") == "recomendacion"
                               for row in item["datos"].get("productos", [])]
        if turn.recommendation_text is not None:
            text = turn.recommendation_text
        if recommendation_rows:
            text = self._output_validator.validar_recomendaciones(text, productos=recommendation_rows).texto
        latency_ms = int((time.monotonic() - started) * 1000)
        message = await self._messages.add(
            conversation_id,
            MessageRole.ASSISTANT,
            text,
            blocks={"blocks": blocks} if blocks else None,
            input_tokens=turn.input_tokens or None,
            output_tokens=turn.output_tokens or None,
            latency_ms=latency_ms,
        )
        await self._conversations.touch(conversation_id)
        await self._uow.commit()
        return _Persisted(message, latency_ms)


_PRODUCT_BLOCKS = frozenset({"DETALLE_PRODUCTO", "CARRUSEL_PRODUCTOS"})


def _product_key(block: dict[str, Any]) -> frozenset[str] | None:
    """Identity of the products a block shows, or None when it carries no product ids."""
    datos = block.get("datos")
    if not isinstance(datos, dict):
        return None
    if block.get("tipo") == "DETALLE_PRODUCTO":
        items = [datos.get("producto")]
    else:
        listed = datos.get("productos")
        items = listed if isinstance(listed, list) else []
    ids = {str(i["product_id"]) for i in items if isinstance(i, dict) and i.get("product_id")}
    return frozenset(ids) if ids else None


class _Turn:
    """Mutable bookkeeping of one assistant turn."""

    def __init__(self) -> None:
        self.recommendation_text: str | None = None
        self.text_parts: list[str] = []
        self.blocks: list[dict[str, Any]] = []
        self.tool_names: list[str] = []
        self.validation_failures = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.authorized_amounts: set[Decimal] = set()
        self.authorized_percentages: set[Decimal] = set()
        self.customer_numbers: set[Decimal] = set()
        # Customer budgets a tool actually applied as a filter. Never merged into
        # `authorized_amounts`: the validator only quotes them inside a filter phrase.
        self.customer_filter_amounts: set[Decimal] = set()

    def set_customer_text(self, text: str) -> None:
        """Numbers the customer wrote in the current message; scoped to this turn."""
        self.customer_numbers = extract_numbers(text)

    def authorize_filter_arguments(self, arguments: Mapping[str, Any]) -> None:
        """A price filter of a successful tool call is quotable only as a filter echo.

        Double check (RN-CNV-12): the argument comes from the model, so it is evidence only
        when the same number appears in the customer's current message. Even then it stays
        out of `authorized_amounts`: a budget is not a product price (SPEC-05 Req. 7).
        """
        for key, value in arguments.items():
            if re.sub(r"(?<!^)(?=[A-Z])", "_", str(key)).casefold() not in _PRICE_FILTER_KEYS:
                continue
            number = _as_decimal(value)
            if number is not None and number in self.customer_numbers:
                self.customer_filter_amounts.add(number)

    def add_text(self, parts: list[str]) -> None:
        """Append one iteration's text; a space keeps sentences of different iterations apart."""
        if not parts or not "".join(parts).strip():
            return
        if self.text_parts and self.text_parts[-1] and not self.text_parts[-1][-1:].isspace():
            self.text_parts.append(" ")
        self.text_parts.extend(parts)

    def add_block(self, block: dict[str, Any]) -> bool:
        """Add a block unless it repeats one already in the turn; returns whether it was added.

        One CARRITO per turn (the latest snapshot replaces earlier ones), one DETALLE_PRODUCTO per
        product_id and one CARRUSEL_PRODUCTOS per product id set.
        """
        kind = block.get("tipo")
        if kind == "CARRITO":
            self.blocks[:] = [b for b in self.blocks if b.get("tipo") != "CARRITO"]
        elif kind in _PRODUCT_BLOCKS:
            key = _product_key(block)
            if key is not None and any(
                b.get("tipo") == kind and _product_key(b) == key for b in self.blocks
            ):
                return False
        self.blocks.append(block)
        return True

    def authorize_commercial_values(self, payload: Any) -> None:
        """Collect only allowlisted numeric evidence from successful tool data."""
        self._collect_values(payload)

    def authorize_result(self, result: ToolResult) -> None:
        """Tool data and the UI blocks it produced are both server-side evidence.

        The tool adapter strips blocks from `data` before the model sees them, so prices that
        only travel in blocks (carousel, detail, cart) must be collected from `result.blocks`.
        """
        self._collect_values(result.data)
        self._collect_values(list(result.blocks))

    def authorize_history(self, dialogue: Sequence[Message]) -> None:
        """Amounts already shown to the customer in the recent dialogue stay quotable.

        Bounded by the dialogue window the caller loaded. Blocks come from tools and assistant
        text was already validated when it was persisted.
        """
        for message in dialogue:
            if message.role is not MessageRole.ASSISTANT:
                continue
            self._collect_values(message.blocks)
            self.authorized_amounts.update(extract_pen_amounts(message.text or ""))

    def _collect_values(self, value: Any, *, currency: str | None = None) -> None:
        if isinstance(value, Mapping):
            current_currency = str(value.get("currency", currency or "PEN")).upper()
            self._authorize_line_total(value, current_currency)
            for key, child in value.items():
                normalized_key = re.sub(r"(?<!^)(?=[A-Z])", "_", str(key)).casefold()
                if normalized_key == "texto" and isinstance(child, str):
                    # Server-authored copy such as "Nike Revolution 7: S/ 279.90".
                    self.authorized_amounts.update(extract_pen_amounts(child))
                elif normalized_key in _MONEY_EVIDENCE_KEYS and current_currency in {"PEN", "S/"}:
                    number = _as_decimal(child)
                    if number is not None:
                        self.authorized_amounts.add(number)
                elif normalized_key in _PERCENT_EVIDENCE_KEYS:
                    number = _as_decimal(child)
                    if number is not None:
                        self.authorized_percentages.add(number)
                self._collect_values(child, currency=current_currency)
        elif isinstance(value, (list, tuple)):
            for child in value:
                self._collect_values(child, currency=currency)


    def _authorize_line_total(self, line: Mapping[str, Any], currency: str) -> None:
        """A cart line quoted as unit price x quantity is derived from tool data."""
        if currency not in {"PEN", "S/"}:
            return
        quantity = next((line[k] for k in line if str(k).casefold() in _QUANTITY_KEYS), None)
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            return
        for key, child in line.items():
            if re.sub(r"(?<!^)(?=[A-Z])", "_", str(key)).casefold() in _UNIT_PRICE_KEYS:
                unit = _as_decimal(child)
                if unit is not None:
                    self.authorized_amounts.add(unit * quantity)


class _Persisted:
    def __init__(self, message: Message, latency_ms: int):
        self.message = message
        self.latency_ms = latency_ms


def _as_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number >= 0 else None


def _serialize(result: ToolResult) -> str:
    payload: dict[str, Any] = {"code": result.code, "data": dict(result.data)}
    if result.is_error:
        payload["error"] = True
    return json.dumps(payload, ensure_ascii=False, default=str)


def _wrap_tool_data(payload: str) -> str:
    """Delimit a tool result as data (SPEC-05 Req. 9) and keep it from closing the delimiter itself."""
    payload = payload.replace(TOOL_DATA_CLOSE, "").replace(TOOL_DATA_OPEN, "")
    if len(payload) > TOOL_RESULT_MAX_CHARS:
        payload = payload[:TOOL_RESULT_MAX_CHARS] + "...[truncado]"
    return f"{TOOL_DATA_OPEN}{payload}{TOOL_DATA_CLOSE}"
