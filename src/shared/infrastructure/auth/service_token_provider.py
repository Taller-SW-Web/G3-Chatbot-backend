"""Seguridad service token provider (A3, `/auth/token` client_credentials).

The chatbot authenticates as `modulo-chatbot` for privileged operations
(introspection before payment). Tokens are cached in memory until shortly
before `expiresIn`, so concurrent calls reuse one credential instead of
hammering Seguridad. Real credentials arrive in Hito 4; until then the mock
answers the same shape.
"""
import asyncio
import logging
import time
from typing import Any

import httpx

from src.shared.domain.module_errors import ModuleUnavailableError
from src.shared.infrastructure.http.apim import apim_headers
from src.shared.infrastructure.http.base_client import BaseModuleClient, describe_transport_error
from src.shared.infrastructure.http.security_client import parse_security_body

logger = logging.getLogger(__name__)

# Renew a little early so a token never expires mid-request.
CLOCK_SKEW_SECONDS = 60
# A still-valid token is refreshed in the background once it is inside this window
# before expiry: 20% of its lifetime, at least 120 s, never more than half of it.
REFRESH_WINDOW_RATIO = 0.2
REFRESH_WINDOW_MIN_SECONDS = 120.0
# After a failed background refresh, wait before the next request may start another.
REFRESH_RETRY_COOLDOWN_SECONDS = 30.0
# Primary-attempt budget for background refreshes: nobody waits on them, so they can
# outlast a cold start of the G7 gateway (APIM Consumption tier, ~10 s) instead of
# closing at the short foreground budget and falling back.
BACKGROUND_REFRESH_TIMEOUT_SECONDS = 15.0

TokenKey = tuple[str | None, str | None]


class SecurityServiceTokenProvider(BaseModuleClient):
    module = "security"
    unavailable_on_429 = True

    def __init__(
        self,
        base_url: str,
        client_id: str,
        client_secret: str,
        timeout_seconds: float = 5.0,
        client: httpx.AsyncClient | None = None,
        clock=time.monotonic,
        subscription_key: str | None = None,
        fallback_base_url: str | None = None,
        primary_timeout_seconds: float | None = None,
        keepalive_expiry: float | None = None,
    ):
        if not client_secret.strip():
            raise ValueError(
                "SECURITY_CLIENT_SECRET is required: set it in the environment "
                "(see .env.template); there is no code default."
            )
        super().__init__(
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            client=client,
            default_headers=apim_headers(subscription_key),
            fallback_base_url=fallback_base_url,
            primary_timeout_seconds=primary_timeout_seconds,
            keepalive_expiry=keepalive_expiry,
        )
        self.client_id = client_id
        self.client_secret = client_secret
        self._clock = clock
        # One cache entry per (scope, audience); a token minted for one module
        # must never be served to a call for another.
        self._tokens: dict[TokenKey, tuple[str, float]] = {}
        self._lifetimes: dict[TokenKey, float] = {}
        # One lock per key: different scopes fetch concurrently, one key stays single-flight.
        self._locks: dict[TokenKey, asyncio.Lock] = {}
        self._refreshing: dict[TokenKey, asyncio.Task] = {}
        # Provider-wide gate: one background refresh in flight at a time (APIM times out
        # on concurrent /auth/token bursts). Created lazily per running event loop.
        self._refresh_gate: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        self._refresh_retry_at: dict[TokenKey, float] = {}

    def invalidate(self, rejected_token: str | None = None) -> None:
        """Drop the rejected token only; do not discard a newer one refreshed by another request."""
        if rejected_token is None:
            self._tokens.clear()
            return
        for key in [k for k, (token, _) in self._tokens.items() if token == rejected_token]:
            del self._tokens[key]

    async def get_token(
        self,
        *,
        correlation_id: str | None = None,
        scope: str | None = None,
        audience: str | None = None,
    ) -> str:
        key: TokenKey = (scope or None, audience or None)
        cached = self._tokens.get(key)
        if cached and self._is_valid(cached):
            if self._in_refresh_window(key, cached):
                self._start_background_refresh(key, cached[1])
            return cached[0]
        async with self._lock(key):
            # Another caller may have refreshed this key while we waited for the lock.
            cached = self._tokens.get(key)
            if cached and self._is_valid(cached):
                return cached[0]
            return await self._fetch(key, correlation_id)

    def _lock(self, key: TokenKey) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    def _refresh_lock(self) -> asyncio.Lock:
        """Provider-wide refresh lock, rebuilt when the event loop changes (process-wide provider)."""
        loop = asyncio.get_running_loop()
        if self._refresh_gate is None or self._refresh_gate[0] is not loop:
            self._refresh_gate = (loop, asyncio.Lock())
        return self._refresh_gate[1]

    def _is_valid(self, entry: tuple[str, float]) -> bool:
        return self._clock() < entry[1] - CLOCK_SKEW_SECONDS

    def _in_refresh_window(self, key: TokenKey, entry: tuple[str, float]) -> bool:
        lifetime = self._lifetimes.get(key, 0.0)
        window = min(max(lifetime * REFRESH_WINDOW_RATIO, REFRESH_WINDOW_MIN_SECONDS), lifetime / 2)
        # Measured from the usable expiry (minus clock skew), so short-lived tokens still
        # get a proactive refresh before _is_valid stops serving them.
        return entry[1] - CLOCK_SKEW_SECONDS - self._clock() <= window

    def _start_background_refresh(self, key: TokenKey, stale_expiry: float) -> None:
        """At most one refresh task per key; failures are logged, never raised."""
        pending = self._refreshing.get(key)
        if pending is not None and not pending.done():
            return
        if self._clock() < self._refresh_retry_at.get(key, float("-inf")):
            return
        task = asyncio.create_task(self._refresh_in_background(key, stale_expiry))
        self._refreshing[key] = task
        task.add_done_callback(lambda done: self._refreshing.get(key) is done and self._refreshing.pop(key, None))

    async def _refresh_in_background(self, key: TokenKey, stale_expiry: float) -> None:
        try:
            # Gate first, key lock second: the cached-token check below runs once the
            # gate is ours, so a queued refresh sees any token renewed while it waited.
            async with self._refresh_lock(), self._lock(key):
                cached = self._tokens.get(key)
                if cached is None or cached[1] != stale_expiry:
                    return  # refreshed (or invalidated) meanwhile
                await self._fetch(key, None, primary_timeout=BACKGROUND_REFRESH_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._refresh_retry_at[key] = self._clock() + REFRESH_RETRY_COOLDOWN_SECONDS
            logger.warning(
                "module=%s background service token refresh failed (%s); the cached token stays in use",
                self.module,
                describe_transport_error(exc),
            )

    async def _fetch(
        self, key: TokenKey, correlation_id: str | None, primary_timeout: float | None = None
    ) -> str:
        """Mint a token for `key` and cache it. Callers hold the key's lock."""
        scope, audience = key
        now = self._clock()
        data = {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        if scope:
            data["scope"] = scope
        if audience:
            data["audience"] = audience
        response = await self._request(
            "POST",
            "/auth/token",
            data=data,
            correlation_id=correlation_id,
            primary_timeout=primary_timeout,
        )
        body = self._parse_token(response)
        token = body.get("accessToken") or body.get("access_token")
        expires_in = float(body.get("expiresIn") or body.get("expires_in") or 900)
        if not token:
            raise ModuleUnavailableError(
                self.module, "service token response has no access token"
            )
        self._tokens[key] = (str(token), now + expires_in)
        self._lifetimes[key] = expires_in
        self._refresh_retry_at.pop(key, None)
        return str(token)

    def _parse_token(self, response: httpx.Response) -> dict[str, Any]:
        if not response.content:
            return {}
        try:
            body = response.json()
        except ValueError as exc:
            raise ModuleUnavailableError(
                self.module, f"invalid JSON body: {exc}"
            ) from exc
        parsed = parse_security_body(self.module, response.status_code, body)
        return self.normalize_code(parsed) if isinstance(parsed, dict) else {}
