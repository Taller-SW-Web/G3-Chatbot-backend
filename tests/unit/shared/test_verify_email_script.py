"""`scripts/verify_email.py`: refuses the fake mode and masks the recipient, no network."""
import pytest

from scripts import verify_email
from src.shared.domain.masking import mask_email
from src.shared.infrastructure.config.settings import get_settings

FULL_EMAIL = "persona@ejemplo.com"
EMAIL_ENV = (
    "APP_ENV",
    "EMAIL_MODE",
    "SMTP_HOST",
    "EMAIL_API_URL",
    "EMAIL_API_KEY",
    "EMAIL_API_FROM",
)


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch):
    for name in EMAIL_ENV:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_fake_mode_refuses_to_send(capsys):
    get_settings.cache_clear()

    assert verify_email.main(["--to", FULL_EMAIL]) == 2

    captured = capsys.readouterr()
    assert "EMAIL_MODE=fake" in captured.err
    assert FULL_EMAIL not in captured.out + captured.err


def test_success_masks_the_recipient(monkeypatch, capsys):
    class Recorder:
        def __init__(self):
            self.sent = []

        async def send(self, message):
            self.sent.append(message)

    recorder = Recorder()
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("EMAIL_MODE", "api")
    monkeypatch.setenv("EMAIL_API_KEY", "re_test_key")
    monkeypatch.setenv("EMAIL_API_FROM", "Botleta <no-reply@botleta.pe>")
    monkeypatch.setattr(
        "src.modules.mod_orders.module.provide_email_sender", lambda settings: recorder
    )

    assert verify_email.main(["--to", FULL_EMAIL]) == 0

    captured = capsys.readouterr()
    assert len(recorder.sent) == 1
    assert recorder.sent[0].to == FULL_EMAIL
    assert FULL_EMAIL not in captured.out + captured.err
    assert mask_email(FULL_EMAIL) in captured.out
