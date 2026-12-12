"""Checkout and payment endpoints (SPEC-14, contratos-integracion.md §2.5)."""
import inspect
from typing import Any, Callable, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response, status
from pydantic import BaseModel, ConfigDict

from src.modules.mod_checkout import MODULE_ID
from src.modules.mod_checkout.application.manage_checkout_use_case import (
    CheckoutError,
    CreateCheckoutInput,
    ManageCheckoutUseCase,
    ProcessPaymentInput,
)
from src.shared.application.dto.commerce_contracts_dto import CreateCheckoutRequest
from src.shared.domain.caller_identity import CallerIdentity
from src.shared.infrastructure.http.dependencies.auth_guard import require_customer
from src.shared.infrastructure.http.dependencies.jwt_validator import get_bearer_token
from src.shared.infrastructure.http.openapi import idempotency_key_required, problem_responses
from src.shared.infrastructure.http.problem import ProblemError


async def _safe_call(obj: Any, method_name: str, *args: Any, **kwargs: Any) -> Any:
    if obj is None:
        return None
    method = getattr(obj, method_name, None)
    if not callable(method):
        return None
    res = method(*args, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


class ProcessPaymentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    numeroTarjeta: str
    titular: str
    vencimiento: str
    cvv: str


PaymentInProgress = Literal["PAGO_EN_PROCESO"]


class ProcessPaymentResponse(BaseModel):
    """`POST /checkout/{id}/pago` 200 body. `estado` is `PAGO_EN_PROCESO` for an approved payment
    (the order is confirmed later by the outbox, never here); `nuevoEstado`, `motivo`,
    `reembolso` and `correoEnmascarado` stay null on this endpoint."""

    id: str
    checkoutId: str
    orderId: str | None = None
    resultado: str
    marca: str | None = None
    ultimos4: str | None = None
    monto: float
    idTransaccion: str | None = None
    estado: PaymentInProgress | None = None
    nuevoEstado: str | None = None
    motivo: str | None = None
    reembolso: str | None = None
    correoEnmascarado: str | None = None
    mensaje: str | None = None


class LastDocumentResponse(BaseModel):
    """`GET /checkout/ultimo-documento` 200 body: full document of the owner's last completed purchase."""

    tipo: str
    numero: str


_NO_STORE = "no-store"

_RESULT_LABELS = {"APPROVED": "APROBADO", "REJECTED": "RECHAZADO", "ERROR": "ERROR"}

# Approved payments are not confirmed to the customer until Ventas answers (outbox).
_PAYMENT_IN_PROGRESS: PaymentInProgress = "PAGO_EN_PROCESO"
_PAYMENT_IN_PROGRESS_MESSAGE = "Pago recibido. Estamos confirmando tu pedido y te avisaremos por correo."


def _public_summary(summary: Any) -> dict[str, Any]:
    """Drop internal reconciliation keys (`_sales*`) from the HTTP summary."""
    if not isinstance(summary, dict):
        return {}
    return {key: value for key, value in summary.items() if not key.startswith("_")}


def _translate_error(err: CheckoutError) -> ProblemError:
    status_map = {
        "REQUIERE_SESION": 401,
        "TOKEN_INVALIDO": 401,
        "RECURSO_NO_ENCONTRADO": 404,
        "SIN_COMPRA_COMPLETADA": 404,
        "PAGO_RECHAZADO": 402,
        "CHECKOUT_EXPIRADO": 410,
        "VALIDACION": 400,
        "DATO_INVALIDO": 400,
        "CARRITO_VACIO": 409,
        "ERROR_PROCESAMIENTO": 503,
        "SERVICIO_NO_DISPONIBLE": 503,
        "CELULAR_NO_VERIFICADO": 403,
        "CONTACTO_NO_VERIFICADO": 403,
        "CARRITO_DESACTUALIZADO": 409,
        "SIN_COBERTURA": 422,
        "MODULO_NO_DISPONIBLE": 503,
        "CONFLICTO": 409,
        # Contract 2.5: Ventas stock second barrier is 409. ERROR_VENTAS is not defined
        # in the contract; 503 follows the other upstream failures.
        "STOCK_INSUFICIENTE": 409,
        "PRODUCTO_NO_DISPONIBLE": 409,
        "ERROR_VENTAS": 503,
    }
    http_status = status_map.get(err.code, 500)
    title_map = {
        400: "Validation error",
        401: "Authentication required",
        402: "Payment rejected",
        403: "Action forbidden",
        404: "Resource not found",
        409: "Conflict",
        410: "Checkout expired",
        422: "Unprocessable entity",
        503: "Service temporarily unavailable",
    }
    title = (
        "Cart changed"
        if err.code == "CARRITO_DESACTUALIZADO"
        else title_map.get(http_status, "Internal error")
    )
    return ProblemError(
        status=http_status,
        code=err.code,
        title=title,
        detail=err.detail,
        extra=err.extra,
    )


def create_checkout_router(
    use_case_provider: Callable[..., ManageCheckoutUseCase],
) -> APIRouter:
    router = APIRouter(tags=[MODULE_ID], responses=problem_responses(402, 404, 409, 410, 422, 503))

    @router.post(
        "/checkout",
        status_code=status.HTTP_201_CREATED,
        openapi_extra=idempotency_key_required(),
    )
    async def create_checkout(
        payload: CreateCheckoutRequest,
        response: Response,
        request: Request,
        idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
        caller: CallerIdentity = Depends(require_customer),
        service: ManageCheckoutUseCase = Depends(use_case_provider),
    ) -> dict[str, Any]:
        if not idempotency_key:
            raise ProblemError(
                status=400,
                code="VALIDACION",
                title="Missing header",
                detail="El encabezado Idempotency-Key es obligatorio.",
                extra={"campo": "Idempotency-Key"},
            )
        # G5 requires a UUID v4 for the order it creates; normalize here so a
        # client using braces or uppercase still gets a single canonical key (#375).
        try:
            parsed_key = UUID(idempotency_key)
        except (ValueError, TypeError):
            parsed_key = None
        if parsed_key is None or parsed_key.version != 4:
            raise ProblemError(
                status=400,
                code="VALIDACION",
                title="Invalid header",
                detail="El encabezado Idempotency-Key debe ser un UUID v4.",
                extra={"campo": "Idempotency-Key"},
            )
        idempotency_key = str(parsed_key)
        try:
            access_token = get_bearer_token(request)
        except Exception:
            access_token = None

        try:
            row = await service.create_checkout(
                CreateCheckoutInput(
                    customer_id=caller.customer,
                    idempotency_key=idempotency_key,
                    cart_id=payload.cartId,
                    direccion=payload.direccion,
                    contacto=payload.contacto.model_dump(exclude_none=True) if payload.contacto else None,
                    access_token=access_token,
                    guardar_direccion=payload.guardarDireccion,
                )
            )
            order_id = row.summary.get("orderId") if isinstance(row.summary, dict) else None
            return {
                "id": str(row.id),
                "cartId": str(row.cart_id),
                "orderId": order_id,
                "status": row.status,
                "total": float(row.total),
                "expiresAt": row.expires_at.isoformat(),
                "intentosRestantes": max(0, 3 - (row.payment_attempts or 0)),
                "summary": _public_summary(row.summary),
                "avisoDireccion": (
                    row.summary.get("avisoDireccion") if isinstance(row.summary, dict) else None
                ),
            }
        except CheckoutError as exc:
            raise _translate_error(exc) from exc

    # Declared before `/checkout/{checkout_id}` so the literal segment is not parsed as a UUID.
    @router.get(
        "/checkout/ultimo-documento",
        response_model=LastDocumentResponse,
        responses=problem_responses(401),
    )
    async def get_last_document(
        response: Response,
        caller: CallerIdentity = Depends(require_customer),
        service: ManageCheckoutUseCase = Depends(use_case_provider),
    ) -> LastDocumentResponse:
        """Full document of the caller's last completed purchase, to prefill checkout (RN-CHK-02).

        Owner-only and never cached; the number is never logged.
        """
        try:
            document = await service.get_last_document(caller.customer)
        except CheckoutError as exc:
            problem = _translate_error(exc)
            problem.headers.append(("Cache-Control", _NO_STORE))
            raise problem from exc
        response.headers["Cache-Control"] = _NO_STORE
        return LastDocumentResponse(tipo=document["tipo"], numero=document["numero"])

    @router.get("/checkout/{checkout_id}")
    async def get_checkout(
        checkout_id: UUID,
        caller: CallerIdentity = Depends(require_customer),
        service: ManageCheckoutUseCase = Depends(use_case_provider),
    ) -> dict[str, Any]:
        try:
            row = await service.get_checkout(checkout_id, caller.customer)
            order_id = row.summary.get("orderId") if isinstance(row.summary, dict) else None
            return {
                "id": str(row.id),
                "cartId": str(row.cart_id),
                "orderId": order_id,
                "status": row.status,
                "total": float(row.total),
                "expiresAt": row.expires_at.isoformat(),
                "intentosRestantes": max(0, 3 - (row.payment_attempts or 0)),
                "summary": _public_summary(row.summary),
            }
        except CheckoutError as exc:
            raise _translate_error(exc) from exc

    @router.post(
        "/checkout/{checkout_id}/pago",
        response_model=ProcessPaymentResponse,
        openapi_extra=idempotency_key_required(),
    )
    async def process_payment(
        checkout_id: UUID,
        payload: ProcessPaymentRequest,
        request: Request,
        idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
        caller: CallerIdentity = Depends(require_customer),
        service: ManageCheckoutUseCase = Depends(use_case_provider),
    ) -> dict[str, Any]:
        if not idempotency_key:
            raise ProblemError(
                status=400,
                code="VALIDACION",
                title="Missing header",
                detail="El encabezado Idempotency-Key es obligatorio.",
                extra={"campo": "Idempotency-Key"},
            )

        token = None
        try:
            token = get_bearer_token(request)
        except Exception:
            token = None

        try:
            attempt = await service.process_payment(
                ProcessPaymentInput(
                    checkout_id=checkout_id,
                    customer_id=caller.customer,
                    idempotency_key=idempotency_key,
                    numero_tarjeta=payload.numeroTarjeta,
                    titular=payload.titular,
                    vencimiento=payload.vencimiento,
                    cvv=payload.cvv,
                    access_token=token,
                )
            )

            order_id = None
            ord_row = await _safe_call(service.orders, "obtener_por_checkout_id", checkout_id)
            if ord_row and getattr(ord_row, "order_id", None):
                order_id = ord_row.order_id

            approved = attempt.result == "APPROVED"
            return {
                "id": str(attempt.id),
                "checkoutId": str(attempt.checkout_id),
                "orderId": order_id,
                "resultado": _RESULT_LABELS.get(attempt.result, attempt.result),
                "marca": attempt.brand,
                "ultimos4": attempt.last4,
                "monto": float(attempt.amount),
                "idTransaccion": attempt.transaction_id,
                # Same fields as the CONFIRMACION_PEDIDO block (frontend reads these four).
                "estado": _PAYMENT_IN_PROGRESS if approved else None,
                "nuevoEstado": None,
                "motivo": None,
                "reembolso": None,
                "correoEnmascarado": None,
                "mensaje": _PAYMENT_IN_PROGRESS_MESSAGE if approved else None,
            }
        except CheckoutError as exc:
            raise _translate_error(exc) from exc

    return router
