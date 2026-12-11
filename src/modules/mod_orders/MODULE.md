# `mod-orders` — Pedidos y seguimiento

- **Owner:** @Taller-SW-Web/chatbot
- **Backend:** paquete `mod_orders`, `basePath` `/pedidos`
- **Frontend:** carpeta `mod-orders`, rutas `[/pedidos]`, `[/pedidos/[tab]]`, `[/seguimiento]`
- **Depende de:** `mod-checkout` (solo por `public.py`)
- **Contrato:** `docs/openapi.json`, tag `mod-orders`.

## Responsabilidad

Listado y detalle de pedidos del cliente, seguimiento con G2 Despacho y
reenvío de la confirmación por correo (SPEC-16..18). **No** crea pedidos
(`mod-checkout`) ni gestiona devoluciones o reclamos (`mod-postventa`).

## Superficie pública

| Tipo | Archivo | Qué expone |
|---|---|---|
| Backend | `public.py` | `OrdersService`, `provide_orders_service`, `NotificationService`/`NotificationError`, `map_order_status_label`, `sanitize_tracking_payload`, `cancellation_message` |
| Frontend | `public.ts` | Tipos de pedido, seguimiento e hitos |

`provide_sales_port`, `provide_checkout_snapshot` y `provide_confirmation_outbox`
se reutilizan desde `mod-checkout.public` (dependencia declarada). El snapshot es
el único acceso a `order_ref`/`checkout`/`payment_attempt`; el despacho se
resuelve por la capacidad `dispatch_port`.

## Rutas

| Método | Ruta | Caso de uso |
|---|---|---|
| GET | `/api/v1/pedidos` | `OrdersService.list_orders` |
| GET | `/api/v1/pedidos/{pedido_id}` | `OrdersService.get_order_detail` |
| GET | `/api/v1/pedidos/{pedido_id}/seguimiento` | `OrdersService.get_order_tracking` |
| POST | `/api/v1/pedidos/{pedido_id}/reenviar-confirmacion` | `OrdersService.resend_confirmation` |

`GET /pedidos` acepta `page` con `1 <= page <= 1000` y `pageSize` hasta 50; una
página fuera de rango responde `400 VALIDACION` sin consultar la base ni G5
(#255).

## Dependencias externas

- **G5 Ventas** `GET /pedidos/me`, `GET /pedidos/{id}` con el token del titular.
- **G2 Despacho** `GET /seguimientos/pedidos/{id}` con service token, vía
  capacidad `dispatch_port`.
- **Proveedor de correo**: `EMAIL_MODE=api` envía JSON por HTTPS a un endpoint
  compatible con Resend (`EMAIL_API_URL`, por defecto
  `https://api.resend.com/emails`) con `EMAIL_API_KEY` y remitente verificado
  (`EMAIL_API_FROM` o `SMTP_FROM`). Es la opción de producción en Railway Hobby,
  que bloquea el SMTP saliente (#356). `EMAIL_MODE=smtp` + `SMTP_HOST` sigue
  disponible (plan Pro o local); `EMAIL_MODE=fake` usa el `FakeEmailSender` en
  memoria. Producción sin transporte falla al arrancar salvo `fake` explícito;
  `/health` publica el modo efectivo. Los fallos HTTP/red se convierten en
  `EmailDeliveryError` y conservan los reintentos 1/5/15 min; la API key y el
  destinatario completo nunca se registran.
- Tabla `notification` (propia); `order_ref`/`checkout`/`payment_attempt` y el
  outbox se leen/escriben a través de `mod-checkout.public`.

## Capacidades que registra

| Capacidad | Consumidor | Motivo |
|---|---|---|
| `order_confirmation` | worker de outbox (tras `nuevoEstado: PAGADO` de G5) | el correo de confirmación pertenece a este módulo |
| `feedback_notifier` | worker de outbox | correo interno de sugerencias/bugs (SPEC-24), mismo `EmailSender` |

## Retroalimentación (SPEC-24)

- `POST /sugerencias` (en `mod-chat`) encola `SEND_FEEDBACK_EMAIL`; el worker lo
  entrega a la bandeja `FEEDBACK_INBOX_EMAIL` con el `EmailSender` de SPEC-16.
- El detalle de pedido incluye `csatEnviado` leído de `order_ref.csat_sent`
  (solo si existe la fila local), para que el frontend no repita la encuesta.
- El detalle proyecta `pago` (`subtotal`, `descuentoCupon`, `costoEnvio`,
  `total`, `moneda`, `metodoPago`, `estado`, `codigoCupon`) tal como lo publica
  G5; los campos nulos no se inventan (backend#361).

## Transporte de correo (SPEC-16)

| `EMAIL_MODE` | Adaptador | Uso |
|---|---|---|
| `api` | `ApiEmailSender` (`adapters/api_email_adapter.py`) | Producción en Railway Hobby: JSON por HTTPS al proveedor (Resend por defecto). Requiere `EMAIL_API_KEY` y `EMAIL_API_FROM` o `SMTP_FROM`. |
| `smtp` | `SmtpEmailSender` | Plan Pro de Railway o local; requiere `SMTP_HOST` (587 + STARTTLS). |
| `fake` | `FakeEmailSender` | Tests y desarrollo; no entrega nada. |

Los 4xx/5xx/timeouts del proveedor se convierten en `EmailDeliveryError` para
conservar los reintentos del outbox (1, 5 y 15 min). La API key nunca se
registra y el destinatario se enmascara. Activación en Railway: definir las
`EMAIL_*` en el servicio API (y en el consumidor si `OUTBOX_DISPATCH_MODE=broker`),
verificar el remitente/dominio en el proveedor y **redesplegar**; comprobar con
`GET /health` (`emailMode: "api"`) y `python scripts/verify_email.py --to ...`.
Detalle operativo en `docs/entorno.md` §"Correo de confirmación".

## Pruebas

- Unitarias: `tests/unit/mod_orders/`
- Integración: `tests/integration/mod_orders/`
- Contrato: endpoint ↔ `docs/openapi.json` (tag `mod-orders`)

## Reglas

- No importar `domain/`, `application/` ni `adapters/` de otro módulo.
- No tocar `shared/` sin label `cross-modulo`.
- Un PR de este módulo no modifica archivos de otro `mod-*`.
