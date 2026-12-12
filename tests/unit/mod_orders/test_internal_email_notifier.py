"""Internal feedback e-mail (SPEC-24): delivery shape and idempotency key."""
import pytest

from src.modules.mod_orders.adapters.internal_email_notifier import InternalEmailNotifier


class FakeSender:
    def __init__(self):
        self.sent = []

    async def send(self, message):
        self.sent.append(message)


PAYLOAD = {
    "suggestion_id": "7aad10ab-dd00-722a-b72c-e729129621dd",
    "tipo": "SUGGESTION",
    "titulo": "Un título",
    "descripcion": "Una descripción",
    "correo": "ana@example.com",
}


@pytest.mark.asyncio
async def test_internal_notifier_reuses_the_suggestion_idempotency_key():
    sender = FakeSender()
    notifier = InternalEmailNotifier(sender, "inbox@example.com")

    await notifier.send(PAYLOAD)
    await notifier.send(PAYLOAD)

    assert [m.idempotency_key for m in sender.sent] == [
        "feedback:7aad10ab-dd00-722a-b72c-e729129621dd",
        "feedback:7aad10ab-dd00-722a-b72c-e729129621dd",
    ]
    assert sender.sent[0].to == "inbox@example.com"


@pytest.mark.asyncio
async def test_internal_notifier_omits_the_key_without_a_suggestion_id():
    sender = FakeSender()
    notifier = InternalEmailNotifier(sender, "inbox@example.com")

    await notifier.send({**PAYLOAD, "suggestion_id": None})

    assert sender.sent[0].idempotency_key is None
