"""`ApiEmailSender` and the `EMAIL_MODE=api` wiring (SPEC-16, backend#356), offline.

Trazabilidad:
- SPEC-16 Req. 2: a provider failure (4xx, 5xx, timeout, network) is retryable.
- SPEC-16 RNF Seguridad: the API key and the full recipient never reach logs
  or the persisted `last_error` (#288).
- Railway Hobby blocks outbound SMTP, hence the HTTPS JSON transport.
"""
import json
import logging

import httpx
import pytest

from src.modules.mod_orders import module as orders_module
from src.modules.mod_orders.adapters.api_email_adapter import ApiEmailSender
from src.modules.mod_orders.adapters.fake_email_sender import FakeEmailSender
from src.modules.mod_orders.adapters.smtp_email_adapter import SmtpEmailSender
from src.modules.mod_orders.ports.email_sender_port import EmailDeliveryError, EmailMessage
from src.shared.infrastructure.config.settings import Settings

API_URL = "https://api.resend.com/emails"
API_KEY = "re_live_canary_key"
FULL_EMAIL = "maria.quispe@ejemplo.com"
MESSAGE = EmailMessage(
    to=FULL_EMAIL,
    subject="Confirmamos tu pedido PED-2026-00891",
    html="<p>hola</p>",
    text="hola",
    idempotency_key="order-confirmation-PED-2026-00891-0",
)
LOGGER = "src.modules.mod_orders.adapters.api_email_adapter"


@pytest.mark.asyncio
async def test_posts_the_rendered_message_with_bearer_auth_and_idempotency():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"id": "em_123"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sender = ApiEmailSender(API_URL, API_KEY, "Botleta <no-reply@botleta.pe>", client=client)
        await sender.send(MESSAGE)

    request = captured[0]
    assert str(request.url) == API_URL
    assert request.method == "POST"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["idempotency-key"] == "order-confirmation-PED-2026-00891-0"
    assert json.loads(request.content) == {
        "from": "Botleta <no-reply@botleta.pe>",
        "to": [FULL_EMAIL],
        "subject": "Confirmamos tu pedido PED-2026-00891",
        "html": "<p>hola</p>",
        "text": "hola",
    }


@pytest.mark.asyncio
async def test_without_idempotency_key_the_header_is_omitted():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(202, json={"id": "em_456"})

    message = EmailMessage(to=FULL_EMAIL, subject="Sugerencia", html="<p>x</p>", text="x")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await ApiEmailSender(API_URL, API_KEY, "no-reply@botleta.pe", client=client).send(message)

    assert "idempotency-key" not in captured[0].headers


@pytest.mark.asyncio
async def test_a_very_long_idempotency_key_is_truncated():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"id": "em_789"})

    message = EmailMessage(
        to=FULL_EMAIL, subject="x", html="<p>x</p>", text="x", idempotency_key="k" * 400
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await ApiEmailSender(API_URL, API_KEY, "no-reply@botleta.pe", client=client).send(message)

    assert len(captured[0].headers["idempotency-key"]) == 256


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 422, 429])
async def test_4xx_becomes_a_retryable_error_without_the_key_or_recipient(status, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={"name": "invalid_api_key", "message": f"recipient {FULL_EMAIL} rejected"},
        )

    with caplog.at_level(logging.INFO, logger=LOGGER):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sender = ApiEmailSender(API_URL, API_KEY, "no-reply@botleta.pe", client=client)
            with pytest.raises(EmailDeliveryError) as exc:
                await sender.send(MESSAGE)

    error = str(exc.value)
    assert f"HTTP {status}" in error
    assert "invalid_api_key" in error
    assert API_KEY not in error
    assert FULL_EMAIL not in error
    assert API_KEY not in caplog.text
    assert FULL_EMAIL not in caplog.text
    assert "m*" in caplog.text  # masked recipient only


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503])
async def test_5xx_becomes_a_retryable_error(status):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="upstream down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sender = ApiEmailSender(API_URL, API_KEY, "no-reply@botleta.pe", client=client)
        with pytest.raises(EmailDeliveryError, match=f"HTTP {status}"):
            await sender.send(MESSAGE)


@pytest.mark.asyncio
async def test_timeout_becomes_a_retryable_error_without_the_key():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sender = ApiEmailSender(
            API_URL, API_KEY, "no-reply@botleta.pe", timeout_seconds=2.5, client=client
        )
        with pytest.raises(EmailDeliveryError, match="timed out after 2.5s") as exc:
            await sender.send(MESSAGE)

    assert API_KEY not in str(exc.value)


@pytest.mark.asyncio
async def test_network_error_becomes_a_retryable_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network is unreachable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sender = ApiEmailSender(API_URL, API_KEY, "no-reply@botleta.pe", client=client)
        with pytest.raises(EmailDeliveryError, match="ConnectError") as exc:
            await sender.send(MESSAGE)

    assert API_KEY not in str(exc.value)


@pytest.mark.asyncio
async def test_success_logs_only_the_masked_recipient_and_the_provider_id(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "em_123"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sender = ApiEmailSender(API_URL, API_KEY, "no-reply@botleta.pe", client=client)
        with caplog.at_level(logging.INFO, logger=LOGGER):
            await sender.send(MESSAGE)

    assert FULL_EMAIL not in caplog.text
    assert API_KEY not in caplog.text
    assert "em_123" in caplog.text
    assert "m*" in caplog.text


# -- settings and wiring ---------------------------------------------------------


def test_api_mode_requires_url_key_and_a_verified_sender():
    with pytest.raises(ValueError, match="EMAIL_API_KEY"):
        Settings(email_mode="api", email_api_sender="no-reply@botleta.pe")
    with pytest.raises(ValueError, match="EMAIL_API_URL"):
        Settings(email_mode="api", email_api_url="", email_api_key=API_KEY, email_api_sender="no-reply@botleta.pe")
    with pytest.raises(ValueError, match="EMAIL_API_FROM"):
        Settings(email_mode="api", email_api_key=API_KEY)


def test_api_mode_accepts_smtp_from_as_the_sender_fallback():
    settings = Settings(email_mode="api", email_api_key=API_KEY, smtp_sender="Botleta <no-reply@botleta.pe>")

    assert settings.email_mode == "api"
    assert settings.email_from_address == "Botleta <no-reply@botleta.pe>"


def test_api_mode_uses_email_api_from_over_smtp_from():
    settings = Settings(
        email_mode="api",
        email_api_key=API_KEY,
        email_api_sender="Botleta <api@botleta.pe>",
        smtp_sender="Botleta <smtp@botleta.pe>",
    )

    assert settings.email_from_address == "Botleta <api@botleta.pe>"


def test_api_mode_wires_the_api_sender():
    settings = Settings(
        email_mode="api",
        email_api_key=API_KEY,
        email_api_sender="Botleta <no-reply@botleta.pe>",
        email_api_timeout_seconds=4.0,
    )

    sender = orders_module.provide_email_sender(settings)

    assert isinstance(sender, ApiEmailSender)
    assert sender.url == API_URL
    assert sender.sender == "Botleta <no-reply@botleta.pe>"
    assert sender.timeout_seconds == 4.0


def test_fake_and_smtp_modes_keep_working():
    assert isinstance(orders_module.provide_email_sender(Settings(email_mode="fake")), FakeEmailSender)
    smtp = orders_module.provide_email_sender(
        Settings(email_mode="smtp", smtp_host="smtp.example.com", smtp_port=587)
    )
    assert isinstance(smtp, SmtpEmailSender)
    assert (smtp.host, smtp.port) == ("smtp.example.com", 587)


def test_settings_repr_never_contains_the_api_key():
    settings = Settings(email_mode="api", email_api_key=API_KEY, email_api_sender="no-reply@botleta.pe")

    assert API_KEY not in repr(settings)
