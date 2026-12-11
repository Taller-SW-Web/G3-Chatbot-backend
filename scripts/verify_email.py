"""Send one test e-mail through the configured `EmailSender` (SPEC-16, backend#356).

Uses the same settings and adapter as the API/consumer, so it is the fastest way
to confirm `EMAIL_MODE=api` in Railway before running a real purchase:

    EMAIL_MODE=api \
    EMAIL_API_KEY=re_... \
    EMAIL_API_FROM="Botleta <no-reply@tu-dominio.pe>" \
    python scripts/verify_email.py --to persona@ejemplo.com

Locally it also reads `.env` (python-dotenv). Exit codes: 0 accepted by the
provider, 1 delivery error, 2 missing configuration or `EMAIL_MODE=fake`.
The API key is never printed and the recipient is masked in the output; this
script sends a real message, so only run it with credentials you own.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]

SUBJECT = "Prueba de correo de Botleta"
HTML = "<p>Este es un correo de prueba de Botleta. Si lo ves, el envío funciona.</p>"
TEXT = "Este es un correo de prueba de Botleta. Si lo ves, el envío funciona."


def main(argv: list[str] | None = None) -> int:
    # `python scripts/...` puts scripts/ on sys.path; the repo root must win.
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from src.modules.mod_orders.module import provide_email_sender
    from src.modules.mod_orders.ports.email_sender_port import EmailDeliveryError, EmailMessage
    from src.shared.domain.masking import mask_email
    from src.shared.infrastructure.config.settings import get_settings

    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--to", required=True, help="destinatario real de la prueba")
    parser.add_argument("--subject", default=SUBJECT)
    args = parser.parse_args(argv)

    try:
        settings = get_settings()
    except ValueError as exc:
        # Settings refuses EMAIL_MODE=api without URL/key/sender; do not echo secrets.
        print(f"Configuración de correo inválida: {exc}", file=sys.stderr)
        return 2
    if settings.email_mode == "fake":
        print(
            "EMAIL_MODE=fake: no se envía nada. Configura EMAIL_MODE=api con "
            "EMAIL_API_KEY y EMAIL_API_FROM, o EMAIL_MODE=smtp con SMTP_HOST.",
            file=sys.stderr,
        )
        return 2

    message = EmailMessage(
        to=args.to,
        subject=args.subject,
        html=HTML,
        text=TEXT,
    )
    try:
        asyncio.run(provide_email_sender(settings).send(message))
    except EmailDeliveryError as exc:
        # The error never carries the API key or the full recipient.
        print(f"El proveedor rechazó el correo: {exc}", file=sys.stderr)
        return 1

    print(
        f"Correo aceptado por el proveedor para {mask_email(args.to)} "
        f"(EMAIL_MODE={settings.email_mode})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
