# `mod-postventa` — Postventa

- **Owner:** @Taller-SW-Web/chatbot
- **Backend:** paquete `mod_postventa`, `basePath` `/devoluciones`, `/reclamos`, `/evidencias`, `/pedidos/{id}/csat`
- **Frontend:** carpeta `mod-postventa`, rutas `[/devolucion]`, `[/reclamo]`
- **Depende de:** `mod-orders` (solo por `public.py`)
- **Contrato:** `docs/openapi.json`, tag `mod-postventa`.

## Responsabilidad

Devoluciones, reclamos, carga de evidencias y encuesta CSAT contra G5 M2
Postventa, con idempotencia local por cliente (`claim_ref`, `return_ref`),
validación de propiedad del pedido en Ventas y elegibilidad de la devolución
(estado `ENTREGADO`, 7 días y evidencia). **No** anula pedidos ni reembolsa.

## Superficie pública

| Tipo | Archivo | Qué expone |
|---|---|---|
| Backend | `public.py` | `PostventaService`, `provide_postventa_service`, `PostventaPort`, `PostventaError`, los DTO de detalle y las etiquetas de estado (`map_claim_status_label`, `map_return_status_label`, `OPEN_CLAIM_STATES`) que `mod-chat` usa en los bloques |
| Frontend | `public.ts` | Tipos de devolución, reclamo y CSAT |

Registra además la capacidad `postventa_draft_purge` (job periódico de borradores
vencidos, ejecutado por `outbox_worker_lifespan`) para no acoplar `src/shared/`
al módulo.

## Rutas

| Método | Ruta | Caso de uso |
|---|---|---|
| POST | `/api/v1/evidencias` | `PostventaService.upload_evidence` |
| POST | `/api/v1/devoluciones` | `PostventaService.create_return` |
| GET | `/api/v1/devoluciones` | `PostventaService.list_returns` |
| GET | `/api/v1/devoluciones/{devolucion_id}` | `PostventaService.get_return` |
| POST | `/api/v1/reclamos` | `PostventaService.create_claim` |
| GET | `/api/v1/reclamos` | `PostventaService.list_claims` |
| GET | `/api/v1/reclamos/{codigo}` | `PostventaService.get_claim` |
| POST | `/api/v1/pedidos/{pedido_id}/csat` | `PostventaService.create_csat` |

Los listados `GET /devoluciones` y `GET /reclamos` aceptan `page` con
`1 <= page <= 1000` y `pageSize` hasta 50; una página fuera de rango responde
`400 VALIDACION` sin consultar la base ni G5 M2 (#255).

## Idempotencia por cliente (SPEC-19/21, SEC-02)

`Idempotency-Key` se resuelve por `(customer_id, clave)`: el replay solo
devuelve la referencia del **mismo** cliente. Si la clave pertenece a otro
cliente, la respuesta es `404 RECURSO_NO_ENCONTRADO` (idéntica a una clave
desconocida, sin ids ni estado ajenos) y no se llama a G5 M2 ni a Ventas (#286).
La unicidad de `return_ref.idempotency_key` / `claim_ref.idempotency_key` sigue
siendo global en la base; el filtro de pertenencia se aplica antes de guardar.

## Elegibilidad de la devolución (SPEC-21 Req. 1, 2 y 4)

`POST /devoluciones` aplica la doble barrera **antes** de llamar a G5 M2:

| Caso | Respuesta | G5 |
|---|---|---|
| Pedido ajeno o inexistente | `404 RECURSO_NO_ENCONTRADO` | no se llama |
| Pedido que no está `ENTREGADO` | `409 PEDIDO_NO_ENTREGADO` | no se llama |
| Entrega con más de 7 días naturales | `400 PLAZO_VENCIDO` | no se llama |
| Motivo `PRODUCTO_DEFECTUOSO` sin evidencia | `400 EVIDENCIA_REQUERIDA` | no se llama |

La propiedad se comprueba con `get_customer_order` y el token del titular (igual
que en reclamos). La fecha de entrega sale del hito `ENTREGADO` de
`historialEstados` (alias `historial` en los fakes); si Ventas no publica una
fecha utilizable, el canal no bloquea y G5 sigue aplicando su propio plazo. El
replay con la misma `Idempotency-Key` devuelve la constancia existente sin
revalidar. Las reglas puras viven en `domain/return_eligibility.py`.

## Duplicados (SPEC-19/21)

Antes de crear un reclamo o una devolución se consulta el listado real del
cliente (`/me`). Si hay otro **abierto** del mismo pedido + motivo (devolución:
también las mismas líneas), responde `409 RECLAMO_DUPLICADO` /
`409 DEVOLUCION_DUPLICADA` con el código y estado existentes. El cliente puede
reintentar con `forzar: true` para registrar igual; `forzar` no se envía a G5.
Un caso ya `ATENDIDO`/`DERIVADO` (o `RECHAZADA`/`COMPLETADA`) no es duplicado.

El listado se recorre **página por página** (50 por página) hasta agotarlo; un
duplicado en la posición 51 también responde `409`. Si G5 falla o expira, la
creación continúa (fail-open, SPEC-19/21) y se registra un `warning` con el
`correlation_id`; el cliente no ve un error de duplicados.

## Evidencias y borradores (SPEC-19/21)

- `POST /evidencias` aplica el tope de 5 MB **antes** de materializar el archivo
  (`read_upload_limited` de `shared.infrastructure.http.uploads`): con
  `UploadFile.size` se rechaza sin leer; sin tamaño declarado, la lectura por
  bloques aborta al superar el tope. La respuesta sigue siendo
  `400 EVIDENCIA_INVALIDA` (SEC-06, #289).
- Al registrar una devolución, las evidencias subidas en esa solicitud se ligan
  a `return_ref.return_id` en la **misma unidad de trabajo** (`evidence.return_id`)
  mediante `EvidencePostgresAdapter.asociar_devolucion`.
- Los borradores de reclamo y devolución viven en `conversation.context`
  (`postventaClaimDraft`, `postventaReturnDraft`) y expiran a las 24 h. El
  servicio los persiste cuando el caso de uso recibe `conversation_id`
  (`save_*_draft`), los recupera (`get_*_draft`) y los borra al registrar.
  `POST /devoluciones` y `POST /reclamos` aceptan `conversacionId` opcional
  (UUID) para ubicar el borrador; **no se reenvía a G5**.
- `python -m src.modules.mod_postventa.jobs.purge_drafts` borra las referencias
  de evidencia de borradores sin enviar con más de 24 h y las claves
  `postventaReturnDraft` / `postventaClaimDraft` vencidas de
  `conversation.context`. El archivo en Ventas no se toca.
- En producción la purga corre sola: el módulo registra la capacidad
  `postventa_draft_purge` y `outbox_worker_lifespan` la ejecuta cada
  `POSTVENTA_DRAFT_PURGE_INTERVAL_SECONDS` (por defecto 3600 s, mínimo 60) con
  `OUTBOX_WORKER_ENABLED=true`. No hay cron externo. La corrida es idempotente y
  deja un log `postventa_draft_purge_completed evidence=<n> context=<n>
  correlation_id=<uuid>`; los fallos se registran sin tumbar el worker.
- El comando `python -m ...purge_drafts` queda para operación o verificación
  manual con la misma implementación (`DraftPurgeService`).

## CSAT (SPEC-24)

`POST /pedidos/{id}/csat` sigue delegando en Ventas y ahora marca
`order_ref.csat_sent` cuando Ventas responde 201 o `409 CSAT_ALREADY_SUBMITTED`,
para no volver a mostrar el bloque de calificación. Solo actualiza si existe
una fila local de `order_ref` para el pedido.

## Dependencias externas

- **G5 M2 Postventa** `POST /devoluciones`, `POST /reclamos`, `POST /csat`,
  `POST /devoluciones/evidencias/upload` con el token del titular.
- **G5 Ventas** solo para probar propiedad del pedido (`provide_sales_port`,
  reexportado por `mod-orders.public`).

## Pruebas

- Unitarias: `tests/unit/mod_postventa/`
- Integración: `tests/integration/mod_postventa/`
- Contrato: endpoint ↔ `docs/openapi.json` (tag `mod-postventa`)

## Reglas

- No importar `domain/`, `application/` ni `adapters/` de otro módulo.
- No tocar `shared/` sin label `cross-modulo`.
- Un PR de este módulo no modifica archivos de otro `mod-*`.
