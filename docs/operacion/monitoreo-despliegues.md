# Monitoreo y gate de despliegue (verificación de producción)

Este documento fija qué workflow **gatea** un despliegue y qué workflow solo
**monitorea**, y registra la decisión de `checkSuites` / *Wait for CI* que el
owner de plataforma aplica en Railway (#285, #297, #298).

> **Regla:** el monitoreo no puede bloquear un despliegue. Si un fallo de G6,
> del frontend o de un workflow programado deja el commit en rojo, Railway
> ("Wait for CI") deja el deployment en `WAITING`/`SKIPPED` aunque el código y
> el CI requerido estén verdes. Ya pasó con el commit `ef195cb` (#298); el
> runbook de Railway vive en
> `G3-Chatbot-specs/docs/operacion/despliegues-railway.md`.

## 1. Inventario de workflows

| Workflow | Disparador | ¿Gatea? | Qué valida |
|---|---|---|---|
| `ci.yml` | PR/push | **Sí** (checks requeridos: `test` + `Analyze (python)`) | lint, tipos, fronteras, OpenAPI, unitarias, integración, Docker, DAST, gateway, Sonar |
| `verify-production.yml` | `deployment_status` (environment `chatbot / production`) + manual | **No** (post-deploy) | `/health`, `/openapi.json`, `/health/ready` (DB), catálogo, `403 GATEWAY_REQUIRED` directo y frontend |
| `smoke.yml` | diario + manual | **No** (monitoreo) | los mismos checks que `verify-production`, en modo `monitor` |
| `warmup.yml` | cada 5 min + manual + dispatch desde `verify-production` | **No** (keep-alive) | solo catálogo, para despertar G6 |
| `performance.yml`, `evals.yml`, `contract-drift.yml` | manual/programado | **No** | k6, evals del LLM, drift de contrato |

Ningún workflow de monitoreo está en la lista de checks requeridos de la rama
`development`; solo `test` + `Analyze (python)` lo están (`docs/ci-pipeline.md`
en `G3-Chatbot-specs`).

## 2. Política de severidades (`scripts/ci/production_checks.py`)

Dos modos y dos niveles de severidad:

| Check | Severidad | Modo `gate` (post-deploy) | Modo `monitor` (smoke/warm-up) |
|---|---|---|---|
| `deployment` (Railway `failure`/`error`) | gate | falla el run | solo si se informa el estado |
| `liveness` (`GET /health` = 200 `status=ok`) | gate | falla el run | alerta |
| `openapi` (`GET /openapi.json` con paths) | gate | falla el run | alerta |
| `readiness` (`GET /health/ready` 200, `database=up`) | gate | **falla el run** (#285) | alerta |
| `gateway_guard` (directo → `403 GATEWAY_REQUIRED`) | gate | falla con un estado inesperado; `401` es `warn` mientras #283 no esté configurado | alerta |
| `catalog` (`GET /api/v1/catalogo/productos` 200) | dependencia | **solo alerta** (#298) | alerta |
| `frontend` (`GET /` 200) | dependencia | solo alerta | alerta |

- Un `failed` de severidad **gate** en modo `gate` devuelve exit code 1 y
  además abre/actualiza la issue. Un `failed` de **dependencia** nunca devuelve
  exit code 1: el despliegue ya ocurrió y G6 no es parte del binario.
- En modo `monitor` el script siempre devuelve 0. El veredicto (`ok`,
  `degradado`, `fallido`) queda en el job summary y en la issue.

### `/health/ready` detrás del gateway

`GatewaySecretMiddleware` solo exime `/health`
(`src/shared/infrastructure/http/gateway_guard.py`). Mientras
`GATEWAY_SHARED_SECRET` no esté configurado (#283), `/health/ready` responde
directo; cuando se active, el backend directo responde `403 GATEWAY_REQUIRED`.
El script consulta primero el backend directo y, si recibe ese 403, repite la
lectura por Kong. Así la verificación funciona antes y después de cerrar el
acceso directo, sin exponer `/health/ready` y sin cambiar `EXEMPT_PATHS`.

### `key-auth` del gateway (#364)

Las rutas `/api/v1` del gateway exigen la cabecera `apikey`. Si el secreto de GitHub
Actions `GATEWAY_API_KEY` está definido, `production_checks.py` lo envía **solo** a las
peticiones dirigidas a `--gateway-url` (nunca al backend ni al frontend) y no lo
registra en logs, reporte ni summary. Sin el secreto, la lectura del catálogo por Kong
responde `401` y el check `catalog` alerta. La clave se administra según
[`gateway-kong.md`](gateway-kong.md).

## 3. Decisión sobre `checkSuites` / *Wait for CI*

**Estado del repositorio (aplicado en este cambio):**

1. `warmup.yml` ya **no** corre por `deployment_status`: solo `schedule`,
   `workflow_dispatch` y el dispatch explícito que hace `verify-production`
   una vez al terminar un despliegue correcto (`gh workflow run`, sin esperar el
   resultado). Antes se disparaba con el deployment de cualquier servicio del
   proyecto (backend, consumer o gateway).
2. `smoke.yml` y `warmup.yml` **nunca** terminan en rojo: los pasos usan
   `continue-on-error` y el veredicto vive en el summary y en la issue. Un
   monitoreo verde no “envenena” el commit.
3. `verify-production.yml` conserva el `deployment_status`, pero solo falla por
   checks del despliegue; el catálogo (G6) y el frontend solo alertan.
4. Un deployment de un commit que ya no es el HEAD de `development` se omite
   (`git`/`gh api` al HEAD): gana el deployment más nuevo.
5. `concurrency` por commit en `verify-production` y `cancel-in-progress: true`
   en smoke/warm-up: no se cancelan checks de otro commit (un check cancelado
   también cuenta como no exitoso para Railway).

**Decisión de plataforma (la aplica el owner en Railway, no el agente):**

- Recomendado: desactivar `source.checkSuites` en los servicios backend y
  consumer y dejar el gate en GitHub (`test` + `Analyze (python)` de
  `ci.yml`), o mantenerlo solo si Railway se configura para esperar únicamente
  los checks requeridos. Railway espera **todos** los check suites del commit;
  mientras siga así, cualquier workflow que falle sobre ese commit puede dejar
  el deployment en `SKIPPED`.
- Mientras el owner no cambie `checkSuites`, este repositorio garantiza que
  ningún workflow de monitoreo falle sobre el commit desplegado.
- Cómo revisar el estado actual:
  `railway environment config -e production --json`.
- Rollback de *Wait for CI*: excepción de plataforma con aprobación del owner,
  registrada en el issue/PR que la justifica. Ver el runbook
  `docs/operacion/despliegues-railway.md` (G3-Chatbot-specs) §4 y §5.

## 4. Alertas (sin secretos nuevos)

- Canal: **issue de GitHub** en este repositorio, etiqueta
  `monitoreo-produccion`, título `[monitoreo] Producción del canal Chatbot
  degradada`. Dueño: `@Taller-SW-Web/chatbot` (owner de plataforma).
- Token: `GITHUB_TOKEN` del workflow con `permissions: issues: write`. No se
  añaden secretos ni webhooks.
- Idempotencia: el cuerpo lleva el marcador `<!-- g3-production-alert -->`; un
  fallo nuevo **actualiza** la misma issue abierta (no crea duplicados). Si la
  etiqueta no existe, se crea la issue sin etiqueta.
- Recuperación: cuando el smoke diario vuelve a `ok`, comenta “Producción
  recuperada” y cierra la issue. El keep-alive **no** la cierra: solo ve el
  catálogo y no puede declarar sano el resto del sistema.
- La issue incluye `correlationId` (el mismo `X-Correlation-Id` de las
  peticiones), hora UTC, commit y enlace al run, para cruzar con los logs.

## 5. Fuera de alcance (declarado)

- **Staging y promoción manual con reviewers**: no se implementa aquí;
  `development` sigue desplegando producción directamente. Requiere decisión de
  producto/plataforma y configuración de un *GitHub Environment* protegido.
- **Build-once por digest**: no aplica al build actual de Railway (construye
  desde el repositorio en cada servicio). Se revisa si se adopta un registro de
  imágenes propio.
- **`/health/dependencies`**: los healthchecks de Railway solo miran `/health`
  (liveness) a propósito; las dependencias (G6, G5, G7) se reportan en
  `verify-production` y en el smoke, no en el contenedor.
- **Slack/correo**: la alerta es la issue; un canal externo es parte de la issue
  de observabilidad (#295).

## 6. Cómo ejecutarlo localmente

```bash
# Verificación completa en modo gate (exit 1 solo por checks del despliegue)
python3 scripts/ci/production_checks.py verify --mode gate \
  --backend-url https://g3-chatbot-backend.up.railway.app \
  --gateway-url https://g3-chatbot-gateway-production.up.railway.app \
  --frontend-url https://g3-chatbot-frontend.vercel.app \
  --report /tmp/production-checks.json

# Monitoreo (siempre exit 0) y alerta con el token del entorno
python3 scripts/ci/production_checks.py verify --mode monitor --checks catalog \
  --backend-url https://g3-chatbot-gateway-production.up.railway.app \
  --report /tmp/warmup.json
GITHUB_TOKEN=... GITHUB_REPOSITORY=Taller-SW-Web/G3-Chatbot-backend \
  python3 scripts/ci/production_checks.py alert --report /tmp/warmup.json
```

Pruebas unitarias (sin red): `pytest tests/unit/test_ci_production_checks.py -q`.
