# Runbook: API Management Kong Konnect + Kong Gateway 3.9 en Railway (ADR-0031, H5-G2, #323)

Este runbook describe cómo desplegar **Kong Gateway 3.9** (imagen `kong/kong-gateway:3.9` en modo Free)
delante del backend FastAPI en Railway en dos modos intercambiables por variable de entorno:

- **`GATEWAY_MODE=konnect` (producción — API Management completo):** conecta el contenedor en
  Railway como **Data Plane híbrido (mTLS)** al Control Plane gestionado de **Kong Konnect**
  (Control Plane visual, Developer Portal con `docs/openapi.json`, gestión de consumidores/API Keys
  y Analytics en tiempo real).
- **`GATEWAY_MODE=dbless` (default — CI, local y rollback inmediato):** lee la configuración
  declarativa desde `gateway/kong.yml.template` sin depender de Konnect.

## 1. Arquitectura

```text
                  ┌──────────────────────────────────────┐
                  │   Kong Konnect (Cloud Control Plane) │
                  │  • Gateway Manager (rutas/plugins)   │
                  │  • Developer Portal (OpenAPI v1)     │
                  │  • Consumers & API Keys              │
                  │  • Analytics en vivo                 │
                  └──────────────────▲───────────────────┘
                                     │ sync config + telemetría (mTLS)
                                     ▼
Navegador → Vercel (Next.js /api/* via API_PROXY_TARGET)
         → Railway · Servicio Kong Gateway 3.9 (Data Plane, TLS público)
         → Railway · Servicio Backend FastAPI (red privada *.railway.internal)
```

- Configuración declarativa: `gateway/kong.yml.template` (renderizada al arrancar
  por `gateway/entrypoint.sh`).
- `KONG_DATABASE=off` y `KONG_ADMIN_LISTEN=off` (sin base de datos ni Admin API
  expuesta).
- Streaming SSE (ADR-0021): la ruta `POST /api/v1/chat/conversaciones/*/mensajes`
  desactiva `response_buffering` y fija `read_timeout: 90000` ms.
- Trazabilidad: añade `X-Request-ID` (`correlation-id`) y `X-Gateway: kong`
  (`response-transformer`).
- Publicación de OpenAPI (H5-G3): expone `GET /openapi.json`, `GET /docs` y
  `GET /redoc` a través del gateway (60 req/min por IP).
- Rate limiting perimetral (H5-G3): aplica `rate-limiting` (`policy: local`,
  `limit_by: ip`, cabeceras `RateLimit-*` y `Retry-After`) como defensa en
  profundidad sin retirar `rate_limiter.py` del backend (`application/problem+json`
  conservado):
  - Global `/api/v1`: `120/min`
  - `POST /api/v1/sesion/login`: `15/min`
  - `POST /api/v1/sesion/registro`: `5/min`, `30/hora`
  - `POST /api/v1/chat/conversaciones/*/mensajes`: `25/min`
  - `POST /api/v1/chat/conversaciones/*/adjuntos` y `POST /api/v1/evidencias`: `15/min`
  - `POST /api/v1/mensajes/{message_id}/reaccion`: `35/min`
  - `POST /api/v1/sugerencias`: `10/hora`

## 2. Despliegue en Railway

1. En el proyecto de Railway del backend, crear un nuevo servicio conectado al
   repositorio `G3-Chatbot-backend` (rama `development`).
2. Configurar **Root Directory** en `gateway` y **Dockerfile Path** en
   `Dockerfile` (relativo al Root Directory; no poner `gateway/Dockerfile` si
   Root Directory ya es `gateway`).
3. Configurar las variables de entorno del servicio Kong:

| Variable | Valor | Notas |
|---|---|---|
| `GATEWAY_MODE` | `dbless` *(default)* o `konnect` | `dbless` usa `kong.yml.template` (CI/local/rollback). `konnect` activa modo híbrido mTLS hacia Kong Konnect (#323) |
| `BACKEND_UPSTREAM_URL` | `http://<servicio-backend>.railway.internal:8000` | Obligatoria en modo `dbless` (conservarla también en Railway para rollback inmediato) |
| `GATEWAY_SHARED_SECRET` | `<secreto aleatorio >= 32 bytes>` | **Obligatoria en producción (#256).** En `dbless` lo inyecta `entrypoint.sh`; en `konnect` se configura en el plugin global `request-transformer` del Control Plane. FastAPI rechaza tráfico directo sin este header con `403 GATEWAY_REQUIRED` (`/health` exento) |
| `KONG_CLUSTER_CONTROL_PLANE` | `<id>.us.cp0.konghq.com:443` | Obligatoria en modo `konnect` (entregada por Konnect al crear el Data Plane Node) |
| `KONG_CLUSTER_TELEMETRY_ENDPOINT` | `<id>.us.tp0.konghq.com:443` | Obligatoria en modo `konnect` (para Kong Konnect Analytics) |
| `KONG_CLUSTER_CERT` *(o `_B64`)* | Certificado PEM (o Base64) | Obligatoria en modo `konnect`; `entrypoint.sh` lo escribe en `/tmp/cluster.crt` |
| `KONG_CLUSTER_CERT_KEY` *(o `_B64`)* | Llave privada PEM (o Base64) | **Secreta.** Obligatoria en modo `konnect`; `entrypoint.sh` la escribe en `/tmp/cluster.key` (`chmod 600`). Nunca commitear |
| `KONG_TRUSTED_IPS` | `10.0.0.0/8,100.64.0.0/10,172.16.0.0/12,192.168.0.0/16,fd00::/8` | Valor por defecto en `entrypoint.sh` (rangos privados / red interna de Railway; **nunca** `0.0.0.0/0` ni `::/0`). Evita que un cliente falsifique `X-Forwarded-For` para evadir el rate limit |
| `KONG_REAL_IP_HEADER` | `X-Forwarded-For` | Opcional; conserva la IP real detrás del proxy de Railway/Vercel |

### 2.1 Sincronizar rutas hacia Kong Konnect (GitOps con `decK`)

Antes de cambiar `GATEWAY_MODE=konnect` en Railway, sincronizar las rutas y plugins
(SSE sin buffering, rate limits y `request-transformer` con `X-Gateway-Secret`) en
el Control Plane de Konnect usando `gateway/kong.yml.template` como fuente de las
rutas y plugins de enrutamiento. Todas las entidades del template llevan la etiqueta
`g3-chatbot` y `decK` se ejecuta **siempre** con `--select-tag g3-chatbot`: así solo
gestiona (y solo puede borrar) lo etiquetado, y `key-auth`, el consumer
`g3-chatbot-frontend` y su credencial, que viven solo en Konnect (subsección «`key-auth` y el consumer» de §2.1), quedan
invisibles para la sincronización (#364). Nunca ejecutar `deck gateway sync` sin
`--select-tag`:

```bash
export BACKEND_UPSTREAM_URL="http://<servicio-backend>.railway.internal:8000"
export GATEWAY_SHARED_SECRET="<secreto-produccion>"
sed "s|\${BACKEND_UPSTREAM_URL}|${BACKEND_UPSTREAM_URL}|g" gateway/kong.yml.template > /tmp/konnect-sync.yml

# OBLIGATORIO: plugin global request-transformer con X-Gateway-Secret.
# En modo konnect entrypoint.sh NO lo inyecta; sin este bloque FastAPI rechaza
# todo el tráfico con 403 GATEWAY_REQUIRED. Es el mismo bloque que agrega
# entrypoint.sh en modo dbless (se anexa a la lista `plugins:` final del template).
yaml_secret=$(printf '%s' "$GATEWAY_SHARED_SECRET" | sed "s/'/''/g")
cat <<EOF >> /tmp/konnect-sync.yml

  - name: request-transformer
    tags: [g3-chatbot]
    config:
      remove:
        headers:
          - X-Gateway-Secret
      add:
        headers:
          - 'X-Gateway-Secret:${yaml_secret}'
EOF

# Revisar qué cambiará antes de aplicar: el diff debe incluir request-transformer.
deck gateway diff /tmp/konnect-sync.yml \
  --select-tag g3-chatbot \
  --konnect-control-plane-name g3-chatbot-prod \
  --konnect-token "$KONNECT_PAT"
deck gateway sync /tmp/konnect-sync.yml \
  --select-tag g3-chatbot \
  --konnect-control-plane-name g3-chatbot-prod \
  --konnect-token "$KONNECT_PAT"

# El archivo contiene el secreto: eliminarlo tras sincronizar.
rm -f /tmp/konnect-sync.yml
```

El diff **no** debe mostrar borrados de `key-auth`, del consumer `g3-chatbot-frontend`
ni de su credencial. Si aparecen, se omitió `--select-tag` o esas entidades llevan la
etiqueta `g3-chatbot` por error: detenerse y no sincronizar.

> **Comprobación antes de cambiar `GATEWAY_MODE=konnect`:** en **Gateway Manager →
> Plugins** debe existir el plugin global `request-transformer` que agrega
> `X-Gateway-Secret`. Tras el cambio, una petición por el gateway a
> `/api/v1/catalogo/productos` debe responder `200`; si responde
> `403 GATEWAY_REQUIRED`, falta el plugin: volver a `GATEWAY_MODE=dbless` (§3.1)
> y repetir la sincronización.

#### Migración única: etiquetar las entidades ya sincronizadas sin etiquetas

Las entidades que `decK` creó antes de #364 no llevan `g3-chatbot`. Con `--select-tag`
`decK` solo lee las etiquetadas, por lo que el primer `sync` con el archivo etiquetado
intentaría **crear** rutas y servicio con nombres que ya existen (verificado: la
documentación de `decK` confirma el filtrado por etiqueta; **no verificado**: el error
exacto de Konnect ante nombres duplicados, se asume un conflicto de unicidad o
entidades duplicadas). Por eso se hace una única vez, antes de cualquier
`sync --select-tag`:

1. Respaldar el estado actual. El volcado contiene la credencial `key-auth`: tratarlo
   como secreto y borrarlo al terminar.
   ```bash
   deck gateway dump -o /tmp/konnect-backup.yml \
     --konnect-control-plane-name g3-chatbot-prod --konnect-token "$KONNECT_PAT"
   ```
2. Revisar con `deck gateway diff` el archivo etiquetado **sin** `--select-tag`. Debe
   mostrar solo actualizaciones (la adición de `tags`) de entidades existentes. Aparecerán
   también borrados de `key-auth`, del consumer y de su credencial porque no están en el
   archivo: es esperado y el siguiente paso no los ejecuta. Si el diff muestra
   **creaciones** de rutas, servicio o plugins, los nombres no coinciden: detenerse.
3. Aplicar con `deck gateway apply` (no `sync`), que por documentación de `decK`
   "aplica configuración parcial sin borrar entidades existentes":
   ```bash
   deck gateway apply /tmp/konnect-sync.yml \
     --konnect-control-plane-name g3-chatbot-prod --konnect-token "$KONNECT_PAT"
   ```
   Se asume (comportamiento estándar de `decK`, no probado contra este Control Plane)
   que `apply` empareja por nombre y actualiza las entidades existentes añadiéndoles
   la etiqueta. Alternativa si el diff del paso 2 no es el esperado: etiquetar a mano
   en **Gateway Manager** el servicio, las rutas y los plugins del template (nunca
   `key-auth`, el consumer ni la credencial).
4. Verificar: `deck gateway dump --select-tag g3-chatbot` lista el servicio, las
   rutas y los plugins, y `deck gateway diff --select-tag g3-chatbot` no muestra
   cambios ni borrados. Confirmar en Konnect que `key-auth`, el consumer y la credencial
   siguen presentes y **sin** etiqueta.
5. A partir de aquí, usar solo `diff`/`sync` con `--select-tag g3-chatbot`.

#### `key-auth` y el consumer: gestión solo en Konnect (fuera de `decK`)

`key-auth` (con `key_names: [apikey]` y `hide_credentials: true`, aplicado a las rutas
bajo `/api/v1`), el consumer `g3-chatbot-frontend` y su credencial se crean y rotan
únicamente en **Gateway Manager** del Control Plane `g3-chatbot-prod`, **sin** la
etiqueta `g3-chatbot`. No se incluyen en `kong.yml.template` ni en el archivo de
sincronización: la clave no debe quedar en un archivo versionado ni en un volcado de
`decK`, y rotarla no debe requerir un `sync` completo (ADR-0031, enmienda 2026-12-11).
Es estado manual: documentar quién lo administra y no recrearlo desde el template.

Orden de rotación de `GATEWAY_API_KEY` (evita una ventana de 401):

1. Generar la clave nueva (>= 32 bytes aleatorios) y guardarla en el gestor de secretos.
2. Agregar la clave nueva como **segunda** credencial del consumer en Konnect (Kong admite
   varias credenciales `key-auth` por consumer; ambas valen durante la transición).
3. Actualizar `GATEWAY_API_KEY` en **Vercel** (frontend, solo servidor) y redesplegar.
4. Actualizar `GATEWAY_API_KEY` en el servicio **Railway `G3-Chatbot-gateway`** (la usa el
   rollback DB-less, §3.1) y en el secreto de **GitHub Actions** `GATEWAY_API_KEY` (la
   usan los checks de producción).
5. Verificar un catálogo `200` por el gateway y que el smoke vuelve a `ok`.
6. Eliminar la credencial anterior en Konnect.

Luego publicar `docs/openapi.json` en **Konnect → Dev Portal** y verificar en
**Gateway Manager → Data Plane Nodes** que el nodo de Railway aparece `Connected`
y recibe métricas en **Analytics**.

> Railway inyecta `$PORT` automáticamente y provee TLS en el dominio público del
> servicio (`https://<gateway>.up.railway.app`).

4. Configurar el **Healthcheck Path** del servicio Kong en `/health`.
5. Generar el dominio público de Kong y verificar antes de cambiar Vercel:

```bash
curl -i https://<gateway>.up.railway.app/health
```

Debe responder `HTTP/2 200` con `x-gateway: kong` y `x-request-id`.

6. En **Vercel** (entornos **Production** y **Preview** de `G3-Chatbot-frontend`),
   actualizar `API_PROXY_TARGET=https://<gateway>.up.railway.app` y redesplegar.
7. Verificar desde el dominio de Vercel que `/api/v1/catalogo/productos` responde
   `200` con `x-gateway: kong` y que un turno de chat transmite SSE en vivo.
8. **Obligatorio en producción (#256 — protección del backend):**
   - Deshabilitar el dominio público directo (`*.up.railway.app`) del servicio
     FastAPI en Railway para que solo sea alcanzable por red privada desde Kong,
     **y/o** configurar el mismo `GATEWAY_SHARED_SECRET` en ambos servicios (Kong
     y Backend FastAPI) para que cualquier petición directa sin `X-Gateway-Secret`
     reciba `403 GATEWAY_REQUIRED`.
   - Verificar que un `X-Forwarded-For` falsificado no evade el rate limit de Kong
     (cubierto en `tests/integration/test_gateway_kong.py`).

> Con el secreto activo, `/health/ready` también queda detrás de la guardia. La
> verificación post-despliegue (`scripts/ci/production_checks.py`, ver
> [`monitoreo-despliegues.md`](monitoreo-despliegues.md)) consulta primero el
> backend directo y, si recibe `403 GATEWAY_REQUIRED`, repite la lectura por Kong:
> no hace falta eximir la ruta ni exponer el readiness.

## 3. Rollback

### 3.1 Rollback de Kong Konnect → modo DB-less (sin cambiar Vercel)
Si hay un incidente con la conectividad hacia Kong Konnect:
1. En **Railway → `G3-Chatbot-gateway`**, cambiar `GATEWAY_MODE=dbless` y redesplegar.
2. El contenedor vuelve a leer `gateway/kong.yml.template` localmente con las mismas rutas, SSE y `X-Gateway-Secret`.
3. **Requisito (#364):** el servicio Railway `G3-Chatbot-gateway` debe tener
   `GATEWAY_API_KEY` definida con el mismo valor que la credencial del consumer
   `g3-chatbot-frontend` y el `GATEWAY_API_KEY` del frontend. Con ella, `entrypoint.sh`
   renderiza `key-auth` en las rutas `/api/v1` y el consumer. Sin ella, `entrypoint.sh`
   avisa por stderr y el gateway DB-less arranca **sin `key-auth`**: la API queda abierta
   (el backend sigue protegido solo por `X-Gateway-Secret`). Verificar tras el rollback que
   una petición a `/api/v1/catalogo/productos` sin `apikey` responde `401`.

### 3.2 Rollback total del gateway → backend directo
Si el servicio Kong completo presenta latencia anómala, caídas o problemas de streaming:

1. Si el dominio público del backend FastAPI estaba deshabilitado en Railway,
   volver a habilitarlo (o usar su dominio de respaldo).
2. En **Vercel**, cambiar `API_PROXY_TARGET` de vuelta a
   `https://<backend>.up.railway.app` en Production y Preview y redesplegar.
3. Verificar `GET https://<frontend>/api/v1/catalogo/productos` (`200`) y un turno
   de chat SSE.
4. No hace falta revertir código ni migraciones en el backend.

## 4. Prueba local / CI

```bash
docker build -f gateway/Dockerfile -t g3-chatbot-gateway:local gateway
docker run --rm --network host \
  -e PORT=8080 \
  -e BACKEND_UPSTREAM_URL=http://127.0.0.1:8000 \
  g3-chatbot-gateway:local
```

Con el backend corriendo en `127.0.0.1:8000`:

```bash
GATEWAY_TEST_URL=http://127.0.0.1:8080 pytest tests/integration/test_gateway_kong.py -v
```
