"""`FakeEmailSender` never logs the full recipient (SEC-05, issue #288).

`EMAIL_MODE=fake` is an accepted production setting, so every queued
confirmation goes through this adapter: the log must keep only a masked
address (or the order id), never the personal data.
"""
import logging
import re

import anyio

from src.modules.mod_orders.adapters.fake_email_sender import FakeEmailSender
from src.modules.mod_orders.ports.email_sender_port import EmailMessage

FULL_EMAIL = "maria.quispe@ejemplo.com"
SUBJECT = "Confirmamos tu pedido PED-2026-00001"
MESSAGE = EmailMessage(to=FULL_EMAIL, subject=SUBJECT, html="<p>hola</p>", text="hola")
LOGGER = "src.modules.mod_orders.adapters.fake_email_sender"


def test_fake_sender_keeps_the_message_and_logs_only_the_masked_address(caplog):
    sender = FakeEmailSender()

    with caplog.at_level(logging.INFO, logger=LOGGER):
        anyio.run(sender.send, MESSAGE)

    # The in-memory delivery still works (the acceptance flow is unchanged).
    assert sender.sent == [MESSAGE]
    assert sender.calls == 1

    # The full address never reaches the logs; only `m**********e@ejemplo.com`.
    assert FULL_EMAIL not in caplog.text
    assert "maria.quispe" not in caplog.text
    assert re.search(r"m\*+e@ejemplo\.com", caplog.text), caplog.text
    # The subject is rendered from customer data, so it is not logged either.
    assert SUBJECT not in caplog.text


def test_fake_sender_failure_logs_nothing_about_the_recipient(caplog):
    sender = FakeEmailSender(fail_times=1)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        try:
            anyio.run(sender.send, MESSAGE)
        except Exception:  # noqa: BLE001 - EmailDeliveryError is retried upstream
            pass

    assert sender.sent == []
    assert FULL_EMAIL not in caplog.text
