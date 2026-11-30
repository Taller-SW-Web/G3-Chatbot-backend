"""In-memory e-mail sender (SPEC-16): tests, and local runs without SMTP_HOST.

Keeps every accepted message in `sent` and logs only the **masked** recipient:
the full address is personal data and must never reach the platform logs
(SEC-05, issue #288). `fail_times` makes the next N sends raise
`EmailDeliveryError`, to exercise the retries.
"""
import logging

from src.modules.mod_orders.ports.email_sender_port import EmailDeliveryError, EmailMessage
from src.shared.domain.masking import mask_email

logger = logging.getLogger(__name__)


class FakeEmailSender:
    def __init__(self, fail_times: int = 0):
        self.sent: list[EmailMessage] = []
        self.calls = 0
        self.fail_times = fail_times

    async def send(self, message: EmailMessage) -> None:
        self.calls += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise EmailDeliveryError("fake SMTP unavailable")
        self.sent.append(message)
        # SEC-05: masked recipient only; the subject is rendered from customer
        # data and adds nothing to the log, so it is not logged either.
        logger.info(
            "FakeEmailSender: mensaje aceptado para %s (no entregado)", mask_email(message.to)
        )
