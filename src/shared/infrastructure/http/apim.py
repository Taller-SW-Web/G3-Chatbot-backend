"""Azure API Management subscription key for G7 Seguridad.

Only G7 clients attach it (G5/G6/G2 never see it). The value is a secret:
callers must not log it or put it in exception messages.
"""

SUBSCRIPTION_KEY_HEADER = "Ocp-Apim-Subscription-Key"


def apim_headers(subscription_key: str | None) -> dict[str, str]:
    """`{header: key}` when a key is configured, otherwise no extra headers."""
    key = (subscription_key or "").strip()
    return {SUBSCRIPTION_KEY_HEADER: key} if key else {}
