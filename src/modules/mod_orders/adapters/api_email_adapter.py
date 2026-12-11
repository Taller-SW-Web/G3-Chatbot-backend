"""HTTPS JSON e-mail sender (SPEC-16, backend#356): Resend-compatible API.

Railway blocks outbound SMTP (ports 25, 465 and 587) on Free, Trial and Hobby,
so production in Hobby needs a provider reachable over HTTPS. This adapter
POSTs the rendered message as JSON to `EMAIL_API_URL` with a Bearer key:
Resend is the default (`https://api.resend.com/emails`), and any provider that
accepts `{from, to, subject, html, text}` works unchanged.

Every 4xx/5xx, timeout or transport failure becomes `EmailDeliveryError` so the
outbox keeps its 1, 5 and 15 minute retries (SPEC-16 Req. 2). Neither the API
key nor the full recipient address is logged or included in the error: the
latter is persisted as `notification.last_error` (SEC-05, issue #288).
"""
import logging
from urllib.parse import urlparse

import httpx

from src.modules.mod_orders.ports.email_sender_port import EmailDeliveryError, EmailMessage
from src.shared.domain.masking import mask_email

logger = logging.getLogger(__name__)

DEFAULT_API_URL = "https://api.resend.com/emails"
# Resend rejects Idempotency-Key values longer than 256 characters.
MAX_IDEMPOTENCY_KEY_LENGTH = 256


class ApiEmailSender:
    def __init__(
        self,
        url: str,
        api_key: str,
        sender: str,
        *,
        timeout_seconds: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ):
        self.url = url
        self.sender = sender
        self.timeout_seconds = timeout_seconds
        self._api_key = api_key
        # Injected in tests; production creates one short-lived client per send.
        self._client = client

    async def send(self, message: EmailMessage) -> None:
        payload = {
            "from": self.sender,
            "to": [message.to],
            "subject": message.subject,
            "html": message.html,
            "text": message.text,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        if message.idempotency_key:
            # Same key on every retry: a send that timed out after the provider
            # accepted it is not delivered twice.
            headers["Idempotency-Key"] = message.idempotency_key[:MAX_IDEMPOTENCY_KEY_LENGTH]

        if self._client is not None:
            await self._post(self._client, message, payload, headers)
            return
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            await self._post(client, message, payload, headers)

    async def _post(
        self,
        client: httpx.AsyncClient,
        message: EmailMessage,
        payload: dict,
        headers: dict[str, str],
    ) -> None:
        try:
            response = await client.post(self.url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            # No URL or headers here: the Authorization header carries the key.
            raise EmailDeliveryError(
                f"email API timed out after {self.timeout_seconds:g}s"
            ) from exc
        except httpx.HTTPError as exc:
            detail = str(exc).strip()
            name = type(exc).__name__
            raise EmailDeliveryError(
                f"email API transport error: {name}{f': {detail}' if detail else ''}"
            ) from exc

        if response.status_code >= 400:
            code = self._provider_code(response)
            logger.warning(
                "ApiEmailSender: %s rechazó el mensaje para %s (HTTP %s%s)",
                self._provider_host,
                mask_email(message.to),
                response.status_code,
                f" {code}" if code else "",
            )
            raise EmailDeliveryError(
                f"email API rejected the message: HTTP {response.status_code}"
                f"{f' ({code})' if code else ''}"
            )

        logger.info(
            "ApiEmailSender: mensaje aceptado para %s (proveedor=%s, id=%s)",
            mask_email(message.to),
            self._provider_host,
            self._provider_id(response) or "sin-id",
        )

    @property
    def _provider_host(self) -> str:
        return (urlparse(self.url).hostname or "proveedor").lower()

    @staticmethod
    def _provider_id(response: httpx.Response) -> str:
        """Resend answers `{"id": "..."}`; any other 2xx body is fine too."""
        try:
            body = response.json()
        except ValueError:
            return ""
        value = body.get("id") if isinstance(body, dict) else None
        return value if isinstance(value, str) else ""

    @staticmethod
    def _provider_code(response: httpx.Response) -> str:
        """Short provider code (`invalid_api_key`); never the message, which can echo the recipient."""
        try:
            body = response.json()
        except ValueError:
            return ""
        value = body.get("name") if isinstance(body, dict) else None
        if isinstance(value, str) and value and value.replace("_", "").isalnum():
            return value[:60]
        return ""
