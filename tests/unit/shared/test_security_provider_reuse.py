"""Process-wide Seguridad providers: one token cache per configuration, serialized refreshes."""
import asyncio

import httpx
import pytest
import respx

from src.shared.infrastructure.auth.providers import (
    provide_security_client,
    provide_service_token_provider,
)
from src.shared.infrastructure.auth.service_token_provider import SecurityServiceTokenProvider
from src.shared.infrastructure.config.settings import Settings

APIM = "https://apim.example.com/seguridad/v1"
DIRECT = "https://direct.example.com/api/v1"


def _settings(**overrides) -> Settings:
    values = {
        "modules_mode": "http",
        "security_base_url": APIM,
        "security_fallback_base_url": DIRECT,
        "security_subscription_key": "sub-key-123456",
        "security_client_secret": "s3cr3t",
        "products_base_url": "https://g6.example.com/api/v1",
        "sales_base_url": "https://g5.example.com",
        "postventa_base_url": "https://g5-m2.example.com",
    }
    values.update(overrides)
    return Settings(**values)


def test_service_token_provider_is_the_same_instance_for_equal_settings():
    first = provide_service_token_provider(_settings())
    assert isinstance(first, SecurityServiceTokenProvider)
    assert provide_service_token_provider(_settings()) is first


def test_security_client_is_the_same_instance_and_shares_the_token_provider():
    client = provide_security_client(_settings())
    assert provide_security_client(_settings()) is client
    assert client._service_tokens is provide_service_token_provider(_settings())


def test_different_configuration_yields_a_different_instance():
    base = provide_service_token_provider(_settings())
    assert provide_service_token_provider(_settings(security_client_secret="other")) is not base
    assert provide_service_token_provider(_settings(security_timeout_seconds=9.0)) is not base
    assert provide_security_client(_settings(security_base_url="https://other.example.com")) is not (
        provide_security_client(_settings())
    )


def test_client_secret_override_gets_its_own_cached_provider():
    default = provide_security_client(_settings())
    override = provide_security_client(_settings(), client_secret="override")
    assert override is not default
    assert provide_security_client(_settings(), client_secret="override") is override


def test_empty_secret_has_no_provider():
    assert provide_service_token_provider(_settings(security_client_secret="")) is None
    assert provide_security_client(_settings(security_client_secret=""))._service_tokens is None


@pytest.mark.asyncio
@respx.mock
async def test_two_consumers_fetch_the_token_once():
    route = respx.post(f"{APIM}/auth/token").mock(
        return_value=httpx.Response(200, json={"accessToken": "svc-1", "expiresIn": 900})
    )
    first = provide_service_token_provider(_settings())
    second = provide_service_token_provider(_settings())
    assert await first.get_token(scope="a", audience="x") == "svc-1"
    assert await second.get_token(scope="a", audience="x") == "svc-1"
    assert route.call_count == 1


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.asyncio
@respx.mock
async def test_background_refreshes_of_several_keys_never_overlap():
    clock = _Clock()
    state = {"in_flight": 0, "max": 0, "calls": 0}

    async def respond(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        state["in_flight"] += 1
        state["max"] = max(state["max"], state["in_flight"])
        await asyncio.sleep(0.02)
        state["in_flight"] -= 1
        return httpx.Response(200, json={"accessToken": f"svc-{state['calls']}", "expiresIn": 900})

    respx.post(f"{APIM}/auth/token").mock(side_effect=respond)
    provider = SecurityServiceTokenProvider(APIM, "modulo-chatbot", "s3cr3t", clock=clock)
    scopes = ["a", "b", "c", "d"]
    await asyncio.gather(*(provider.get_token(scope=s, audience="x") for s in scopes))
    assert state["calls"] == 4  # cold fetches may run concurrently
    state["max"] = 0

    clock.now = 750  # inside every key's refresh window, tokens still valid
    for scope in scopes:
        await provider.get_token(scope=scope, audience="x")
    await asyncio.gather(*list(provider._refreshing.values()))

    assert state["calls"] == 8  # all four refreshes completed
    assert state["max"] == 1  # one in flight at a time


@pytest.mark.asyncio
@respx.mock
async def test_background_refresh_outlasts_a_gateway_cold_start_on_the_primary():
    """Foreground fetches keep the short primary budget; background refreshes wait up to 15 s."""
    clock = _Clock()
    read_timeouts: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        read_timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"accessToken": f"svc-{len(read_timeouts)}", "expiresIn": 900})

    respx.post(f"{APIM}/auth/token").mock(side_effect=respond)
    provider = SecurityServiceTokenProvider(
        APIM,
        "modulo-chatbot",
        "s3cr3t",
        clock=clock,
        fallback_base_url=DIRECT,
        primary_timeout_seconds=3.0,
    )
    await provider.get_token(scope="a", audience="x")  # cold, someone is waiting

    clock.now = 750  # inside the refresh window
    await provider.get_token(scope="a", audience="x")
    await asyncio.gather(*list(provider._refreshing.values()))

    assert read_timeouts == [3.0, 15.0]
