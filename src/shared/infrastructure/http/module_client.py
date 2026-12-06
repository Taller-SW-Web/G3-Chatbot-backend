"""Base URL + timeout wiring for an external module client (ADR-0017).

Switching mock<->real is config-only: point `*_BASE_URL` at Prism/respx or the
real module. The typed clients are built on top of this.
"""
from src.shared.infrastructure.config.settings import Settings, get_settings
from src.shared.infrastructure.http.apim import G7_KEEPALIVE_EXPIRY_SECONDS, apim_headers
from src.shared.infrastructure.http.base_client import BaseModuleClient


def provide_module_client(module: str, settings: Settings | None = None) -> BaseModuleClient:
    settings = settings or get_settings()
    wiring = {
        "security": (settings.security_base_url, settings.security_timeout_seconds),
        "products": (settings.products_base_url, settings.products_timeout_seconds),
        "sales": (settings.sales_base_url, settings.sales_timeout_seconds),
        "dispatch": (settings.dispatch_base_url, settings.dispatch_timeout_seconds),
    }
    try:
        base_url, timeout_seconds = wiring[module]
    except KeyError:
        raise ValueError(f"unknown module {module!r} (security/products/sales/dispatch)") from None
    # G7 only: the subscription key and the direct fallback never reach G5/G6/G2.
    is_security = module == "security"
    client = BaseModuleClient(
        base_url=base_url,
        timeout_seconds=timeout_seconds,
        default_headers=apim_headers(settings.security_subscription_key) if is_security else None,
        fallback_base_url=settings.security_fallback_base_url if is_security else None,
        primary_timeout_seconds=settings.security_primary_timeout_seconds if is_security else None,
        keepalive_expiry=G7_KEEPALIVE_EXPIRY_SECONDS if is_security else None,
    )
    client.module = module
    client.unavailable_on_429 = is_security
    return client


__all__ = ["provide_module_client"]
