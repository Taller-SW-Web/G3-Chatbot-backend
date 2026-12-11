"""Secrets in Settings must never appear in its repr (logs, tracebacks, debuggers)."""

import dataclasses

import pytest

from src.shared.infrastructure.config.settings import Settings

SECRET_FIELDS = (
    "gateway_shared_secret",
    "llm_api_key",
    "security_subscription_key",
    "security_client_secret",
    "smtp_password",
    "email_api_key",
    "rabbitmq_url",
    "phone_otp_secret",
    "supabase_service_key",
    "attachment_signing_secret",
)


@pytest.mark.parametrize("name", SECRET_FIELDS)
def test_secret_field_is_excluded_from_repr(name: str) -> None:
    value = f"leak-canary-{name}"
    settings = Settings(**{name: value})

    assert value not in repr(settings)
    assert f"{name}=" not in repr(settings)


def test_every_secret_field_exists_and_is_marked_repr_false() -> None:
    fields = {f.name: f for f in dataclasses.fields(Settings)}

    for name in SECRET_FIELDS:
        assert name in fields, f"unknown secret field {name}"
        assert fields[name].repr is False, f"{name} must declare repr=False"
