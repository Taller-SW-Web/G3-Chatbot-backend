"""ToolExecutorPort over the ToolRegistry of the tools module (SPEC-05 Req. 3 and 6).

The registry speaks Spanish and carries UI blocks inside `data["bloques"]`; the port is
provider-neutral and carries blocks next to the data. This adapter translates between both and
leaves handler exceptions untouched: the agent loop maps them to ERROR_INTERNO.
"""
import uuid
from collections.abc import Mapping
from typing import Any

from src.modules.mod_chat.ports.llm_provider_port import ToolDefinition
from src.modules.mod_chat.ports.tool_executor_port import ToolExecutionContext, ToolResult
from src.shared.application.tools.tool_registry import ExecutionContext, ToolRegistry

_CONFIRMATION_REQUIRED = "REQUIERE_CONFIRMACION"
# Codes the registry returns on its own, before any handler runs. They are fed back to the model as errors.
_REGISTRY_REJECTIONS = frozenset(
    {"HERRAMIENTA_DESCONOCIDA", "ARGUMENTOS_INVALIDOS", "REQUIERE_SESION", _CONFIRMATION_REQUIRED}
)
_BLOCKS_KEY = "bloques"
_PRODUCT_DETAIL_BLOCK = "DETALLE_PRODUCTO"
# Generous next to the 90-char card cut: the sentence that answers "what is this for" can be the last
# one in the description, and TOOL_RESULT_MAX_CHARS (6000) still bounds the whole tool result.
_FACT_MAX_CHARS = 600

# Tools that need an explicit on-screen click. Confirm re-sends the action with
# `confirmado: true`; only that UI path (never the LLM) may execute it.
_CONFIRMATION_PROMPTS: dict[str, dict[str, Any]] = {
    "vaciar_carrito": {
        "pregunta": "¿Seguro que quieres vaciar tu carrito?",
        "confirmar": {"id": "VACIAR_CARRITO", "etiqueta": "Sí, vaciar", "payload": {"confirmado": True}},
        "cancelar": {"id": "VER_CARRITO", "etiqueta": "Cancelar", "payload": {}},
    },
}


class RegistryToolAdapter:
    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry

    def definitions(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(name=tool["nombre"], description=tool["descripcion"], parameters=tool["parametros"])
            for tool in self._registry.catalogo()
        ]

    async def execute(
        self, name: str, arguments: Mapping[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        result = await self._registry.ejecutar(name, arguments, _to_registry_context(context))
        if result.code == _CONFIRMATION_REQUIRED:
            prompt = _confirmation_prompt(result.data)
            if prompt is not None:
                return prompt
        data = dict(result.data)
        raw_blocks = data.pop(_BLOCKS_KEY, ())  # UI payloads never reach the model
        blocks = tuple(_with_id(b) for b in raw_blocks if isinstance(b, Mapping)) if isinstance(raw_blocks, list) else ()
        facts = _product_facts(blocks)
        if facts is not None and "producto" not in data:
            data["producto"] = facts  # name and description only; prices stay in `texto`
        if result.code == "REQUIERE_SESION" and not blocks:
            # SPEC-03 Req. 3 / SPEC-05 Req. 6: show the login form and keep the
            # pending action so the UI can resume after authentication.
            block: dict[str, Any] = {
                "id": str(uuid.uuid4()), "tipo": "FORMULARIO", "formulario": "LOGIN",
            }
            pending = data.get("accionPendiente")
            if pending:
                block["datos"] = {"accionPendiente": pending}
            blocks = (block,)
        return ToolResult(
            code=result.code, data=data, is_error=result.code in _REGISTRY_REJECTIONS, blocks=blocks
        )


def _product_facts(blocks: tuple[dict[str, Any], ...]) -> dict[str, str] | None:
    """Compact, price-free product facts for the model from the first detail block (RN-CNV-12).

    The block itself never reaches the model, so without this the description that proves what a
    product is for would be invisible to it. The detail block carries the full `description`
    (`_detail_extras`); `short_description` is the 90-char card cut and falls back to the product
    name, so it is only used when it adds information. Only trimmed strings are exposed.
    """
    for block in blocks:
        if block.get("tipo") != _PRODUCT_DETAIL_BLOCK:
            continue
        datos = block.get("datos")
        product = datos.get("producto") if isinstance(datos, Mapping) else None
        if not isinstance(product, Mapping):
            continue
        name = _fact(product.get("name"))
        description = _fact(product.get("description"))
        if description is None:
            card_cut = _fact(product.get("short_description"))
            description = card_cut if card_cut and card_cut != name else None
        facts = {key: value for key, value in (("nombre", name), ("descripcion", description)) if value}
        return facts or None
    return None


def _fact(value: Any) -> str | None:
    """One trimmed, bounded string, or None when the block has nothing usable."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:_FACT_MAX_CHARS]


def _confirmation_prompt(data: Mapping[str, Any]) -> ToolResult | None:
    """Turn a pending confirmation into buttons the customer can click."""
    pending = data.get("accionPendiente")
    tool = pending.get("herramienta") if isinstance(pending, Mapping) else None
    prompt = _CONFIRMATION_PROMPTS.get(tool) if isinstance(tool, str) else None
    if prompt is None:
        return None
    actions = [dict(prompt["confirmar"]), dict(prompt["cancelar"])]
    block = {
        "id": str(uuid.uuid4()),
        "tipo": "ACCIONES_RAPIDAS",
        "pregunta": prompt["pregunta"],
        "acciones": actions,
        "datos": {"pregunta": prompt["pregunta"], "acciones": actions},
    }
    return ToolResult(
        code=_CONFIRMATION_REQUIRED,
        data={"texto": "Se mostró al cliente la confirmación con botones en pantalla. "
                       "No ejecutes la acción ni la pidas de nuevo; espera su respuesta."},
        is_error=False,
        blocks=(block,),
    )


def _with_id(block: Mapping[str, Any]) -> dict[str, Any]:
    """Every block the client renders needs an id; handlers may omit it, so one is assigned here."""
    return {"id": str(uuid.uuid4()), **block} if not block.get("id") else dict(block)


def _to_registry_context(context: ToolExecutionContext) -> ExecutionContext:
    return ExecutionContext(
        conversacion_id=str(context.conversation_id),
        cliente_id=str(context.customer_id) if context.customer_id is not None else None,
        chat_sid=context.anonymous_sid,
        access_token=context.access_token,
    )
