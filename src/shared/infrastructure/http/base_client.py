"""Base HTTP client for module integrations (ADR-0017).

Every module client (Security, Products, Sales, Dispatch) inherits from this:
the base URL comes from Settings (mock or real, no code change), each call
carries X-Correlation-Id, unexpected failures map to 503 problem+json with
the owning module, and external `codigo` fields normalize to `code`.
"""
import logging
import uuid

import httpx

from src.shared.domain.module_errors import ModuleUnavailableError
from src.shared.domain.request_context import correlation_id_var

__all__ = ["BaseModuleClient", "ModuleUnavailableError", "describe_transport_error"]

logger = logging.getLogger(__name__)


def describe_transport_error(exc: BaseException) -> str:
    """`ReadTimeout` or `ReadError: <detail>`: the class name survives the empty `str()` of httpx errors.

    Never include request headers here: they carry the G7 subscription key.
    """
    name = type(exc).__name__
    detail = str(exc).strip()
    return f"{name}: {detail}" if detail else name


class BaseModuleClient:
    module: str = "module"
    # G7 sits behind a rate-limited gateway: a 429 there means "unavailable, retry
    # later" (503 + Retry-After) instead of a business error. Off for other modules.
    unavailable_on_429: bool = False

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 5.0,
        client: httpx.AsyncClient | None = None,
        default_headers: dict[str, str] | None = None,
        fallback_base_url: str | None = None,
        primary_timeout_seconds: float | None = None,
        keepalive_expiry: float | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        # Sent on every call of THIS client only (e.g. the G7 subscription key).
        self._default_headers = dict(default_headers or {})
        fallback = (fallback_base_url or "").strip().rstrip("/")
        self.fallback_base_url = fallback if fallback and fallback != self.base_url else None
        self.timeout_seconds = timeout_seconds
        # Shorter budget for the primary attempt, only meaningful when a fallback exists
        # (a hung primary must leave time to try the fallback). None keeps `timeout_seconds`.
        self.primary_timeout_seconds = (
            min(primary_timeout_seconds, timeout_seconds)
            if primary_timeout_seconds is not None and self.fallback_base_url
            else None
        )
        self._owned = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout_seconds,
            limits=self._limits(keepalive_expiry),
        )

    @staticmethod
    def _limits(keepalive_expiry: float | None) -> httpx.Limits:
        """httpx defaults, with an idle-connection expiry below the gateway's idle timeout."""
        if keepalive_expiry is None:
            return httpx.Limits(max_connections=100, max_keepalive_connections=20)
        return httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=keepalive_expiry)

    async def aclose(self) -> None:
        if self._owned:
            await self._client.aclose()

    def _headers(self, correlation_id: str | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
        # Inherit the request id when the caller has none: one request, one id
        # across every module call (worker jobs outside a request still get one).
        headers = {
            **self._default_headers,
            "X-Correlation-Id": correlation_id or correlation_id_var.get() or str(uuid.uuid4()),
        }
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def normalize_code(payload: dict) -> dict:
        """External modules reply with `codigo`; the channel exposes `code`."""
        if "codigo" in payload and "code" not in payload:
            payload = {**payload, "code": payload["codigo"]}
        return payload

    def _failure(self, response: httpx.Response) -> ModuleUnavailableError | None:
        """5xx (and 429 when enabled) mean the module is unavailable; Retry-After is kept."""
        status = response.status_code
        if status >= 500 or (status == 429 and self.unavailable_on_429):
            error = ModuleUnavailableError(self.module, f"HTTP {status}")
            error.retry_after = response.headers.get("Retry-After")
            return error
        return None

    async def _send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        kwargs: dict,
        timeout: float | None = None,
    ) -> tuple[httpx.Response | None, ModuleUnavailableError | None, bool]:
        """One attempt: (response, failure, retryable). 429 is a failure but never retryable.

        `timeout` overrides the client default for this attempt only.
        """
        if timeout is not None:
            kwargs = {**kwargs, "timeout": timeout}
        try:
            response = await self._client.request(method, url, headers=headers, **kwargs)
        except httpx.TransportError as exc:  # timeouts, connect/read/protocol errors
            return None, ModuleUnavailableError(self.module, describe_transport_error(exc)), True
        error = self._failure(response)
        return response, error, response.status_code >= 500

    async def _request(
        self,
        method: str,
        path: str,
        correlation_id: str | None = None,
        primary_timeout: float | None = None,
        fallback_on_status: int | None = None,
        **kwargs,
    ) -> httpx.Response:
        """`primary_timeout` overrides the budget of the primary attempt only (fallback keeps the default).

        `fallback_on_status` retries once on the fallback host when the primary
        answers that exact status. It exists for gateway routes a proxy does not
        expose yet (G7 APIM missing the e-mail verification operations, #374);
        any other 4xx still returns to the caller without a fallback.
        """
        headers = self._headers(correlation_id, kwargs.pop("headers", None))
        response, error, retryable = await self._send(
            method,
            path,
            headers,
            kwargs,
            timeout=primary_timeout if primary_timeout is not None else self.primary_timeout_seconds,
        )
        if error is not None and retryable and self.fallback_base_url:
            # One retry against the fallback host, same headers; never on 4xx/429.
            logger.warning(
                "module=%s primary base URL failed (%s); retrying once on fallback",
                self.module,
                error.detail,
            )
            fallback_error = error
            response, error, _ = await self._send(method, self.fallback_base_url + path, headers, kwargs)
            if error is not None and error.__cause__ is None:
                error.__cause__ = fallback_error
        elif (
            error is None
            and fallback_on_status is not None
            and response is not None
            and response.status_code == fallback_on_status
            and self.fallback_base_url
        ):
            logger.warning(
                "module=%s primary returned HTTP %s; retrying once on fallback",
                self.module,
                fallback_on_status,
            )
            response, error, _ = await self._send(
                method, self.fallback_base_url + path, headers, kwargs
            )
        if error is not None:
            raise error
        assert response is not None
        return response
