"""G7 behind Azure API Management: subscription key, fallback URL and 429 (G7 H6).

The key travels only on G7 calls; the direct URL is retried once on transport
errors and 5xx; a 429 surfaces as `ModuleUnavailableError` with `Retry-After`.
"""
import logging

import httpx
import pytest
import respx

from src.shared.domain.module_errors import ModuleRequestError, ModuleUnavailableError
from src.shared.infrastructure.auth.jwks_token_validator import JWKS_PATH, JwksTokenValidator
from src.shared.infrastructure.auth.providers import (
    provide_security_client,
    provide_service_token_provider,
)
from src.shared.infrastructure.auth.service_token_provider import SecurityServiceTokenProvider
from src.shared.infrastructure.config.settings import Settings, get_settings
from src.shared.infrastructure.http.apim import SUBSCRIPTION_KEY_HEADER
from src.shared.infrastructure.http.base_client import BaseModuleClient
from src.shared.infrastructure.http.dependency_health import check_dependencies
from src.shared.infrastructure.http.module_client import provide_module_client
from src.shared.infrastructure.http.security_client import SecurityClient

APIM = "https://apim.example.com/seguridad/v1"
DIRECT = "https://direct.example.com/api/v1"
KEY = "sub-key-123456"


def security(key: str | None = KEY, fallback: str | None = DIRECT) -> SecurityClient:
    return SecurityClient(
        base_url=APIM, timeout_seconds=1.0, subscription_key=key, fallback_base_url=fallback
    )


def _settings(**overrides) -> Settings:
    values = {
        "modules_mode": "http",
        "security_base_url": APIM,
        "security_fallback_base_url": DIRECT,
        "security_subscription_key": KEY,
        "security_client_secret": "s3cr3t",
        "products_base_url": "https://g6.example.com/api/v1",
        "sales_base_url": "https://g5.example.com",
        "postventa_base_url": "https://g5-m2.example.com",
    }
    values.update(overrides)
    return Settings(**values)


# --- header injection -------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_security_client_sends_the_key_when_set():
    route = respx.get(f"{APIM}/password/politica").mock(return_value=httpx.Response(200, json={}))
    await security().password_policy()
    assert route.calls[0].request.headers[SUBSCRIPTION_KEY_HEADER] == KEY


@pytest.mark.asyncio
@respx.mock
async def test_security_client_omits_the_header_when_key_is_empty():
    route = respx.get(f"{APIM}/password/politica").mock(return_value=httpx.Response(200, json={}))
    await security(key="", fallback=None).password_policy()
    assert SUBSCRIPTION_KEY_HEADER not in route.calls[0].request.headers


@pytest.mark.asyncio
@respx.mock
async def test_service_token_provider_sends_the_key():
    route = respx.post(f"{APIM}/auth/token").mock(
        return_value=httpx.Response(200, json={"accessToken": "t", "expiresIn": 900})
    )
    provider = SecurityServiceTokenProvider(APIM, "modulo-chatbot", "s3cr3t", subscription_key=KEY)
    assert await provider.get_token() == "t"
    assert route.calls[0].request.headers[SUBSCRIPTION_KEY_HEADER] == KEY


@pytest.mark.asyncio
@respx.mock
async def test_non_g7_clients_never_send_the_key():
    route = respx.get("https://g6.example.com/api/v1/items").mock(return_value=httpx.Response(200))
    client = provide_module_client("products", _settings())
    await client._request("GET", "/items")
    assert SUBSCRIPTION_KEY_HEADER not in route.calls[0].request.headers
    assert client.fallback_base_url is None
    assert BaseModuleClient("https://g6.example.com").fallback_base_url is None


@pytest.mark.asyncio
@respx.mock
async def test_provide_module_client_security_carries_key_and_fallback():
    client = provide_module_client("security", _settings())
    assert client.fallback_base_url == DIRECT
    route = respx.get(f"{APIM}/x").mock(return_value=httpx.Response(200))
    await client._request("GET", "/x")
    assert route.calls[0].request.headers[SUBSCRIPTION_KEY_HEADER] == KEY


def test_providers_wire_key_and_fallback_into_g7_clients():
    settings = _settings()
    client = provide_security_client(settings)
    assert client.fallback_base_url == DIRECT
    assert client._default_headers == {SUBSCRIPTION_KEY_HEADER: KEY}
    token_provider = provide_service_token_provider(settings)
    assert token_provider._default_headers == {SUBSCRIPTION_KEY_HEADER: KEY}
    assert token_provider.fallback_base_url == DIRECT


@pytest.mark.asyncio
@respx.mock
async def test_health_probe_sends_the_key_to_g7_only():
    g7 = respx.get("https://apim.example.com/health").mock(return_value=httpx.Response(200))
    g6 = respx.get("https://g6.example.com/health").mock(return_value=httpx.Response(200))
    g5 = respx.get("https://g5.example.com/health").mock(return_value=httpx.Response(200))
    g5m2 = respx.get("https://g5-m2.example.com/health").mock(return_value=httpx.Response(200))
    await check_dependencies(_settings())
    assert g7.calls[0].request.headers[SUBSCRIPTION_KEY_HEADER] == KEY
    for route in (g6, g5, g5m2):
        assert SUBSCRIPTION_KEY_HEADER not in route.calls[0].request.headers


# --- fallback ---------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_falls_back_once_on_5xx_with_same_headers(caplog):
    primary = respx.get(f"{APIM}/password/politica").mock(return_value=httpx.Response(503))
    direct = respx.get(f"{DIRECT}/password/politica").mock(
        return_value=httpx.Response(200, json={"longitudMinima": 8})
    )
    with caplog.at_level(logging.WARNING):
        result = await security().password_policy()
    assert result["longitudMinima"] == 8
    assert primary.call_count == 1 and direct.call_count == 1
    assert direct.calls[0].request.headers[SUBSCRIPTION_KEY_HEADER] == KEY
    assert "falling back" in caplog.text or "fallback" in caplog.text
    assert KEY not in caplog.text


@pytest.mark.asyncio
@respx.mock
async def test_falls_back_once_on_transport_error():
    respx.post(f"{APIM}/auth/login").mock(side_effect=httpx.ConnectError("boom"))
    direct = respx.post(f"{DIRECT}/auth/login").mock(
        return_value=httpx.Response(200, json={"accessToken": "a"})
    )
    assert (await security().login("a@b.pe", "x"))["accessToken"] == "a"
    assert direct.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_fallback_failure_raises_unavailable_without_a_third_attempt():
    primary = respx.get(f"{APIM}/password/politica").mock(return_value=httpx.Response(502))
    direct = respx.get(f"{DIRECT}/password/politica").mock(
        return_value=httpx.Response(503, headers={"Retry-After": "7"})
    )
    with pytest.raises(ModuleUnavailableError) as info:
        await security().password_policy()
    assert info.value.retry_after == "7"
    assert primary.call_count == 1 and direct.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_no_fallback_on_4xx():
    respx.post(f"{APIM}/auth/login").mock(
        return_value=httpx.Response(401, json={"code": "CREDENCIALES_INVALIDAS"})
    )
    direct = respx.post(f"{DIRECT}/auth/login").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(ModuleRequestError):
        await security().login("a@b.pe", "x")
    assert direct.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_no_fallback_without_configuration_or_when_equal_to_primary():
    respx.get(f"{APIM}/password/politica").mock(return_value=httpx.Response(503))
    for fallback in (None, "", APIM + "/"):
        with pytest.raises(ModuleUnavailableError):
            await security(fallback=fallback).password_policy()


# --- 429 --------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_raises_unavailable_with_retry_after_and_no_fallback():
    respx.get(f"{APIM}/password/politica").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "12"})
    )
    direct = respx.get(f"{DIRECT}/password/politica").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(ModuleUnavailableError) as info:
        await security().password_policy()
    assert info.value.retry_after == "12"
    assert direct.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_service_token_429_carries_retry_after():
    respx.post(f"{APIM}/auth/token").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "3"})
    )
    provider = SecurityServiceTokenProvider(APIM, "modulo-chatbot", "s3cr3t", subscription_key=KEY)
    with pytest.raises(ModuleUnavailableError) as info:
        await provider.get_token()
    assert info.value.retry_after == "3"


@pytest.mark.asyncio
@respx.mock
async def test_429_from_other_modules_is_left_to_their_own_handling():
    respx.get("https://g6.example.com/api/v1/items").mock(return_value=httpx.Response(429))
    response = await provide_module_client("products", _settings())._request("GET", "/items")
    assert response.status_code == 429


# --- JWKS -------------------------------------------------------------------


def _validator(**kwargs) -> JwksTokenValidator:
    return JwksTokenValidator(
        security_base_url=APIM, expected_issuer="iss", subscription_key=KEY,
        fallback_base_url=DIRECT, **kwargs,
    )


@pytest.mark.asyncio
@respx.mock
async def test_jwks_fetch_sends_the_key():
    route = respx.get(APIM + JWKS_PATH).mock(
        return_value=httpx.Response(200, json={"keys": [{"kid": "k1"}]})
    )
    assert "k1" in await _validator()._fetch_jwks()
    assert route.calls[0].request.headers[SUBSCRIPTION_KEY_HEADER] == KEY


@pytest.mark.asyncio
@respx.mock
async def test_jwks_fetch_falls_back_on_5xx_and_on_transport_error():
    respx.get(APIM + JWKS_PATH).mock(return_value=httpx.Response(503))
    direct = respx.get(DIRECT + JWKS_PATH).mock(
        return_value=httpx.Response(200, json={"keys": [{"kid": "k2"}]})
    )
    assert "k2" in await _validator()._fetch_jwks()
    assert direct.calls[0].request.headers[SUBSCRIPTION_KEY_HEADER] == KEY

    respx.get(APIM + JWKS_PATH).mock(side_effect=httpx.ConnectError("boom"))
    assert "k2" in await _validator()._fetch_jwks()


@pytest.mark.asyncio
@respx.mock
async def test_jwks_401_does_not_fall_back_and_logs_warning_even_with_stale_cache(caplog):
    validator = _validator(ttl_seconds=0.0)
    validator._keys = {"stale": {"kid": "stale"}}
    respx.get(APIM + JWKS_PATH).mock(return_value=httpx.Response(401))
    direct = respx.get(DIRECT + JWKS_PATH).mock(return_value=httpx.Response(200, json={"keys": []}))
    with caplog.at_level(logging.WARNING):
        keys = await validator._fetch_jwks(force_refresh=True)
    assert "stale" in keys
    assert direct.call_count == 0
    assert any(r.levelno == logging.WARNING and "401" in r.getMessage() for r in caplog.records)
    assert KEY not in caplog.text


# --- settings ---------------------------------------------------------------


def test_settings_parse_new_variables(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("SECURITY_SUBSCRIPTION_KEY", f"  {KEY}  ")
    monkeypatch.setenv("SECURITY_FALLBACK_BASE_URL", DIRECT + "/")
    settings = get_settings()
    assert settings.security_subscription_key == KEY
    assert settings.security_fallback_base_url == DIRECT
    get_settings.cache_clear()


def test_settings_defaults_are_empty(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.delenv("SECURITY_SUBSCRIPTION_KEY", raising=False)
    monkeypatch.delenv("SECURITY_FALLBACK_BASE_URL", raising=False)
    settings = get_settings()
    assert settings.security_subscription_key == ""
    assert settings.security_fallback_base_url == ""
    get_settings.cache_clear()


def test_settings_reject_a_malformed_fallback_url(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("SECURITY_FALLBACK_BASE_URL", "not-a-url")
    with pytest.raises(ValueError, match="SECURITY_FALLBACK_BASE_URL"):
        get_settings()
    get_settings.cache_clear()


def test_localhost_fallback_is_flagged_in_production_checks():
    problems = _settings(security_fallback_base_url="http://localhost:9000").unsafe_defaults()
    assert any("SECURITY_FALLBACK_BASE_URL" in p for p in problems)


def test_subscription_key_is_not_in_settings_repr():
    assert KEY not in repr(_settings())
