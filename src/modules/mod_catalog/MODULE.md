# `mod-catalog` — Catálogo

- **Owner:** @Taller-SW-Web/chatbot
- **Backend:** paquete `mod_catalog`, `basePath` `/catalogo`
- **Frontend:** carpeta `mod-catalog`, rutas `[/]` (tarjetas y bloques de catálogo)
- **Depende de:** nadie en el backend. Su contrato con Productos (G6) es HTTP,
  configurable por `PRODUCTS_MODE`.
- **Contrato:** `docs/openapi.json`, tag `mod-catalog`.

## Responsabilidad

Búsqueda, detalle, disponibilidad, promociones y precio proyectado del catálogo
de Productos, más las reglas puras de producto (variantes, ofertas, similitud,
stock). **No** incluye carrito, checkout ni conversación: la memoria del chat se
lee/escribe con `ConversationContextPort`, implementado por `mod-chat` y
resuelto por la capacidad `conversation_context`.

## Superficie pública

| Tipo | Archivo | Qué expone |
|---|---|---|
| Backend | `public.py` | `provide_product_catalog`, `provide_product_inventory`, `provide_catalog_service`, `ManageCatalogUseCase`, `build_tool_registry` y los esquemas de herramientas (`SearchArguments`, `ProductArguments`, `OrderQueryArguments`, `ClaimConfirmArguments`, `ReturnConfirmArguments`), mǭs las reglas de producto que `mod-cart` reutiliza (`VariantResolver`, `normalize_detail`, `sellable_skus`, `price_projection`, `StockValidator`) |
| Frontend | `public.ts` | Tipos de producto, tarjeta y disponibilidad |

Todo lo demás (`adapters/`, `application/discovery.py`, `application/partial.py`)
es privado.

## Rutas

| Método | Ruta | Caso de uso |
|---|---|---|
| GET | `/api/v1/catalogo/productos` | `ManageCatalogUseCase.search` |
| GET | `/api/v1/catalogo/promociones` | `ManageCatalogUseCase.promotions` |
| GET | `/api/v1/catalogo/productos/{product_id}` | `ManageCatalogUseCase.detail` |
| GET | `/api/v1/catalogo/disponibilidad` | `ManageCatalogUseCase.availability` |

`GET /catalogo/productos` acepta `pagina` con `1 <= pagina <= 1000`; fuera de
rango responde `400 VALIDACION` antes de consultar Productos (#255).

## Dependencias externas

- **G6 Productos** vía `ports/product_repository_port.py` (`ProductCatalogPort`,
  `InventoryPort`), `adapters/products_client.py` e `inventory_client.py`.
- Fixtures de demo en `adapters/seeds/` para `PRODUCTS_MODE=fake`.

## Errores de módulo y 503

Un fallo inesperado (por ejemplo `IntegrityError`) responde
`503 SERVICIO_NO_DISPONIBLE` con un `detail` genérico y `correlationId`; la
excepción y su traza quedan solo en el log interno. Un módulo caído conserva
`modulo` y `Retry-After`. Nunca se publica `type(exc).__name__` (#255).

Una lectura de **colección** (`/productos`, `/promociones`, `/categorias`,
`/marcas`, `/precios` y la disponibilidad comercial) nunca responde
`404 RECURSO_NO_ENCONTRADO` por culpa del proveedor: un `404` de G6, un `404`
con cuerpo HTML (página de error del proxy/edge) o un timeout se traducen a
`503 SERVICIO_NO_DISPONIBLE`, con `Retry-After` si G6 lo envía (#294). Solo las
lecturas de **recurso** conservan su `404` de contrato: el detalle de un
producto inexistente responde `409 PRODUCTO_NO_DISPONIBLE` y el precio de un SKU
sin precio vigente deja el precio vacío ("Precio no disponible").

El degradado no inventa datos: si falla el detalle de un producto, la página
sigue con el resto (`partial`); si falla todo el catálogo, responde `503` para
que el cliente reintente en lugar de leer "no encontrado".

## Normalización de búsqueda

`q` se pliega (mayúsculas y tildes) y descarta conectores y muletillas
conversacionales (`ver`, `todas`, `muéstrame`, `algo`, `quiero`, `busco`,
`necesito`, `tienes`, `por favor` y distancias como `10K`) antes de consultar
Productos; las marcas, modelos y colores se conservan. Una categoría nombrada
en el texto se envía como filtro estructurado y no como parte de `q`
("ver todas las zapatillas" consulta la categoría con `q` vacío).

## Orden de resultados (SPEC-06)

`GET /catalogo/productos` acepta `orden`: `relevancia` (default), `precio_asc`,
`precio_desc`, `nombre_asc`, `nombre_desc`. Productos solo ordena por nombre; el
BFF aplica el orden sobre la página devuelta (hasta 10) y deja los productos sin
precio al final. El orden es de página hasta que Productos publique precio
(A16); `NOVEDAD`/`RELEVANCIA` conservan el orden del proveedor.

## Paginación y resultados vacíos (SPEC-06 Req. 4)

`buscar_productos` agrega `total` y `siguiente` dentro de
`CARRUSEL_PRODUCTOS.datos`. `total` es el entero reportado por Productos (el
total consultado cuando la respuesta es parcial); `siguiente` es el payload de
`BUSCAR_PAGINA` con `pagina` y los filtros normalizados, o `null` en la última
página. `BUSCAR_PAGINA` con solo `pagina` reutiliza `filtrosVigentes`, de modo
que el frontend no reconstruye filtros. Sin resultados, la respuesta trae
`ACCIONES_RAPIDAS` con hasta 3 `BUSCAR_PRODUCTOS` que quitan un filtro activo
(precio máximo, marca, categoría, precio mínimo, talla, color, ofertas o texto
libre), usando solo marcas y categorías reales del catálogo.

`GET /catalogo/productos?soloOfertas=true&pagina=1` (el grid del Home) no puede
filtrar ofertas en G6, así que recorre hasta 5 páginas de 10 productos con un
presupuesto de 8 s y devuelve hasta `tamanio` tarjetas validadas. `total` cuenta
las coincidencias encontradas y `total_scope` es `catalog` si la exploración
agotó el catálogo o `scanned_pages` si se detuvo antes (por el tope de
`tamanio`, el presupuesto o un fallo); `partial` sigue indicando solo datos que
no se pudieron obtener. Desde `pagina=2` se conserva la paginación de G6 por
página. En `pagina=1` `total` es el número de coincidencias del barrido; desde
`pagina=2` es el total de la página de G6, así que no debe compararse entre
páginas.

## Detalle de producto (SPEC-09 Req. 3)

`GET /catalogo/productos/{product_id}` y `ver_detalle_producto` devuelven
`DETALLE_PRODUCTO.datos.producto` con el resumen de tarjeta más estas claves
aditivas (el bloque sigue siendo `dict[str, Any]`; `docs/openapi.json` no cambia):

| Clave | Tipo | Contenido |
|---|---|---|
| `description` | `string \| null` | Descripción completa de G6, sin recortar; `null` si viene vacía. La tarjeta conserva `short_description` (máx. 90). |
| `images[]` | `string[]` | Galería de G6 en orden, sin URLs vacías; si G6 no envía ninguna, la `image` del resumen como única entrada. |
| `characteristics[]` | `{nombre, valor}[]` | Atributos de producto y `variants[].non_identifying_attributes` con nombre y valor resueltos. `valor` acepta string, `{nombre}` o `{valor_id}`; un `valor_id` se resuelve con los nombres del mismo payload (atributos de producto o de variante) y, si no hay nombre, el par se omite: nunca se publica una característica vacía. Un payload que solo trae `valor_id` (como el capturado de G6) devuelve `[]` hasta que G6 envíe el nombre. |

`variants[]` conserva la forma del resumen (`sku`, `talla`, `color`): el
selector no consume la imagen por variante, así que no se publica.

Alternativas cercanas: si una búsqueda con categoría y algún criterio de
acercamiento (marca, talla, color, texto libre `q` o `uso`) no tiene
coincidencias, se repite una sola vez conservando categoría, precio, ofertas y
orden, sin marca, talla, color, uso ni texto libre. Si encuentra productos,
responde "No encontré coincidencias exactas; te muestro opciones cercanas."
con `CARRUSEL_PRODUCTOS` `variant: "alternativas"` (`siguiente: null`) y
conserva las acciones de relajación de los filtros originales.

## Recomendación por tipo de producto

`recomendar_productos` acepta `tipoProducto` opcional (lo que pidió el cliente:
"zapatillas", "polos", "medias"...). Se resuelve con el normalizador de
categorías; si no se resuelve se ignora. Solo vive en la petición que lo nombra.

- Con `tipoProducto` resuelto: se busca solo esa categoría (la palabra de la
  actividad se usa únicamente si es la categoría principal de la actividad).
- Con `uso`/actividad `outfit`: pregunta "¿Para quién es el outfit?" y luego
  recorre las categorías de la actividad (calzado + complementos), al menos un
  producto por categoría.
- Sin tipo ni outfit: solo la categoría principal de la actividad (la primera
  de `ACTIVITY_CATEGORIES`).
- Se muestran de 3 a 5 productos con stock, sin cambios de ranking.
- Actividad fuera de `ACTIVITY_CATEGORIES` (y sin tipo ni outfit) sin productos
  elegibles: texto "Somos una tienda deportiva: no tenemos productos para
  "<actividad>". ¿Te muestro opciones deportivas o casuales?" con
  `ACCIONES_RAPIDAS` `BUSCAR_PRODUCTOS` ("Ver ropa deportiva", "Ver zapatillas
  casuales") y sin carrusel.

## Pruebas

- Unitarias: `tests/unit/mod_catalog/`
- Integración: `tests/integration/mod_catalog/`
- Contrato: endpoint ↔ `docs/openapi.json` (tag `mod-catalog`)
- Caída de G6 simulada (404, HTML, timeout): `tests/unit/mod_catalog/test_catalog_upstream_unavailable.py`

## Reglas

- No importar `domain/`, `application/` ni `adapters/` de otro módulo.
- No tocar `shared/` sin label `cross-modulo`.
- Un PR de este módulo no modifica archivos de otro `mod-*`.
