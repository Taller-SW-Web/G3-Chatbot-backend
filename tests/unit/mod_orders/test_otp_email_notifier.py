"""OTP e-mail adapter (SPEC-04): destination, code and expiry, no logging."""
import pytest

from src.modules.mod_orders.adapters.otp_email_notifier import OtpEmailNotifier


class FakeSender:
    def __init__(self):
        self.sent = []

    async def send(self, message):
        self.sent.append(message)


@pytest.mark.asyncio
async def test_otp_email_notifier_sends_the_code_to_the_profile_address():
    sender = FakeSender()
    notifier = OtpEmailNotifier(sender, ttl_minutes=5)

    await notifier.enviar("ana@example.com", "123456")

    message = sender.sent[0]
    assert message.to == "ana@example.com"
    assert "123456" in message.text and "123456" in message.html
    assert "5 minutos" in message.text
    assert message.idempotency_key is None
