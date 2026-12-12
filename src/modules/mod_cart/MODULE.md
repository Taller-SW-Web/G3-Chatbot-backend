# `mod-cart` — Carrito

- **Owner:** @Taller-SW-Web/chatbot
- **Backend:** paquete `mod_cart`, `basePath` `/carrito`
- **Frontend:** carpeta `mod-cart`, ruta `[/carrito]`
- **Depende de:** `mod-catalog` (solo por `public.py`)
- **Contrato:** `docs/openapi.json`, tag `mod-cart`.

## Responsabilidad

Ciclo de vida del carrito anónimo (por conversación) y del cliente, ítems,
cupón y totales con stock en vivo. **No** cotiza envío (eso es `mod-shipping`)
ni crea pedidos (eso es `mod-checkout`).

## Superficie pública

| Tipo | Archivo | Qué expone |
|---|---|---|
| Backend | `public.py` | `provide_cart_service`, `provide_cart_repositories` (`CartRepositories`), `ManageCartUseCase`, `CartError` |
| Backend (capacidad) | `module.py` | Capacidad `CART_MERGE` (`provide_cart_merge` → `MergeAnonymousCartService`), consumida opcionalmente por `mod-auth` en el login sin violar el DAG |
| Frontend | `public.ts` | Tipos de carrito e ítem |

`provide_cart_repositories` lo consumen `mod-checkout` y `mod-shipping`, ambos
con la dependencia declarada en `modules.manifest.json`. No hay capacidad oculta:
el import pasa por esta superficie pública y el checker de fronteras lo verifica.

## Rutas

| Método | Ruta | Caso de uso |
|---|---|---|
| GET | `/api/v1/carrito` | `ManageCartUseCase.view` |
| POST | `/api/v1/carrito/items` | `ManageCartUseCase.add_item` |
| PATCH | `/api/v1/carrito/items/{item_id}` | `ManageCartUseCase.change_quantity` |
| DELETE | `/api/v1/carrito/items/{item_id}` | `ManageCartUseCase.remove_item` |
| DELETE | `/api/v1/carrito` | `ManageCartUseCase.clear` (requiere `confirmado: true`) |
| POST | `/api/v1/carrito/cupon` | `ManageCartUseCase.apply_coupon` |
| DELETE | `/api/v1/carrito/cupon` | `ManageCartUseCase.remove_coupon` |

## Dependencias externas

- **G6 Productos** a través de los puertos que expone `mod-catalog`
  (`ProductCatalogPort`, `InventoryPort`, evaluación de promociones).
- Memoria de conversación y auditoría TOOL: `ConversationContextPort` de
  `src/shared/application/ports`, implementado por `mod-chat` y resuelto por la
  capacidad `conversation_context` (el DAG no permite importar chat).

## Cupones (SPEC-13)

`POST /promociones/evaluar` de Productos no devuelve `coupon_applied`. Al aplicar
un cupón se evalúa el carrito con y sin cupón en paralelo:

- `reason` presente: rechazo de Productos; viaja como `motivo` del `422 CUPON_INVALIDO`.
- `reason: null` y más descuento que sin cupón: el cupón se aplicó.
- `reason: null` y el mismo descuento: el cupón perdió contra una promoción
  automática no combinable; `motivo: NO_COMBINABLE`.

El `detail` es un texto para el cliente ("Tu compra no alcanza el monto mínimo de
este cupón."), nunca el código crudo. `coupon_applied: false` se sigue aceptando.

### Desglose del descuento

Productos devuelve un único `discount_amount`; el cupón no tiene porcentaje ni
desglose propio. Con un cupón efectivo, `_cart_view` evalúa con y sin cupón en
paralelo y arma `descuentos[]` así (el chatbot no calcula promociones):

- entradas del descuento **sin** cupón, `tipo: "PROMOCION"` (el descuento sin
  nombre de promoción, p. ej. ofertas de precio, se llama `"Ofertas"`);
- una entrada `{"nombre": "Cupón <CODIGO>", "monto": con − sin, "tipo": "CUPON"}`.

La suma de `monto` es el descuento anterior: `subtotal`, `total` y el snapshot de
totales no cambian. `cupon.descuento` de `POST /carrito/cupon` es solo el ahorro
del cupón (con − sin). Si falla la evaluación sin cupón, queda una sola entrada
`Cupón <CODIGO>` con `tipo: "CUPON"`. Sin cupón, todas las entradas son
`tipo: "PROMOCION"`. `tipo` es aditivo y opcional; el checkout solo lee `amount`/`monto`.

Ejemplo (Duramo SL, oferta S/ 49.10 + cupón CATALOGO10):

```json
"descuentos": [
  {"nombre": "Ofertas", "monto": 49.1, "tipo": "PROMOCION"},
  {"nombre": "Cupón CATALOGO10", "monto": 17.99, "tipo": "CUPON"}
]
```

## Totales y promociones (SPEC-11 Req. 3)

`_cart_view` es la única fuente de los totales que ve el cliente. Cada vez que
se muestra el carrito:

- recalcula precios con G6 y actualiza `cart_item.unit_price_ref` al último
  precio visto (la línea conserva el aviso de cambio vía `previous_price`);
- evalúa promociones una sola vez y persiste en `cart.totals_snapshot`
  `subtotal`, `descuentos`, `total`, `promociones_ok`, `promotion_reason`,
  `tiene_no_disponibles` y `correlation_id`;
- `GET /carrito` hace commit de ese snapshot. Sin ese commit, el checkout
  podría leer un snapshot anterior (caso `PED-2026-00088`).

`promociones_ok: false` significa que G6 no pudo evaluar; **no** es un descuento
cero. El checkout lo trata como carrito desactualizado y no crea el pedido.
`recalculate_totals(cart)` expone la misma ruta de recálculo para que
`mod-checkout` refresque y persista el snapshot antes de responder `409`, sin
depender de que el cliente vuelva a abrir el carrito.
Detalle en [`docs/checkout-consistencia.md`](../../../docs/checkout-consistencia.md).

## Precios por línea en `GET /carrito`

`CARRITO.datos.lineas[]` añade cuatro claves **aditivas** por línea; el resto del
bloque y los importes no cambian. No son un segundo precio de cobro: la
autoridad del importe es `subtotal`/`descuentos`/`total` (`TotalsCalculator`).

| Clave | Tipo | Valor |
|---|---|---|
| `precio_regular` | `float \| null` | Precio de lista que usa el `subtotal`; `precio` repite el mismo importe en las líneas disponibles. |
| `precio_final` | `float \| null` | Proyección de `price_projection`: la oferta vigente o, si no hay, el regular. |
| `ahorro_pct` | `int \| null` | Ahorro de la oferta redondeado (`ROUND_HALF_UP`); `null` sin oferta vigente. |
| `oferta_hasta` | `string \| null` | Fin de vigencia de la oferta en ISO-8601; `null` sin oferta o sin fecha de fin. |

Las cuatro van en `null` cuando la línea no está disponible o G6 no devuelve
fila de precio. `docs/openapi.json` no cambia: el bloque `CARRITO` es un
`dict[str, Any]` genérico en el contrato y estas claves no alteran rutas,
métodos, códigos ni el resto del payload.

### Reconciliación con el total

La spec fija `subtotal = Σ precio regular vigente × cantidad` y un único
`discount_amount` por cesta. G6 entrega la oferta como descuento de esa misma
evaluación: con los fixtures reales `g6_precios.json` y
`g6_promocion_evaluacion.json` (`SKU-AUR-01`, 129.90 → 109.90) el carrito
responde `precio_regular = 129.90`, `precio_final = 109.90`,
`subtotal = 129.90`, un descuento de 20.00 y `total = 109.90`. Cuando la oferta
es el único descuento, `total == Σ(precio_final × cantidad)`; la prueba está en
`tests/unit/mod_cart/test_cart_line_prices.py`.

Si G6 no puede evaluar promociones (`promociones_ok: false`), el carrito no
aplica la oferta: el `subtotal`/`total` quedan en el precio regular,
`precio_final` cae al regular, `ahorro_pct` y `oferta_hasta` van en `null`, y
los avisos bloquean el checkout. `precio_final` describe el precio proyectado
del SKU; el importe que se cobra es siempre `total`, y con una oferta única
ambos coinciden.

## Latencia de las mutaciones (issue #328)

`add`, `update_quantity` y `remove_item` miden y acotan sus lecturas a G6:

- **Una sola lectura por dato y por operación.** `CartLiveReads`
  (`application/live_reads.py`) memoiza las filas de precio y de disponibilidad
  que la operación ya obtuvo. `_check_can_sell` valida el SKU y `_cart_view`
  reutiliza esa misma respuesta en vez de pedirla otra vez. El memo se crea al
  entrar a la operación y se descarta con ella: **nunca** vive en la instancia,
  porque `mod-checkout` y el worker de expiración reutilizan el caso de uso
  entre peticiones. La spec `validacion-stock` permite exactamente ese alcance
  ("solo se reutilizan dentro del mismo turno").
- **Lecturas independientes en paralelo.** La disponibilidad y la verificación
  por cantidad se piden con `asyncio.gather`; el precio corre junto a la
  validación de stock. Un SKU rechazado (AGOTADO/INSUFICIENTE) sigue fallando
  con el error de stock, no con el de precio (RN-CAR-01).
- **Fail-closed intacto.** Solo se memoizan filas válidas del contrato: una fila
  ausente o incompatible no se recuerda, y `INDETERMINADO` sigue siendo aviso
  (nunca disponibilidad). Un fallo o timeout de G6 mantiene el `503
  SERVICIO_NO_DISPONIBLE` y no escribe la línea.

`remove_item` conserva la vista completa: es la que refresca
`cart.totals_snapshot` y `unit_price_ref` (ver `docs/checkout-consistencia.md`);
su costo son las dos lecturas masivas de la vista más la evaluación única.

Evidencia reproducible: `tests/performance/cart_latency_benchmark.py` (grafo de
llamadas y p50/p95 con una latencia fija por lectura) y
`tests/unit/mod_cart/test_cart_upstream_reads.py` (número exacto de lecturas por
mutación, reutilización y rutas de error/timeout).

## Selector de variante y tallas agotadas

`SELECTOR_VARIANTE.datos` conserva `product_id`, `name`, `image`, `faltantes`,
`seleccion` y `cantidad`, y añade el campo **opcional** `variantes`:

```json
"variantes": [
  {"sku": "ADI-PRED-IG7760-MUL-43", "talla": "43", "color": "Multicolor", "availability": "AGOTADO"},
  {"sku": "ADI-PRED-IG7760-MUL-42", "talla": "42", "color": "Multicolor", "availability": "DISPONIBLE"}
]
```

`availability` es `DISPONIBLE`, `STOCK_BAJO`, `AGOTADO`, `INDETERMINADO` o `null`
(la lectura falló: el selector se envía igual y nunca se asume AGOTADO). Se
obtiene con **una** lectura masiva de disponibilidad (`_availability_rows`). Sin
cantidades. `POST /carrito/items` repite `variantes` en el `409 VARIANTE_REQUERIDA`.

Agregar una variante AGOTADA no la añade: responde con el mismo selector
(`code: OK`, `requiere_variante: true`) y el texto "La talla 43 (Multicolor) de
<producto> está agotada. Elige otra opción:", con `seleccion` sin el atributo
agotado. Si todas las variantes están agotadas no hay selector: `SKU_AGOTADO` con
"<producto> está agotado en todas sus tallas.". El detalle técnico queda en logs.

## Correlación y observabilidad

El middleware ASGI reutiliza el `X-Correlation-Id` entrante cuando es un UUID
válido (o genera uno), lo devuelve en toda respuesta —incluidos errores y
streaming— y lo deja en `cart.totals_snapshot.correlation_id`. Un fallo de
promociones deja un `WARNING` con `module`, `status`, `code` y `correlation_id`;
nunca se registran payloads, tokens ni datos personales.

Cada operación del carrito (`add`, `update_quantity`, `remove_item`, `clear` y
`GET /carrito`) deja además un `INFO` con `operation`, `completed_ms` y
`correlation_id`: es la medición de latencia del carrito, complementaria a la
duración por ruta que ya expone `GET /metrics`.

## Pruebas

- Unitarias: `tests/unit/mod_cart/` (`test_cart_upstream_reads.py` fija el
  número de lecturas a G6 por mutación)
- Benchmark determinista: `tests/performance/cart_latency_benchmark.py`
- Integración: `tests/integration/mod_cart/`
- Contrato: endpoint ↔ `docs/openapi.json` (tag `mod-cart`)

## Reglas

- No importar `domain/`, `application/` ni `adapters/` de otro módulo.
- No tocar `shared/` sin label `cross-modulo`.
- Un PR de este módulo no modifica archivos de otro `mod-*`.
