# Observabilidad mínima del backend (H6-S2, issue #295)

Qué expone el BFF, cómo se consulta y qué alertas mínimas se pueden configurar
**sin** añadir Prometheus/Grafana self-hosted, Sentry, trazas ni un servicio
externo. Este documento cubre la parte de código; el canal de notificación, el
dashboard y la alerta de prueba controlada quedan a cargo del owner del
despliegue.

## 1. Qué hay implementado

| Señal | Endpoint | Autenticación | Comportamiento |
|---|---|---|---|
| Liveness | `GET /health` | Exento del gateway | 200 siempre; no toca la base de datos. Declara `emailMode`, `fakeModules` y `missingCapabilities`. |
| Readiness | `GET /health/ready` | Exento del gateway | 200 solo si `SELECT 1` responde; 503 en caso contrario. |
| Dependencias | `GET /health/dependencies` | Requiere `X-Gateway-Secret` si `GATEWAY_SHARED_SECRET` está configurado | **Siempre 200**. Reporta G7, G6, G5 y G5-M2 con timeouts cortos, solo lectura. |
| Métricas | `GET /metrics` | Requiere `X-Gateway-Secret` si `GATEWAY_SHARED_SECRET` está configurado | Texto Prometheus 0.0.4 con contadores y un histograma de latencia. |

`/metrics` se cuenta a sí mismo **no**: los scrapes no generan series. El
middleware de métricas es ASGI puro, así que las respuestas SSE del chat no se
bufferizan.

> **Importante:** `/metrics` y `/health/dependencies` **no** están exentos del
> gateway (`GatewaySecretMiddleware`). Es deliberado: no se publican métricas ni
> topología a Internet. Un scraper o monitor debe enviar el mismo
> `X-Gateway-Secret` que Kong inyecta, o ejecutarse dentro de la red privada.

## 2. Consulta rápida

```bash
# Local (sin gateway)
curl -s http://localhost:8000/health | jq
curl -s http://localhost:8000/metrics | head -20
curl -s http://localhost:8000/health/dependencies | jq

# Desplegado detrás de Kong (el secreto se toma del vault, nunca del repo)
curl -s -H "X-Gateway-Secret: $GATEWAY_SHARED_SECRET" \
  https://<backend>/health/dependencies | jq
```

Respuesta de dependencias:

```json
{
  "status": "degraded",
  "dependencies": [
    {"service": "security",  "group": "G7", "mode": "http", "status": "up",         "httpStatus": 200, "latencyMs": 41},
    {"service": "products",  "group": "G6", "mode": "http", "status": "degraded",   "httpStatus": 503, "latencyMs": 118},
    {"service": "sales",     "group": "G5", "mode": "http", "status": "unreachable",                    "latencyMs": 1002},
    {"service": "postventa", "group": "G5", "mode": "fake", "status": "skipped",                        "latencyMs": 0}
  ]
}
```

Reglas del reporte:

- `GET <origen>/health` sin credenciales y sin seguir redirecciones; timeout de
  **1,5 s** por servicio (1 s de conexión). Los cuatro se consultan en paralelo,
  así que el endpoint tarda como máximo ~1,5 s.
- `up`: cualquier respuesta HTTP < 500 (un 401/403, o un 404 JSON, demuestra que
  el servicio responde; no valida contrato ni scopes).
- `degraded`: 5xx y también un **404 con `Content-Type: text/html`**: es la
  página de error de un edge/proxy (por ejemplo "Azure Container App -
  Unavailable" con el Container App detenido), no una respuesta del servicio.
  Un 404 JSON sigue contando como `up` (servicio vivo sin ruta `/health`).
- `unreachable`: error de transporte. `timeout`: sin respuesta.
- `skipped`: el módulo corre con un fake en proceso (`MODULES_MODE` /
  `<MODULE>_MODE`), así que no hay dependencia real que comprobar.
- `status` global: `ok` si todas están `up`/`skipped`; `degraded` en otro caso.
- Nunca incluye URLs, tokens ni mensajes de driver; solo servicio, grupo, modo,
  estado, `httpStatus` y latencia.

**No uses `/health/dependencies` como healthcheck de despliegue.** Responde 200
aunque todo esté caído para que un módulo externo no marque el canal entero como
no disponible. Para despliegue, readiness (`/health/ready`); para alertas, el
campo `status` o el estado por servicio.

## 3. Métricas expuestas

| Métrica | Tipo | Etiquetas | Uso |
|---|---|---|---|
| `chatbot_http_requests_total` | counter | `method`, `route`, `status` | Tráfico, errores 5xx/4xx y 429 por endpoint. |
| `chatbot_http_request_duration_seconds` | histogram | `method`, `route` (`le` en los buckets) | p50/p95/p99 por endpoint. |
| `chatbot_process_start_time_seconds` | gauge | — | Uptime del proceso (`time() - chatbot_process_start_time_seconds`). |

Detalles que importan al consultar:

- `route` es la **plantilla** de la ruta (`/api/v1/pedidos/{pedido_id}`), no la
  URL concreta: no hay una serie por pedido ni por cliente.
- Rutas desconocidas se agrupan en `route="<unmatched>"` (404 incluidos) y, si
  se superan 500 series de ruta, las nuevas se agrupan en `route="<overflow>"`.
  Si ves `<overflow>`, hay rutas sin plantilla o un escaneo de URLs.
- Para respuestas SSE, la latencia mide el tiempo hasta los **headers** (primer
  byte), no la duración del stream.
- Los contadores viven en memoria del proceso: se reinician al desplegar y cada
  réplica/worker expone los suyos. Agrega siempre con `sum(...)` y usa
  `rate()`/`histogram_quantile()`.

## 4. Consultas mínimas (PromQL)

```promql
# Tráfico por endpoint (últimos 5 min)
sum by (route, status) (rate(chatbot_http_requests_total[5m]))

# Tasa de 5xx global
sum(rate(chatbot_http_requests_total{status=~"5.."}[5m]))
  / clamp_min(sum(rate(chatbot_http_requests_total[5m])), 0.001)

# 5xx por endpoint
sum by (route) (rate(chatbot_http_requests_total{status=~"5.."}[5m]))

# p95 por endpoint
histogram_quantile(
  0.95,
  sum by (le, route) (rate(chatbot_http_request_duration_seconds_bucket[5m]))
)

# 401 y 429 de autenticación
sum(rate(chatbot_http_requests_total{route=~"/api/v1/sesion/.*",status="401"}[5m]))
sum(rate(chatbot_http_requests_total{route=~"/api/v1/sesion/.*",status="429"}[5m]))
```

## 5. Scrape de Prometheus

Añade un job que envíe el header del gateway. El secreto va en el gestor de
secretos del Prometheus, nunca en este repo:

```yaml
scrape_configs:
  - job_name: g3-chatbot-backend
    scheme: https
    metrics_path: /metrics
    scrape_interval: 30s
    http_headers:
      X-Gateway-Secret:
        values: ["<GATEWAY_SHARED_SECRET del vault>"]
    static_configs:
      - targets: ["<backend-host>"]
```

Si el backend no tiene `GATEWAY_SHARED_SECRET` (solo local o un entorno
cerrado), el header es opcional. Nunca desactives el gateway para exponer
`/metrics` públicamente.

Kong solo enruta `/api` y `/health` en la configuración actual
([gateway-kong.md](gateway-kong.md)): si scrapeas a través de Kong, añade una
ruta para `/metrics`; si no, apunta Prometheus al host del backend y envía el
header directamente.

## 6. Alertas mínimas A1–A6

Umbrales de partida; el owner del servicio ajusta el SLO y el canal. Cada alerta
debe tener **dueño**, **canal** y una **prueba controlada registrada** (captura o
mensaje) antes de considerarse operativa.

| # | Alerta | Señal y umbral | Estado en este PR |
|---|---|---|---|
| A1 | Errores 5xx | `5xx / total > 1 %` durante 5 min | Implementable con `chatbot_http_requests_total`. |
| A2 | Latencia p95 | p95 > SLO (p. ej. 1,5 s) durante 10 min | Implementable con el histograma. |
| A3 | Readiness | `/health/ready` ≠ 200 durante 2 min | Requiere un monitor externo (Railway, uptime robot o Prometheus blackbox); el backend ya devuelve 503. |
| A4 | Catálogo / G6 | `products.status != "up"` durante 5 min o 2 fallos seguidos del warm-up | Requiere monitor que consulte `/health/dependencies` (JSON) o blackbox con aserción JSON. |
| A5 | Outbox / DLQ | `FAILED` o mensajes en DLQ > 0 | **Pendiente**: este PR no expone métricas de outbox (ver §8). |
| A6 | Auth anómala | 401 o 429 por encima de la línea base durante 5 min | Implementable con `chatbot_http_requests_total`; ajusta el umbral a tu tráfico. |

Reglas de ejemplo:

```yaml
groups:
  - name: g3-chatbot-backend
    rules:
      - alert: ChatbotHigh5xxRate
        expr: |
          sum(rate(chatbot_http_requests_total{status=~"5.."}[5m]))
            / clamp_min(sum(rate(chatbot_http_requests_total[5m])), 0.001) > 0.01
        for: 5m
        labels:
          severity: critical
          owner: taller-sw-web/chatbot
        annotations:
          summary: "BFF con más de 1 % de 5xx"
          runbook: "docs/operacion/observabilidad.md#8-limites"

      - alert: ChatbotHighP95
        expr: |
          histogram_quantile(
            0.95,
            sum by (le) (rate(chatbot_http_request_duration_seconds_bucket[5m]))
          ) > 1.5
        for: 10m
        labels:
          severity: warning
          owner: taller-sw-web/chatbot

      - alert: ChatbotAuthAnomaly
        expr: |
          sum(rate(chatbot_http_requests_total{route=~"/api/v1/sesion/.*",status=~"401|429"}[5m])) > 5
        for: 5m
        labels:
          severity: warning
          owner: taller-sw-web/chatbot
```

Para A3 y A4 sin Prometheus, usa el monitor de uptime del despliegue:

- A3: HTTP GET a `/health/ready`, alerta si el código no es 200 en 2 minutos.
- A4: HTTP GET a `/health/dependencies` con el header del gateway y alerta si
  `status == "degraded"` o si el servicio `products` no está `up` en dos
  comprobaciones seguidas. Si el monitor no evalúa JSON, usa un cron pequeño
  (`curl ... | jq -e '.dependencies[] | select(.service=="products" and
  .status!="up")'` sin resultados) y notifica por el canal del equipo.

## 7. Qué NO cubre este cambio

- **Outbox/DLQ (A5):** no hay contadores de `outbox` en `/metrics`; consultar la
  tabla directamente mientras no exista un exporter:
  `SELECT status, count(*) FROM outbox GROUP BY status;` y
  `SELECT count(*) FROM outbox WHERE status='FAILED' AND created_at > now() - interval '1 hour';`
- **Trazas, RUM, Sentry, dashboard y alerta de prueba:** fuera del alcance del
  backend sin credenciales ni decisión de stack (ADR-0034).
- **Métricas de pool de conexiones, CPU y memoria:** las aporta la plataforma
  (Railway/contenedor), no la aplicación.
- **Chequeo profundo de contratos de G5/G6/G7:** el probe solo comprueba que el
  servicio responde HTTP < 500; no valida scopes, versiones ni datos.

## 8. Límites y criterios de operación

- `/health` sigue siendo el único path exento del gateway: el healthcheck del
  contenedor y de Kong no cambia.
- `/health/ready` sigue dependiendo solo de la base de datos. Un G5/G6/G7 caído
  **no** saca la instancia de rotación: el chat puede seguir respondiendo con
  degraded mode.
- Cada probe de dependencia genera una conexión HTTP saliente por llamada. No
  lo consultes en cada request ni en un bucle agresivo; 30–60 s es suficiente.
- Si `products`/`sales` corren en `fake`, el reporte lo dice con `mode: "fake"` y
  `status: "skipped"`: no es evidencia de integración real.
- El endpoint de métricas no incluye datos personales ni queries: solo método,
  plantilla de ruta, estado y duración.
