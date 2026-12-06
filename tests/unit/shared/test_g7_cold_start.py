"""G7 cold start (backend#316): error type in the fallback log, short primary timeout,
keepalive, proactive per-key token refresh and the startup warm-up."""
import asyncio
import logging
import types

import httpx
import pytest
import respx

from src.modules.mod_catalog import module as catalog_module
from src.shared.domain.module_errors import ModuleUnavailableError
from src.shared.infrastructure.auth.jwks_token_validator import JWKS_PATH, JwksTokenValidator
from src.shared.infrastructure.auth.providers import provide_security_client, provide_service_token_provider
from src.shared.infrastructure.auth.service_token_provider import SecurityServiceTokenProvider
from src.shared.infrastructure.config.settings import Settings, get_settings
from src.shared.infrastructure.http.apim import G7_KEEPALIVE_EXPIRY_SECONDS
from src.shared.infrastructure.http.base_client import BaseModuleClient
from src.shared.infrastructure.http.module_client import provide_module_client
from src.shared.infrastructure.http.security_client import SecurityClient
from src.shared.infrastructure.worker.module_warmup import module_warmup_lifespan

APIM = "https://apim.example.com/seguridad/v1"
DIRECT = "https://direct.example.com/api/v1"
KEY = "sub-key-123456"


def _client(**kwargs) -> SecurityClient:
    return SecurityClient(
        base_url=APIM, timeout_seconds=10.0, subscription_key=KEY, fallback_base_url=DIRECT, **kwargs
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


# --- fallback log names the exception type -----------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_fallback_warning_names_the_exception_type_when_str_is_empty(caplog):
    assert str(httpx.ReadError("")) == ""
    respx.get(f"{APIM}/password/politica").mock(side_effect=httpx.ReadError(""))
    respx.get(f"{DIRECT}/password/politica").mock(return_value=httpx.Response(200, json={}))
    with caplog.at_level(logging.WARNING):
        await _client().password_policy()
    assert "ReadError" in caplog.text
    assert "retrying once on fallback" in caplog.text
    assert KEY not in caplog.text


@pytest.mark.asyncio
@respx.mock
async def test_unavailable_error_detail_carries_the_type_and_message():
    respx.get(f"{APIM}/x").mock(side_effect=httpx.ReadTimeout(""))
    respx.get(f"{DIRECT}/x").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(ModuleUnavailableError) as info:
        await _client()._request("GET", "/x")
    assert info.value.detail == "ConnectError: boom"
    assert "ReadTimeout" in repr(info.value.__cause__.detail)


@pytest.mark.asyncio
@respx.mock
async def test_jwks_fallback_warning_names_the_exception_type(caplog):
    respx.get(APIM + JWKS_PATH).mock(side_effect=httpx.ReadTimeout(""))
    respx.get(DIRECT + JWKS_PATH).mock(return_value=httpx.Response(200, json={"keys": [{"kid": "k"}]}))
    validator = JwksTokenValidator(APIM, subscription_key=KEY, fallback_base_url=DIRECT)
    with caplog.at_level(logging.WARNING):
        assert "k" in await validator._fetch_jwks()
    assert "ReadTimeout" in caplog.text
    assert KEY not in caplog.text


# --- short primary timeout ----------------------------------------------------


def _read_timeouts(route) -> list[float]:
    return [call.request.extensions["timeout"]["read"] for call in route.calls]


@pytest.mark.asyncio
@respx.mock
async def test_primary_attempt_uses_the_short_timeout_and_the_fallback_the_normal_one():
    primary = respx.get(f"{APIM}/x").mock(return_value=httpx.Response(503))
    direct = respx.get(f"{DIRECT}/x").mock(return_value=httpx.Response(200))
    await _client(primary_timeout_seconds=2.0)._request("GET", "/x")
    assert _read_timeouts(primary) == [2.0]
    assert _read_timeouts(direct) == [10.0]


@pytest.mark.asyncio
@respx.mock
async def test_primary_timeout_is_ignored_without_a_fallback_and_never_exceeds_the_module_timeout():
    route = respx.get(f"{APIM}/x").mock(return_value=httpx.Response(200))
    no_fallback = SecurityClient(base_url=APIM, timeout_seconds=10.0, primary_timeout_seconds=2.0)
    await no_fallback._request("GET", "/x")
    assert _read_timeouts(route) == [10.0]
    assert _client(primary_timeout_seconds=99.0).primary_timeout_seconds == 10.0


@pytest.mark.asyncio
@respx.mock
async def test_jwks_primary_attempt_uses_the_short_timeout():
    primary = respx.get(APIM + JWKS_PATH).mock(return_value=httpx.Response(503))
    direct = respx.get(DIRECT + JWKS_PATH).mock(return_value=httpx.Response(200, json={"keys": []}))
    validator = JwksTokenValidator(APIM, fallback_base_url=DIRECT, primary_timeout_seconds=1.5)
    await validator._fetch_jwks()
    assert _read_timeouts(primary) == [1.5]
    assert _read_timeouts(direct) == [3.0]


def test_only_g7_clients_get_the_primary_timeout_and_keepalive():
    settings = _settings(security_primary_timeout_seconds=2.5)
    security = provide_module_client("security", settings)
    assert security.primary_timeout_seconds == 2.5
    assert provide_security_client(settings).primary_timeout_seconds == 2.5
    assert provide_service_token_provider(settings).primary_timeout_seconds == 2.5
    products = provide_module_client("products", settings)
    assert products.primary_timeout_seconds is None
    assert BaseModuleClient("https://g6.example.com").primary_timeout_seconds is None


def test_g7_clients_expire_idle_connections_before_the_azure_idle_timeout():
    def keepalive(client) -> float:
        return client._client._transport._pool._keepalive_expiry

    settings = _settings()
    assert G7_KEEPALIVE_EXPIRY_SECONDS < 240
    assert keepalive(provide_module_client("security", settings)) == G7_KEEPALIVE_EXPIRY_SECONDS
    assert keepalive(provide_security_client(settings)) == G7_KEEPALIVE_EXPIRY_SECONDS
    assert keepalive(provide_service_token_provider(settings)) == G7_KEEPALIVE_EXPIRY_SECONDS
    assert keepalive(provide_module_client("products", settings)) != G7_KEEPALIVE_EXPIRY_SECONDS


# --- settings -----------------------------------------------------------------


def test_primary_timeout_setting_defaults_to_3_and_is_parsed(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.delenv("SECURITY_PRIMARY_TIMEOUT_SECONDS", raising=False)
    assert get_settings().security_primary_timeout_seconds == 3.0
    get_settings.cache_clear()
    monkeypatch.setenv("SECURITY_PRIMARY_TIMEOUT_SECONDS", "2.5")
    assert get_settings().security_primary_timeout_seconds == 2.5
    get_settings.cache_clear()


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_primary_timeout_setting_must_be_a_positive_number(monkeypatch, value):
    get_settings.cache_clear()
    monkeypatch.setenv("SECURITY_PRIMARY_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError, match="SECURITY_PRIMARY_TIMEOUT_SECONDS"):
        get_settings()
    get_settings.cache_clear()


# --- proactive refresh and per-key lock -----------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _provider(clock: Clock) -> SecurityServiceTokenProvider:
    return SecurityServiceTokenProvider(APIM, "modulo-chatbot", "s3cr3t", clock=clock)


def _counting_route(expires_in: int = 900):
    counter = {"n": 0}

    def respond(request):
        counter["n"] += 1
        return httpx.Response(200, json={"accessToken": f"svc-{counter['n']}", "expiresIn": expires_in})

    return respx.post(f"{APIM}/auth/token").mock(side_effect=respond)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
@respx.mock
async def test_token_inside_the_refresh_window_is_served_and_refreshed_once_in_the_background():
    clock = Clock()
    route = _counting_route()
    provider = _provider(clock)
    assert await provider.get_token(scope="a", audience="x") == "svc-1"
    clock.now = 600  # 300 s left: outside the 180 s window (20% of 900)
    assert await provider.get_token(scope="a", audience="x") == "svc-1"
    await _settle()
    assert route.call_count == 1
    clock.now = 750  # 150 s left: inside the window, still valid
    results = [await provider.get_token(scope="a", audience="x") for _ in range(3)]
    assert results == ["svc-1"] * 3  # the caller never waits for the refresh
    await _settle()
    assert route.call_count == 2  # exactly one background refresh
    assert await provider.get_token(scope="a", audience="x") == "svc-2"
    assert route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_short_lived_token_is_still_refreshed_before_it_stops_being_served():
    clock = Clock()
    route = _counting_route(expires_in=100)  # usable until 40 s (100 - 60 s skew), window 50 s
    provider = _provider(clock)
    assert await provider.get_token(scope="a", audience="x") == "svc-1"
    clock.now = 10  # 30 s of usable life left: valid and inside the window
    assert await provider.get_token(scope="a", audience="x") == "svc-1"
    await _settle()
    assert route.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_background_refresh_failure_is_logged_and_the_cached_token_keeps_serving(caplog):
    clock = Clock()
    ok = respx.post(f"{APIM}/auth/token").mock(
        return_value=httpx.Response(200, json={"accessToken": "svc-1", "expiresIn": 900})
    )
    provider = _provider(clock)
    await provider.get_token(scope="a")
    ok.mock(side_effect=httpx.ReadError(""))
    clock.now = 750
    with caplog.at_level(logging.WARNING):
        assert await provider.get_token(scope="a") == "svc-1"
        await _settle()
        assert await provider.get_token(scope="a") == "svc-1"
        await _settle()
    assert "background service token refresh failed" in caplog.text
    assert "ReadError" in caplog.text
    assert "s3cr3t" not in caplog.text
    calls_after_failure = ok.call_count
    await provider.get_token(scope="a")  # cooldown: no new attempt storm
    await _settle()
    assert ok.call_count == calls_after_failure
    # Once the token really expires the synchronous fetch happens (and surfaces the failure).
    clock.now = 900
    with pytest.raises(ModuleUnavailableError):
        await provider.get_token(scope="a")


@pytest.mark.asyncio
@respx.mock
async def test_different_keys_fetch_concurrently():
    both_started = asyncio.Event()
    started: list[str] = []

    async def respond(request):
        body = request.content.decode()
        started.append(body)
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2)  # deadlocks if fetches are serialized
        return httpx.Response(200, json={"accessToken": f"svc-{body}", "expiresIn": 900})

    respx.post(f"{APIM}/auth/token").mock(side_effect=respond)
    provider = _provider(Clock())
    tokens = await asyncio.gather(provider.get_token(scope="a"), provider.get_token(scope="b"))
    assert len(set(tokens)) == 2
    assert len(started) == 2


@pytest.mark.asyncio
@respx.mock
async def test_the_same_key_stays_single_flight():
    release = asyncio.Event()

    async def respond(request):
        await release.wait()
        return httpx.Response(200, json={"accessToken": "svc-1", "expiresIn": 900})

    route = respx.post(f"{APIM}/auth/token").mock(side_effect=respond)
    provider = _provider(Clock())
    pending = [asyncio.create_task(provider.get_token(scope="a", audience="x")) for _ in range(5)]
    await _settle()
    release.set()
    assert await asyncio.gather(*pending) == ["svc-1"] * 5
    assert route.call_count == 1


# --- startup warm-up ------------------------------------------------------------


class _FailingProvider(SecurityServiceTokenProvider):
    def __init__(self) -> None:
        super().__init__(APIM, "modulo-chatbot", "s3cr3t")
        self.calls: list[str | None] = []

    async def get_token(self, *, correlation_id=None, scope=None, audience=None) -> str:
        self.calls.append(scope)
        raise ModuleUnavailableError("security", "ReadError")


@pytest.mark.asyncio
async def test_warm_up_swallows_failures_and_keeps_going(monkeypatch, caplog):
    provider = _FailingProvider()
    monkeypatch.setattr(catalog_module, "_products_auth_provider", lambda settings: provider)
    monkeypatch.setattr(catalog_module, "WARM_UP_INTERVAL_SECONDS", 0.01)
    task = asyncio.create_task(catalog_module.warm_up_service_tokens(_settings()))
    with caplog.at_level(logging.WARNING):
        await asyncio.sleep(0.05)
    assert not task.done()  # failures never end the loop
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set(provider.calls) == set(catalog_module.WARM_UP_SCOPES)
    assert "warm-up failed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [{"products_auth_mode": "public"}, {"modules_mode": "fake"}, {"security_client_secret": ""}],
)
async def test_warm_up_does_nothing_without_real_service_auth(overrides):
    catalog_module._products_token_provider.cache_clear()
    settings = _settings(allow_public_products=True, **overrides)
    await asyncio.wait_for(catalog_module.warm_up_service_tokens(settings), timeout=1)


@pytest.mark.asyncio
@respx.mock
async def test_warm_up_mints_every_catalog_token_once_and_reuses_the_cache(monkeypatch):
    catalog_module._products_token_provider.cache_clear()
    route = _counting_route()
    monkeypatch.setattr(catalog_module, "WARM_UP_INTERVAL_SECONDS", 0.01)
    task = asyncio.create_task(catalog_module.warm_up_service_tokens(_settings()))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert route.call_count == len(catalog_module.WARM_UP_SCOPES)
    catalog_module._products_token_provider.cache_clear()


@pytest.mark.asyncio
async def test_warmup_lifespan_never_fails_startup_and_cancels_tasks_on_shutdown(caplog):
    cancelled = asyncio.Event()

    async def boom() -> None:
        raise RuntimeError("g7 down")

    async def forever() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    module = types.SimpleNamespace(__name__="src.modules.mod_x.module", WARM_UP_TASKS=(boom, forever))
    bare = types.SimpleNamespace(__name__="src.modules.mod_y.module")
    with caplog.at_level(logging.WARNING):
        async with module_warmup_lifespan([module, bare]):
            await asyncio.sleep(0.01)
    assert cancelled.is_set()
    assert "RuntimeError: g7 down" in caplog.text
