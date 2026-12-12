"""Customer OTP delivery over e-mail (SPEC-04), reusing SPEC-16's sender.

Railway Hobby has no outbound SMTP and the team has no SMS provider, so the
local phone-verification OTP is delivered to the customer's profile e-mail
when `PHONE_OTP_CHANNEL=email`. The code never appears in logs: this adapter
only passes it to the provider.
"""
from src.modules.mod_orders.ports.email_sender_port import EmailMessage, EmailSenderPort

SUBJECT = "Tu código de verificación de Botleta"


class OtpEmailNotifier:
    def __init__(self, sender: EmailSenderPort, *, ttl_minutes: int = 5):
        self._sender = sender
        self._ttl_minutes = max(1, int(ttl_minutes))

    async def enviar(self, destino: str, codigo: str) -> None:
        """Deliver one 6-digit OTP to `destino`; raises when the provider rejects it."""
        text = (
            f"Tu código de verificación de Botleta es: {codigo}\n\n"
            f"Vence en {self._ttl_minutes} minutos. "
            "Si no lo solicitaste, ignora este correo."
        )
        html = (
            "<p>Tu código de verificación de Botleta es:</p>"
            f'<p style="font-size:28px;font-weight:700;letter-spacing:6px;">{codigo}</p>'
            f"<p>Vence en {self._ttl_minutes} minutos. "
            "Si no lo solicitaste, ignora este correo.</p>"
        )
        await self._sender.send(
            EmailMessage(to=destino, subject=SUBJECT, html=html, text=text)
        )
