"""Dispatch UI actions through the same ToolRegistry handlers as LLM calls (SPEC-05 Req. 8)."""

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from src.modules.mod_chat.application.tools.action_dispatcher import ActionDispatcher
from src.modules.mod_chat.ports.chatbot_service_port import ConversationNotFoundError
from src.shared.application.ports.conversation_repository_port import ConversationRepositoryPort
from src.shared.application.ports.message_repository_port import MessageRepositoryPort
from src.shared.application.tools.tool_registry import ExecutionContext
from src.shared.application.unit_of_work_port import UnitOfWorkPort
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.domain.entities.message import Message, MessageRole
from src.shared.domain.request_context import correlation_id_var


@dataclass(frozen=True, slots=True)
class DirectActionResult:
    code: str
    message: Message
    text: str
    blocks: tuple[dict[str, Any], ...]
    data: dict[str, Any]


class DispatchDirectActionUseCase:
    def __init__(
        self,
        conversations: ConversationRepositoryPort,
        messages: MessageRepositoryPort,
        uow: UnitOfWorkPort,
        dispatcher: ActionDispatcher,
        *,
        sanitize_text=lambda text: text,
    ) -> None:
        self._conversations = conversations
        self._messages = messages
        self._uow = uow
        self._dispatcher = dispatcher
        self._sanitize = sanitize_text

    @staticmethod
    def _split_confirmation(action: Mapping[str, Any]) -> tuple[Mapping[str, Any], bool]:
        """A click on a confirmation button sends `confirmado: true`: it is the explicit human
        confirmation. The flag is consumed here and never reaches the tool arguments; the LLM
        path never goes through this method."""
        payload = action.get("payload") if isinstance(action, Mapping) else None
        if not isinstance(payload, Mapping) or payload.get("confirmado") is not True:
            return action, False
        rest = {key: value for key, value in payload.items() if key != "confirmado"}
        return {**action, "payload": rest}, True

    async def execute(
        self,
        caller: CallerIdentity | None,
        conversation_id: uuid.UUID,
        action: Mapping[str, Any],
    ) -> DirectActionResult:
        if caller is None:
            raise ConversationNotFoundError()
        conversation = await self._conversations.find_owned(conversation_id, caller)
        if conversation is None:
            raise ConversationNotFoundError()

        context = ExecutionContext(
            conversacion_id=str(conversation_id),
            cliente_id=str(caller.customer_id) if caller.customer_id is not None else None,
            chat_sid=caller.anonymous_sid,
            access_token=caller.access_token,
        )
        correlation_token = correlation_id_var.set(str(uuid.uuid4()))
        try:
            dispatched, confirmed = self._split_confirmation(action)
            result = await self._dispatcher.despachar(
                dispatched, context, confirmacion_ui=confirmed,
            )
            raw_data = dict(result.data)
            raw_blocks = raw_data.pop("bloques", ())
            text = self._sanitize(str(raw_data.pop("texto", "")))
            blocks = tuple(
                json.loads(self._sanitize(json.dumps(dict(block), ensure_ascii=False, default=str)))
                for block in raw_blocks if isinstance(block, Mapping)
            ) if isinstance(raw_blocks, list) else ()
            if result.code != "OK" and not blocks:
                blocks = ({
                    "id": str(uuid.uuid4()),
                    "tipo": "ERROR",
                    "code": result.code,
                    "mensaje": text or "No se pudo completar la acción.",
                },)
            safe_data = json.loads(self._sanitize(json.dumps(raw_data, ensure_ascii=False, default=str)))

            action_type = str(action.get("tipo", "accion"))
            audit_text = self._sanitize(json.dumps(
                {"tipo": action_type, "payload": action.get("payload", {})},
                ensure_ascii=False,
                default=str,
            ))
            await self._messages.add(
                conversation_id,
                MessageRole.TOOL,
                audit_text,
                tool_name=action_type,
                result_code=result.code,
            )
            # A card detail is a read opened by the client: the action and its text stay
            # in history (RN-CNV-13), but the DETALLE_PRODUCTO block is not persisted so
            # the chat does not paint a second ficha behind the modal (#294). The REST
            # response still returns the block for the client that requested it.
            persist_blocks = None if action_type == "VER_DETALLE_PRODUCTO" else (
                {"blocks": list(blocks)} if blocks else None
            )
            assistant_message = await self._messages.add(
                conversation_id,
                MessageRole.ASSISTANT,
                text,
                blocks=persist_blocks,
            )
            await self._conversations.touch(conversation_id)
            await self._uow.commit()
            return DirectActionResult(result.code, assistant_message, text, blocks, safe_data)
        except BaseException:
            await self._uow.rollback()
            raise
        finally:
            correlation_id_var.reset(correlation_token)
