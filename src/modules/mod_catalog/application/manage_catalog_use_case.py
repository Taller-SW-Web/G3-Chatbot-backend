"""Catalog use case: search, detail and availability (SPEC-06, SPEC-09, SPEC-10).

Orchestrates the Productos ports, resolves references against the
conversation working memory (`ultimoCarrusel`, `filtrosVigentes`) and
returns plain data; handlers wrap it into `ToolResult` blocks. Never
imports FastAPI, httpx or SQLAlchemy.
"""
import asyncio
import logging
import time
import uuid
from decimal import Decimal
from typing import Any

from src.modules.mod_catalog.application.discovery import DiscoveryMixin, block
from src.modules.mod_catalog.application.partial import CommercialRows, PartialRows
from src.modules.mod_catalog.application.product_lookup import (
    MEMORY_CAROUSEL_KEY,
    MEMORY_FILTERS_KEY,
    find_product_by_name,
    resolve_product_id,
)
from src.modules.mod_catalog.application.tools import SearchArguments
from src.modules.mod_catalog.domain.offer_policy import price_projection
from src.modules.mod_catalog.domain.product_normalizer import (
    MAX_CHIPS,
    NormalizedFilters,
    ProductNormalizer,
)
from src.modules.mod_catalog.domain.product_ordering import normalize_order, sort_summaries
from src.modules.mod_catalog.domain.product_projection import (
    detail_characteristics,
    normalize_detail,
    sellable_skus,
)
from src.modules.mod_catalog.domain.similar_products import SimilarProducts
from src.modules.mod_catalog.domain.stock_validator import StockValidator
from src.modules.mod_catalog.domain.variant_resolver import VariantResolver, known_selection
from src.shared.application.tools.tool_context import (
    caller_from_context,
    conversation_id_from_context,
)
from src.shared.domain.module_errors import (
    GENERIC_UNAVAILABLE_TEXT,
    ModuleRequestError,
    ModuleUnavailableError,
)

logger = logging.getLogger(__name__)

LIST_TTL_SECONDS = 600.0
PROMOTION_CACHE_TTL_SECONDS = 60.0
MAX_VARIANTS_PER_PRODUCT = 100
# G6 bulk pricing cost grows with SKU count. Keep each request within the
# existing upstream timeout, with at most four calls in flight and no retries.
PRICE_BATCH_SIZE = 5
PRICE_CONCURRENCY = 4
INVENTORY_BATCH_SIZE = 20
# Stage ceilings override longer configured transport timeouts; no retries.
CATALOG_BUDGET_SECONDS = 14.0
DETAIL_TIMEOUT_SECONDS = 4.0
# Measured on live G6 (2026-11-11): ~0.33 s per SKU, ~3 s per wave of four
# 5-SKU batches. A 10-product page needs two waves, so 4 s dropped real prices.
COMMERCIAL_BUDGET_SECONDS = 8.0
OFFER_DISCOVERY_PAGES = 5
OFFER_DISCOVERY_SECONDS = 12.0
# SPEC-06 Req. 4: a page turn re-runs the normalized filters of the previous search.
FILTER_ARGUMENT_FIELDS = (
    "q", "categoria", "marca", "categoriaId", "marcaId", "precioMin",
    "precioMax", "orden", "soloOfertas", "talla", "color", "uso",
)
MAX_RELAXATIONS = 3
ORDER_PAYLOAD = {
    "RELEVANCIA": "relevancia",
    "PRECIO_ASC": "precio_asc",
    "PRECIO_DESC": "precio_desc",
    "NOMBRE_ASC": "nombre_asc",
    "NOMBRE_DESC": "nombre_desc",
    "NOVEDAD": "relevancia",
}


def json_money(value: Decimal | None) -> float | None:
    """PEN amount for an action payload; never a Decimal that JSON stores as text."""
    return None if value is None else float(value)


def order_payload(value: str | None) -> str | None:
    """Normalized `orden` for `BUSCAR_PAGINA`; `NOVEDAD` keeps the upstream order."""
    if value is None:
        return None
    return ORDER_PAYLOAD.get(normalize_order(value), "relevancia")


def memory_decimal(value) -> Decimal | None:
    return None if value in (None, "") else Decimal(str(value))


class OptionCache:
    """In-process catalog list cache (SPEC-06, SPEC-08).

    Holds categories/brands lists and the 60 s promotions list. Injectable so
    tests and `MODULES_MODE` runs never share stale lists: each use case gets
    its own cache unless the wiring passes a shared instance.
    """

    def __init__(self, ttl_seconds: float = LIST_TTL_SECONDS):
        self._ttl_seconds = ttl_seconds
        self._entries: dict[str, tuple[float, list]] = {}

    def get(self, key: str) -> list | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        cached_at, values = entry
        if time.monotonic() - cached_at >= self._ttl_seconds:
            return None
        return values

    def put(self, key: str, values: list) -> None:
        self._entries[key] = (time.monotonic(), values)

    def clear(self) -> None:
        self._entries.clear()


class CatalogError(Exception):
    def __init__(self, code: str, detail: str = "", *, status=None, retry_after=None):
        self.code = code
        self.detail = detail
        self.status = status
        self.retry_after = retry_after
        super().__init__(detail or code)


class ManageCatalogUseCase(DiscoveryMixin):
    def __init__(
        self,
        catalog,
        inventory,
        conversation_context,
        uow,
        normalizer: ProductNormalizer | None = None,
        option_cache: OptionCache | None = None,
        promotion_cache: OptionCache | None = None,
    ):
        self._catalog = catalog
        self._inventory = inventory
        self._conversation_context = conversation_context
        self._uow = uow
        self._normalizer = normalizer
        self._option_cache = option_cache if option_cache is not None else OptionCache()
        self._variants = VariantResolver()
        self._stock = StockValidator()
        self._similar = SimilarProducts()
        self._promotion_cache = (
            promotion_cache
            if promotion_cache is not None
            else OptionCache(PROMOTION_CACHE_TTL_SECONDS)
        )

    @property
    def inventory(self):
        """Inventory port for punctual availability reads (routers)."""
        return self._inventory

    # -- public orchestration -------------------------------------------------

    async def search(self, args, context, *, discover_offers: bool = False, offer_deadline: float | None = None) -> dict[str, Any]:
        deadline_at = asyncio.get_running_loop().time() + CATALOG_BUDGET_SECONDS - 0.1
        if offer_deadline is not None:
            deadline_at = min(deadline_at, offer_deadline)
        try:
            async with asyncio.timeout(CATALOG_BUDGET_SECONDS):
                return await self._search(args, context, discover_offers=discover_offers, deadline_at=deadline_at)
        except Exception as exc:
            raise self.map_module_error(exc) from exc

    async def _search(self, args, context, *, discover_offers=False, deadline_at=None):
        # The Home lists offers with `pagina=1`; page turns keep the upstream
        # pagination contract so existing clients see one G6 page per request.
        home_offer_discovery = not discover_offers and bool(args.soloOfertas and args.pagina == 1)
        discover_offers = discover_offers or home_offer_discovery
        conversation_id = await self._owned_conversation(context)
        memory = await self._read_memory(conversation_id)
        categories, brands = await asyncio.gather(
            self._cached_list("categories", self._catalog.list_categories),
            self._cached_list("brands", self._catalog.list_brands),
            return_exceptions=True,
        )
        for options in (categories, brands):
            if isinstance(options, Exception):
                raise self.map_module_error(options)
        resumed = self._resume_page(args, memory)
        if resumed is None:
            normalizer = self._normalizer or ProductNormalizer(
                categories=categories, brands=brands
            )
            filters = normalizer.normalize_filters(args.q, args.categoria, args.marca)
        else:
            args, filters = resumed
        if filters.unresolved_category or filters.unresolved_brand:
            return {
                "code": "OK",
                "texto": self._clarifying_question(filters),
                "bloques": self._clarifying_blocks(filters, categories, brands),
            }
        partial = False
        sent_q = filters.q
        siguiente = None
        requested_args = args
        args, price_center = self._price_window(args)
        if discover_offers:
            summaries, total, exhausted, pages_scanned, partial = await self._discover_offer_products(args, filters, deadline_at=deadline_at)
            if home_offer_discovery and not summaries:
                # Keep the empty-search UX (chips, never an empty carousel) and
                # report the scope the bounded scan actually covered.
                return {
                    "code": "OK",
                    "partial": partial,
                    "total": 0,
                    "total_scope": "catalog" if exhausted else "scanned_pages",
                    "texto": (
                        ("Resultado parcial: no pudimos obtener algunos datos; puede haber más ofertas. "
                         if partial else "")
                        + "No encontré productos con esos filtros."
                        + (" La búsqueda es parcial; puede haber más ofertas." if not exhausted else "")
                        + " Prueba quitando un filtro o buscando por categoría."
                    ),
                    "bloques": self._relaxation_block(requested_args, filters, categories, brands),
                }
            scope = "catalog" if exhausted else "scanned_pages"
            text = (f"Encontré {total} productos en oferta en el catálogo con esos filtros."
                    if exhausted else
                    f"Encontré {total} productos en oferta en las páginas consultadas. "
                    "La búsqueda es parcial; puede haber más ofertas en el catálogo.")
            if total > len(summaries):
                text += f" Te muestro {len(summaries)} de esos productos."
        else:
            sent_q = " ".join(part for part in (filters.q, args.uso) if part) or None
            page = await self._search_page(args, filters, use=args.uso)
            if args.uso and not page.get("items"):
                # `uso` is a soft hint: never let it alone empty the results.
                page = await self._search_page(args, filters)
                sent_q = filters.q
            items = page.get("items", [])
            if not items:
                alternatives = await self._nearby_alternatives(
                    args, filters, categories, brands,
                    conversation_id=conversation_id, memory=memory, deadline_at=deadline_at,
                    price_center=price_center,
                )
                if alternatives is not None:
                    return alternatives
                return {
                    "code": "OK",
                    "total": 0,
                    "total_scope": "page" if args.soloOfertas or args.talla or args.color else "catalog",
                    "texto": (
                        "No encontré productos con esos filtros. "
                        "Prueba quitando un filtro o buscando por categoría."
                    ),
                    "bloques": self._relaxation_block(requested_args, filters, categories, brands),
                }
            local_filter = args.talla is not None or args.color is not None
            summaries = await self._summarize(
                items[:10], requested_size=args.talla, requested_color=args.color, deadline_at=deadline_at,
            )
            partial = summaries.partial
            if local_filter:
                summaries = [row for row in summaries if row["variants"]]
            if args.soloOfertas:
                summaries = [row for row in summaries if row["offer_price"] is not None]
            total = len(summaries) if args.soloOfertas or local_filter else page.get("total", len(summaries))
            scope = "page" if args.soloOfertas or local_filter else "catalog"
            if not summaries:
                # Local filters can empty the page: never render an empty carousel.
                alternatives = await self._nearby_alternatives(
                    args, filters, categories, brands,
                    conversation_id=conversation_id, memory=memory, deadline_at=deadline_at,
                    price_center=price_center,
                )
                if alternatives is not None:
                    return alternatives
                return {
                    "code": "OK",
                    "partial": partial,
                    "total": 0,
                    "total_scope": scope,
                    "texto": (("Resultado parcial: no pudimos obtener algunos datos; puede haber más ofertas. " if partial else "") +
                        "No encontré productos con esos filtros en esta página. "
                        "Prueba quitando un filtro o buscando por categoría."
                    ),
                    "bloques": self._relaxation_block(requested_args, filters, categories, brands),
                }
            if price_center is not None:
                summaries.sort(
                    key=lambda row: (
                        abs(float(row.get("price")) - price_center)
                        if row.get("price") is not None else float("inf"),
                        float(row.get("price") or 0),
                    )
                )
                for index, row in enumerate(summaries, 1):
                    row["ref"] = index
            where = " en esta página" if scope == "page" else ""
            text = (f"Encontré {total} productos{where}; en pantalla se muestran {len(summaries)} "
                    "con precio y disponibilidad."
                    if total > len(summaries) else
                    f"Encontré {total} productos{where} y se muestran en pantalla con precio y disponibilidad.")
            if price_center is not None:
                text = (
                    f"Interpreté {_soles(price_center)} como un rango aproximado "
                    f"({_soles(args.precioMin)} a {_soles(args.precioMax)}). " + text
                )
            siguiente = self._next_page(args, filters, sent_q, page.get("total"))
        if partial:
            text = text.replace("con precio y disponibilidad", "con los datos obtenidos")
            if discover_offers:
                text = text.replace("La búsqueda es parcial; puede haber más ofertas en el catálogo.",
                                    "La búsqueda es parcial: no pudimos consultar todo el catálogo ahora; puede haber más ofertas.")
            else:
                text += (" Resultado parcial: no pudimos obtener algunos productos o datos" +
                         ("; puede haber más ofertas." if args.soloOfertas else "."))
        summaries = sort_summaries(summaries, getattr(args, "orden", None))
        for index, row in enumerate(summaries, 1):
            row["ref"] = index
        memory[MEMORY_CAROUSEL_KEY] = [s["product_id"] for s in summaries]
        memory[MEMORY_FILTERS_KEY] = {
            # Keep the user's text for chips/refinement; G6 received the normalized text.
            "q": args.q,
            "q_normalized": sent_q,
            "category_id": args.categoriaId or filters.category_id,
            "brand_id": args.marcaId or filters.brand_id,
            "precio_min": str(args.precioMin) if args.precioMin is not None else None,
            "precio_max": str(args.precioMax) if args.precioMax is not None else None,
            "orden": args.orden,
            "solo_ofertas": args.soloOfertas,
            "talla": args.talla,
            "color": args.color,
        }
        await self._save_memory(conversation_id, memory)
        return {
            "code": "OK",
            "texto": text,
            "bloques": [{
                "id": uuid.uuid4().hex,
                "tipo": "CARRUSEL_PRODUCTOS",
                "datos": {
                    "productos": summaries,
                    "partial": partial,
                    "total": total,
                    "siguiente": siguiente,
                },
            }],
            "total": total,
            "partial": partial,
            "total_scope": scope,
            **({"complete": exhausted, "pages_scanned": pages_scanned} if discover_offers else {}),
        }

    @staticmethod
    def _price_window(args) -> tuple[Any, float | None]:
        """«de 400» means around 400; an explicit exact price stays exact (#385).

        The LLM sends ``precioMin == precioMax`` for a single price and sets
        ``precioExacto`` only when the customer says "exactamente". For the
        approximate case the search widens ±10% and the caller sorts by distance.
        """
        if (
            args.precioExacto is True
            or args.precioMin is None
            or args.precioMax is None
            or args.precioMin != args.precioMax
        ):
            return args, None
        center = float(args.precioMin)
        delta = round(center * 0.10, 2)
        low = max(0.0, round(center - delta, 2))
        high = round(center + delta, 2)
        return args.model_copy(update={"precioMin": low, "precioMax": high}), center

    async def _nearby_alternatives(
        self, args, filters, categories, brands, *, conversation_id, memory, deadline_at,
        price_center: float | None = None,
    ) -> dict[str, Any] | None:
        """One extra search with every narrowing input dropped (SPEC-06 "Alternativas cercanas").

        Runs when the search had a category plus at least one narrowing input:
        brand, size, color, free text `q` or `uso`. A category alone would just
        repeat the empty search, so it does not qualify. Keeps category, price
        range, `soloOfertas` and `orden`; `q`, `uso` and brand/size/color are
        dropped because after category/brand normalization they only hold
        leftovers (brand, color, model) that would re-empty the retry. Returns
        None when it does not apply or finds nothing, so the caller keeps the
        classic "Sin resultados" answer. Never recurses: it is the only retry.
        """
        category_id = args.categoriaId or filters.category_id
        brand_id = args.marcaId or filters.brand_id
        narrowed = (
            brand_id is not None
            or args.talla is not None
            or args.color is not None
            or filters.q is not None
            or args.uso is not None
            or price_center is not None
        )
        if not category_id or not narrowed:
            return None
        retry_args = args.model_copy(update={
            "q": None, "marca": None, "marcaId": None, "talla": None, "color": None,
            "uso": None, "pagina": 1,
            **({"precioMin": None, "precioMax": None} if price_center is not None else {}),
        })
        retry_filters = NormalizedFilters(category_id=category_id)
        page = await self._search_page(retry_args, retry_filters)
        items = page.get("items", [])
        if not items:
            return None
        rows = await self._summarize(items[:10], deadline_at=deadline_at)
        partial = rows.partial
        summaries: list[dict[str, Any]] = list(rows)
        if args.soloOfertas:
            summaries = [row for row in summaries if row["offer_price"] is not None]
        if not summaries:
            return None
        scope = "page" if args.soloOfertas else "catalog"
        total = len(summaries) if args.soloOfertas else page.get("total", len(summaries))
        if price_center is not None:
            summaries = [row for row in summaries if row.get("price") is not None]
            summaries.sort(
                key=lambda row: (
                    abs(float(row["price"]) - price_center),
                    float(row["price"]),
                )
            )
            summaries = summaries[:5]
            total = len(summaries)
        else:
            summaries = sort_summaries(summaries, args.orden)
        for index, row in enumerate(summaries, 1):
            row["ref"] = index
        memory[MEMORY_CAROUSEL_KEY] = [s["product_id"] for s in summaries]
        memory[MEMORY_FILTERS_KEY] = {
            # What the carousel really shows: the retry filters, not the original ones.
            "q": None,
            "q_normalized": None,
            "category_id": category_id,
            "brand_id": None,
            "precio_min": str(args.precioMin) if args.precioMin is not None else None,
            "precio_max": str(args.precioMax) if args.precioMax is not None else None,
            "orden": args.orden,
            "solo_ofertas": args.soloOfertas,
            "talla": None,
            "color": None,
        }
        await self._save_memory(conversation_id, memory)
        text = "No encontré coincidencias exactas; te muestro opciones cercanas."
        if price_center is not None:
            text = (
                f"No encontré opciones en el rango aproximado de {_soles(price_center)}; "
                f"te muestro las más cercanas."
            )
        if partial:
            text += " Resultado parcial: no pudimos obtener algunos productos o datos."
        return {
            "code": "OK",
            "texto": text,
            "bloques": [
                {
                    "id": uuid.uuid4().hex,
                    "tipo": "CARRUSEL_PRODUCTOS",
                    "datos": {
                        "productos": summaries,
                        "partial": partial,
                        "total": total,
                        "variant": "alternativas",
                        # Alternatives are not a page of the original filters: no page turn.
                        "siguiente": None,
                    },
                },
                *self._relaxation_block(args, filters, categories, brands),
            ],
            "total": total,
            "partial": partial,
            "total_scope": scope,
        }

    async def _search_page(self, args, filters, *, use: str | None = None) -> dict[str, Any]:
        query = " ".join(part for part in (filters.q, use) if part) or None
        return await self._catalog.search_products(
            q=query,
            category_id=args.categoriaId or filters.category_id,
            brand_id=args.marcaId or filters.brand_id,
            channel=args.canal,
            page=args.pagina,
            size=args.tamanio,
            state=args.estado,
            min_price=args.precioMin,
            max_price=args.precioMax,
        )

    @staticmethod
    def _resume_page(args, memory):
        """Arguments and filters of the previous search for a bare page turn (SPEC-06 Req. 4).

        `BUSCAR_PAGINA` may arrive with only `pagina`: the normalized filters live in
        `filtrosVigentes`, so the page keeps what the first search actually queried.
        """
        if args.pagina <= 1:
            return None
        if any(getattr(args, field) is not None for field in FILTER_ARGUMENT_FIELDS):
            return None
        saved = memory.get(MEMORY_FILTERS_KEY)
        if not isinstance(saved, dict) or not saved:
            return None
        filters = NormalizedFilters(
            q=saved.get("q_normalized"),
            category_id=saved.get("category_id"),
            brand_id=saved.get("brand_id"),
        )
        resumed = args.model_copy(update={
            "precioMin": memory_decimal(saved.get("precio_min")),
            "precioMax": memory_decimal(saved.get("precio_max")),
            "orden": saved.get("orden"),
            "soloOfertas": saved.get("solo_ofertas"),
            "talla": saved.get("talla"),
            "color": saved.get("color"),
        })
        return resumed, filters

    @staticmethod
    def _next_page(args, filters, sent_q, upstream_total) -> dict[str, Any] | None:
        """`BUSCAR_PAGINA` payload for the next page, or None when there is none.

        `talla`/`color` are local hints and are not part of the published payload;
        offering a page without them would silently change the search.
        """
        if args.talla is not None or args.color is not None:
            return None
        if not isinstance(upstream_total, int) or upstream_total <= args.pagina * args.tamanio:
            return None
        return {
            "pagina": args.pagina + 1,
            "q": sent_q,
            "categoriaId": args.categoriaId or filters.category_id,
            "marcaId": args.marcaId or filters.brand_id,
            "precioMin": json_money(args.precioMin),
            "precioMax": json_money(args.precioMax),
            "orden": order_payload(args.orden),
            "soloOfertas": args.soloOfertas,
        }

    @classmethod
    def _relaxation_block(cls, args, filters, categories, brands) -> list[dict]:
        actions = cls._relaxation_actions(args, filters, categories, brands)
        return [block("ACCIONES_RAPIDAS", {"acciones": actions})] if actions else []

    @classmethod
    def _relaxation_actions(cls, args, filters, categories, brands) -> list[dict]:
        """Up to three `BUSCAR_PRODUCTOS` chips, most restrictive filter first.

        Each chip removes exactly one active filter and keeps the normalized ones;
        no option is invented (brand/category names come from the real catalogs).
        """
        base = {
            key: value for key, value in {
                "q": filters.q,
                "categoriaId": args.categoriaId or filters.category_id,
                "marcaId": args.marcaId or filters.brand_id,
                "precioMin": json_money(args.precioMin),
                "precioMax": json_money(args.precioMax),
                "orden": order_payload(args.orden),
                "soloOfertas": True if args.soloOfertas else None,
                "talla": args.talla,
                "color": args.color,
            }.items() if value not in (None, "")
        }
        # Labels are customer actions, never internal filter names (#384).
        category = (cls._option_name(categories, ("category_id", "categoria_id"), base["categoriaId"])
                    if "categoriaId" in base else None)
        drops: list[tuple[str, str]] = []
        if "precioMax" in base:
            drops.append(("precioMax", f"Ver también las de más de {_soles(base['precioMax'])}"))
        if "marcaId" in base:
            name = cls._option_name(brands, ("brand_id", "marca_id"), base["marcaId"])
            drops.append(("marcaId", f"Ver otras marcas además de {name}" if name else "Ver todas las marcas"))
        # Dropping the category the customer asked for only makes sense when
        # something else narrows the search ("running" in the whole catalog).
        if "categoriaId" in base and len(base) > 1 + ("orden" in base):
            drops.append(("categoriaId", f"Buscar “{base['q']}” en todo el catálogo" if "q" in base
                          else "Ver en todas las categorías"))
        if "precioMin" in base:
            drops.append(("precioMin", f"Ver también las de menos de {_soles(base['precioMin'])}"))
        if "talla" in base:
            drops.append(("talla", "Ver en todas las tallas"))
        if "color" in base:
            drops.append(("color", "Ver en todos los colores"))
        if "soloOfertas" in base:
            drops.append(("soloOfertas", "Ver también sin oferta"))
        if "q" in base:
            only_text = len(base) == 1 + ("orden" in base)
            drops.append(("q", f"Ver todo en {category}" if category
                          else "Ver todos los productos" if only_text else f"Ver sin “{base['q']}”"))
        return [
            {
                "id": "BUSCAR_PRODUCTOS",
                "etiqueta": label,
                "payload": {key: value for key, value in base.items() if key != dropped},
            }
            for dropped, label in drops[:MAX_RELAXATIONS]
        ]

    @staticmethod
    def _option_name(options, keys: tuple[str, ...], value) -> str | None:
        for option in options:
            if any(option.get(key) == value for key in keys):
                name = option.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
        return None

    async def _discover_offer_products(self, args, filters, *, deadline_at=None):
        """Scan bounded pages for chat discovery and the Home offer list.

        REST page 1 with `soloOfertas` uses this path; page turns keep upstream
        pagination. At most 50 unique products, ten concurrent detail reads per
        page and the existing per-product commercial caps. Retain only validated
        pages on failure. Products reached by an active automatic promotion are
        included even when Pricing has no `precio_oferta` (#405).
        """
        summaries = []
        seen = set()
        exhausted = False
        pages_scanned = 0
        incomplete = False
        ceiling = asyncio.get_running_loop().time() + OFFER_DISCOVERY_SECONDS
        deadline = asyncio.timeout_at(min(ceiling, deadline_at) if deadline_at is not None else ceiling)
        try:
            async with deadline:
                loop = asyncio.get_running_loop()
                try:
                    promotions = await self.promotions()
                except Exception:
                    promotions = []
                for number in range(1, OFFER_DISCOVERY_PAGES + 1):
                    started = loop.time()
                    page = await self._catalog.search_products(
                        q=filters.q, category_id=args.categoriaId or filters.category_id,
                        brand_id=args.marcaId or filters.brand_id, channel=args.canal,
                        page=number, size=10, state=args.estado,
                        min_price=args.precioMin, max_price=args.precioMax,
                    )
                    items = page.get("items", [])
                    unique = []
                    for item in items[:10]:
                        pid = str(item["product_id"])
                        if pid not in seen:
                            seen.add(pid)
                            unique.append(item)
                    rows = await self._summarize(unique, requested_size=args.talla, requested_color=args.color,
                                                 deadline_at=deadline.when())
                    pricing_rows = [
                        row for row in rows
                        if row["offer_price"] is not None
                        and (not (args.talla or args.color) or row["variants"])
                    ]
                    summaries.extend(pricing_rows)
                    pricing_ids = {id(row) for row in pricing_rows}
                    pages_scanned += 1
                    if promotions:
                        remaining = (deadline.when() or 0) - loop.time()
                        if remaining > 0.6:
                            await self._apply_promotions(rows, promotions, deadline_at=deadline.when())
                        else:
                            incomplete = True
                    incomplete = incomplete or rows.partial
                    summaries.extend(
                        row for row in rows
                        if id(row) not in pricing_ids
                        and row["offer_price"] is not None
                        and (not (args.talla or args.color) or row["variants"])
                    )
                    total = page.get("total")
                    exhausted = not items or (isinstance(total, int) and number * 10 >= total)
                    if rows.rate_limited:
                        incomplete = True
                        break
                    if exhausted or len(summaries) >= args.tamanio:
                        break
                    if loop.time() - started > (deadline.when() or 0) - loop.time():
                        # Another page would not fit: answer now with the validated
                        # pages instead of waiting for the deadline to discard it.
                        incomplete = True
                        break
        except Exception as exc:
            if not pages_scanned:
                raise self.map_module_error(exc) from exc
            incomplete = True
        # Count every validated match, including those beyond the carousel size.
        # `incomplete` means data was not obtained; a bounded scan that simply
        # stopped at the carousel size is not a failure.
        return summaries[:args.tamanio], len(summaries), exhausted and not incomplete, pages_scanned, incomplete

    async def _apply_promotions(self, rows, promotions, *, deadline_at=None):
        """Fill effective offer price from G6 automatic promotions (#405).

        Pricing only publishes explicit `precio_oferta`. The promotions engine
        can discount a product through a campaign, so each product without a
        Pricing offer is evaluated with a one-unit line. Failures are ignored:
        the page keeps its Pricing offers and is marked partial by the caller.
        """
        by_id = {
            str(promo.get("promotion_id")): promo
            for promo in promotions
            if isinstance(promo, dict) and promo.get("promotion_id")
        }
        candidates = []
        for row in rows:
            if row.get("offer_price") is not None or row.get("price") is None:
                continue
            variants = row.get("variants") or []
            sku = row.get("single_sku") or (variants[0].get("sku") if variants else None)
            if sku:
                candidates.append((row, str(sku)))
        if not candidates:
            return
        semaphore = asyncio.Semaphore(5)

        async def evaluate(row, sku):
            async with semaphore:
                try:
                    result = await self._catalog.evaluate_promotions(
                        [{"sku": sku, "quantity": 1}], channel_id="CHATBOT"
                    )
                    discount = float(result.get("discount_amount") or 0)
                    if discount <= 0:
                        return
                    regular = float(row.get("regular_price") or row["price"])
                    effective = float(result.get("result_amount") or (regular - discount))
                    if effective <= 0 or effective >= regular:
                        return
                    row["price"] = effective
                    row["price_text"] = f"S/ {effective:.2f}"
                    row["regular_price"] = f"{regular:.2f}"
                    row["offer_price"] = f"{effective:.2f}"
                    row["savings_pct"] = int(round((regular - effective) / regular * 100))
                    promo = by_id.get(str(result.get("promotion_id") or ""))
                    row["offer_valid_until"] = promo.get("valid_until") if promo else None
                except Exception:
                    return

        budget = max(0.0, (deadline_at - asyncio.get_running_loop().time() - 0.5) if deadline_at else 2.0)
        if budget <= 0:
            return
        try:
            async with asyncio.timeout(budget):
                await asyncio.gather(*(evaluate(row, sku) for row, sku in candidates))
        except TimeoutError:
            return

    async def detail(self, args, context) -> dict[str, Any]:
        conversation_id = await self._owned_conversation(context)
        memory = await self._read_memory(conversation_id)
        product_id = resolve_product_id(
            memory, producto_ref=args.productoRef, product_id=args.product_id
        )
        if product_id is None and args.nombre:
            product_id, answer = await self._resolve_by_name(args.nombre, context)
            if product_id is None:
                return answer
        if product_id is None:
            return {
                "code": "OK",
                "texto": "¿De qué producto quieres el detalle? Dime el número del carrusel.",
                "bloques": [],
            }
        try:
            data = await self._catalog.get_product_detail(product_id)
        except Exception as exc:
            raise self.map_module_error(exc, inactive=True) from exc
        summary = (await self._summarize([data], prefetched={product_id: data}))[0]
        producto = {**summary, **self._detail_extras(data, summary)}
        try:
            extras = await self.cross_sell(product_id, context)
        except Exception:
            extras = []  # Merchandising cannot break a successful detail read.
        return {
            "code": "OK",
            "texto": self._detail_text(summary),
            "bloques": [{
                "id": uuid.uuid4().hex,
                "tipo": "DETALLE_PRODUCTO",
                "datos": {"producto": producto},
            }, *extras],
        }

    async def availability(self, args, context) -> dict[str, Any]:
        conversation_id = await self._owned_conversation(context)
        memory = await self._read_memory(conversation_id)
        product_id = resolve_product_id(
            memory, producto_ref=args.productoRef, product_id=args.product_id
        )
        if product_id is None and args.nombre:
            product_id, answer = await self._resolve_by_name(args.nombre, context)
            if product_id is None:
                return answer
        if product_id is None:
            return {
                "code": "OK",
                "texto": "¿La disponibilidad de qué producto consulto?",
                "bloques": [],
            }
        try:
            data = await self._catalog.get_product_detail(product_id)
        except Exception as exc:
            raise self.map_module_error(exc, inactive=True) from exc
        match = self._variants.resolve(
            data, size=getattr(args, "talla", None),
            color=getattr(args, "color", None),
        )
        if match.sku is None:
            if match.missing:
                return {
                    "code": "OK",
                    "texto": f"¿En qué {' y '.join(match.missing)} lo buscas?",
                    "bloques": [{
                        "id": uuid.uuid4().hex,
                        "tipo": "SELECTOR_VARIANTE",
                        "datos": {
                            "product_id": product_id,
                            "faltantes": list(match.missing),
                            "seleccion": known_selection(
                                getattr(args, "talla", None),
                                getattr(args, "color", None),
                            ),
                        },
                    }],
                }
            return {
                "code": "OK",
                "texto": "Esa combinación no existe. Te muestro alternativas cercanas.",
                "bloques": [],
            }
        statuses = await self._status_by_sku([match.sku], strict=True)
        if match.sku not in statuses:
            return {"code": "OK", "texto": "No pudimos consultar la disponibilidad en este momento, intenta de nuevo.",
                    "missing_data": ["availability"], "bloques": []}
        if statuses[match.sku] == "INDETERMINADO":
            return {"code": "OK", "texto": "No puedo confirmar el stock ahora mismo.", "bloques": []}
        check = self._stock.check_row({"sku": match.sku, "status": statuses[match.sku]})
        if check.ok and not check.warning:
            return {"code": "OK", "texto": "Sí, hay stock disponible.", "bloques": []}
        if check.ok:
            return {
                "code": "OK",
                "texto": "Quedan pocas unidades. Si te interesa, agrégalo pronto.",
                "bloques": [],
            }
        reference = await self._reference_price({**data, "variants": [{"sku": match.sku}]})
        similar = await self._find_similar(data, reference) if reference is not None else []
        return {
            "code": "OK",
            "texto": "Ese SKU está agotado. Te muestro alternativas similares.",
            "bloques": [{
                "id": uuid.uuid4().hex,
                "tipo": "CARRUSEL_PRODUCTOS",
                "datos": {"productos": similar},
            }] if similar else [],
        }

    # -- internals ------------------------------------------------------------

    async def _resolve_by_name(self, name: str, context) -> tuple[str | None, dict[str, Any]]:
        """Product id for a product name, or a ready answer when it is missing or ambiguous.

        Exact (accent-insensitive) name wins; otherwise a single candidate whose name is
        contained in the request (or the reverse); otherwise a short carousel to choose from.
        """
        try:
            lookup = await find_product_by_name(self._catalog, name)
        except Exception as exc:
            raise self.map_module_error(exc) from exc
        if not lookup.found:
            return None, {
                "code": "OK",
                "texto": f"No encontré un producto llamado {name}. ¿Puedes darme más detalle?",
                "bloques": [],
            }
        if lookup.product_id is not None:
            return lookup.product_id, {}
        choices = await self.search(SearchArguments(q=name, tamanio=5), context)
        choices["texto"] = f"Encontré varios productos parecidos a {name}. ¿Cuál te interesa?"
        return None, choices

    async def _owned_conversation(self, context):
        """Id of the owned conversation, or None for memory-less direct reads.

        REST calls without a chat context skip the carousel memory (ordinals
        stay unavailable) but can still search by explicit ids.
        """
        conversation_id = conversation_id_from_context(context)
        if conversation_id is None:
            return None
        caller = caller_from_context(context)
        if caller is None:
            raise CatalogError("RECURSO_NO_ENCONTRADO", "missing caller")
        if await self._conversation_context.find_owned(conversation_id, caller) is None:
            raise CatalogError("RECURSO_NO_ENCONTRADO", "conversation not found")
        return conversation_id

    async def _read_memory(self, conversation_id) -> dict:
        if conversation_id is None:
            return {}
        return await self._conversation_context.get_context(conversation_id)

    async def _save_memory(self, conversation_id, memory: dict) -> None:
        if conversation_id is None:
            return
        try:
            await self._conversation_context.save_context(conversation_id, memory)
            await self._uow.commit()
        except BaseException:
            await self._uow.rollback()
            raise

    async def _cached_list(self, key: str, loader) -> list:
        cached = self._option_cache.get(key)
        if cached is not None:
            return cached
        values = await loader()
        self._option_cache.put(key, values)
        return values

    async def _summarize(
        self, items: list[dict], prefetched: dict[str, dict] | None = None,
        *, positive_stock_only: bool = False, requested_size: str | None = None,
        requested_color: str | None = None, deadline_at: float | None = None,
    ) -> PartialRows:
        """Summaries for up to 10 carousel items, batching the fan-out.

        Details are fetched concurrently; prices use bounded small batches and
        availability uses bulk reads. Every selected SKU is inspected.
        """
        prefetched = prefetched or {}
        partial = False
        detail_error = None
        resolved: list[tuple[int, dict]] = []
        missing: list[tuple[int, str]] = []
        for position, item in enumerate(items[:10], start=1):
            product_id = str(item.get("product_id", ""))
            data = prefetched.get(product_id)
            if data is None:
                missing.append((position, product_id))
            else:
                resolved.append((position, data))
        if missing:
            fetched = await asyncio.gather(
                *(self._bounded_detail(pid, deadline_at=deadline_at) for _, pid in missing),
                return_exceptions=True,
            )
            for (position, _), detail in zip(missing, fetched, strict=True):
                if isinstance(detail, ModuleRequestError) and detail.status == 404:
                    continue
                if isinstance(detail, Exception):
                    if getattr(detail_error, "status", None) != 429:
                        detail_error = detail
                    partial = True
                    continue
                if not isinstance(detail, dict):
                    detail_error = ValueError("invalid detail")
                    partial = True
                    continue
                resolved.append((position, detail))
        if getattr(detail_error, "status", None) == 429:
            raise self.map_module_error(detail_error or ValueError("rate limited"))
        if not resolved and detail_error is not None:
            raise self.map_module_error(detail_error)
        resolved.sort(key=lambda entry: entry[0])
        # Bound commercial fan-out, selecting requested attributes before the cap.
        resolved = [
            (position, {**data, "variants": [
                variant for variant in normalize_detail(data)["variants"]
                if (requested_size is None or str(variant.get("talla")).casefold() == requested_size.casefold())
                and (requested_color is None or str(variant.get("color")).casefold() == requested_color.casefold())
            ][:MAX_VARIANTS_PER_PRODUCT]})
            for position, data in resolved
        ]
        if requested_size is not None or requested_color is not None:
            resolved = [(position, data) for position, data in resolved if data["variants"]]
        skus = [sku for _, data in resolved for sku in sellable_skus(data)]
        budget = (max(0, deadline_at - asyncio.get_running_loop().time() - 0.02)
                  if deadline_at is not None else COMMERCIAL_BUDGET_SECONDS)
        stop = asyncio.Event()
        prices, statuses = await asyncio.gather(
            self._prices_by_sku(skus, stop=stop, budget=budget), self._status_by_sku(skus, stop=stop, budget=budget)
        ) if skus else ({}, {})
        rows = [
            self._summary(data, position, prices, statuses, positive_stock_only=positive_stock_only,
                          requested_size=requested_size, requested_color=requested_color)
            for position, data in resolved
        ]
        if rows and not any(row["price"] is not None for row in rows):
            errors = [getattr(result, "error", None) for result in (prices, statuses)]
            error = next((e for e in errors if getattr(e, "status", None) == 429), None)
            raise self.map_module_error(error or errors[0] or ValueError("no validated prices"))
        return PartialRows(rows, partial=partial or any(row.get("missing_data") for row in rows),
                           rate_limited=any(getattr(getattr(result, "error", None), "status", None) == 429
                                            for result in (prices, statuses))
                           or getattr(detail_error, "status", None) == 429)

    async def _bounded_detail(self, product_id, *, deadline_at=None):
        budget = (max(0, deadline_at - asyncio.get_running_loop().time() - 0.05)
                  if deadline_at is not None else DETAIL_TIMEOUT_SECONDS)
        async with asyncio.timeout(min(DETAIL_TIMEOUT_SECONDS, budget)):
            return await self._catalog.get_product_detail(product_id)

    async def _prices_by_sku(self, skus: list[str], *, stop=None, budget=None) -> dict[str, dict]:
        rows = CommercialRows()
        clean = list(dict.fromkeys(skus))

        async def read(batch):
            try:
                result = await self._catalog.get_prices(batch)
                for row in result:
                    if not isinstance(row, dict) or row.get("sku") not in batch:
                        continue
                    try:
                        projection = price_projection(row)
                    except (ValueError, TypeError, ArithmeticError):
                        continue
                    if projection["price"] is not None:
                        rows[row["sku"]] = row
            except Exception as exc:
                rows.record_error(exc)
                if stop is not None and getattr(exc, "status", None) == 429:
                    stop.set()

        try:
            async with asyncio.timeout(min(COMMERCIAL_BUDGET_SECONDS, budget) if budget is not None else COMMERCIAL_BUDGET_SECONDS):
                for start in range(0, len(clean), PRICE_BATCH_SIZE * PRICE_CONCURRENCY):
                    if stop is not None and stop.is_set():
                        break
                    window = clean[start:start + PRICE_BATCH_SIZE * PRICE_CONCURRENCY]
                    await asyncio.gather(*(read(window[offset:offset + PRICE_BATCH_SIZE])
                                           for offset in range(0, len(window), PRICE_BATCH_SIZE)))
                    if getattr(rows.error, "status", None) == 429:
                        break
        except TimeoutError as exc:
            rows.record_error(exc)
        return rows

    async def _status_by_sku(self, skus: list[str], *, strict=False, stop=None, budget=None) -> dict[str, str]:
        clean = list(dict.fromkeys(skus))
        statuses = CommercialRows()
        try:
            async with asyncio.timeout(min(COMMERCIAL_BUDGET_SECONDS, budget) if budget is not None else COMMERCIAL_BUDGET_SECONDS):
                for start in range(0, len(clean), INVENTORY_BATCH_SIZE):
                    if stop is not None and stop.is_set():
                        break
                    batch = clean[start:start + INVENTORY_BATCH_SIZE]
                    try:
                        rows = await self._inventory.get_availability(batch)
                    except Exception as exc:
                        statuses.record_error(exc)
                        if stop is not None and getattr(exc, "status", None) == 429:
                            stop.set()
                        if strict and getattr(exc, "status", None) not in (400, 422):
                            raise
                        if getattr(exc, "status", None) == 429:
                            break
                        continue
                    for row in rows:
                        if (isinstance(row, dict) and isinstance(row.get("sku"), str)
                                and row["sku"] in batch and isinstance(row.get("status"), str) and row["status"] in {
                                    "DISPONIBLE", "STOCK_BAJO", "AGOTADO", "INDETERMINADO"}):
                            statuses[row["sku"]] = row["status"]
        except Exception as exc:
            if strict:
                raise self.map_module_error(exc) from exc
            statuses.record_error(exc)
        return statuses

    @staticmethod
    def _price_from_skus(skus: list[str], prices: dict) -> Decimal | None:
        amounts = [price_projection(prices[sku])["price"]
                   for sku in skus if sku in prices]
        return min((value for value in amounts if value is not None), default=None)

    def _summary(
        self, data: dict, position: int, prices: dict, statuses: dict,
        *, positive_stock_only: bool = False, requested_size: str | None = None,
        requested_color: str | None = None,
    ) -> dict[str, Any]:
        data = normalize_detail(data)
        variants = data["variants"]
        if requested_size is not None:
            variants = [v for v in variants if str(v.get("talla")).casefold() == requested_size.casefold()]
        if requested_color is not None:
            variants = [v for v in variants if str(v.get("color")).casefold() == requested_color.casefold()]
        skus = sellable_skus(data)
        if requested_size is not None or requested_color is not None:
            skus = [str(v["sku"]) for v in variants if v.get("sku")]
        pricing_skus = [sku for sku in skus if statuses.get(sku) in {
            "DISPONIBLE", "STOCK_BAJO"}] if positive_stock_only else [
                sku for sku in skus if statuses.get(sku) != "AGOTADO"]
        if not pricing_skus and not positive_stock_only:
            pricing_skus = skus
        try:
            projections = [price_projection(prices[sku]) for sku in pricing_skus if sku in prices]
            projection = min((p for p in projections if p["price"] is not None),
                             key=lambda p: p["price"], default=price_projection({}))
        except ValueError as exc:
            raise self.map_module_error(exc) from exc
        price = projection["price"]
        name = str(data.get("name", ""))
        description = data.get("description") or name
        images = data.get("images") or []
        missing_availability = not skus or any(sku not in statuses for sku in skus)
        badge = None if missing_availability else self._badge(statuses, skus)
        # Un badge None con todos los estados presentes también es dato
        # faltante: mezclas como AGOTADO + INDETERMINADO no se representan.
        availability_missing = missing_availability or badge is None
        return {
            "ref": position,
            "product_id": str(data.get("product_id", "")),
            "name": name,
            "brand": data.get("brand_name"),
            "brand_id": data.get("brand_id"),
            "image": images[0] if images else None,
            **projection,
            "price_text": f"S/ {price:.2f}" if price is not None else "Precio no disponible",
            "short_description": str(description)[:90],
            "has_variants": bool(data.get("tiene_variantes") or variants),
            "single_sku": skus[0] if len(skus) == 1 else None,
            # An absent status leaves the card without a badge, never "Disponible" (A17).
            "availability": badge,
            "missing_data": (["price"] if price is None else []) + (
                ["availability"] if availability_missing else []),
            "variants": [
                {"sku": str(v.get("sku")), "talla": v.get("talla"), "color": v.get("color")}
                for v in variants if v.get("sku")
            ],
        }

    @staticmethod
    def _detail_text(summary: dict[str, Any]) -> str:
        """Two-line summary for the detail (SPEC-09 Req. 3), only from tool data.

        Line 1: name and price, with the regular price when there is an offer.
        Line 2: sizes and colors from the variants and a question to move on
        (issue #388). Nothing comes from the LLM or the catalog description.
        """
        name, price_text = summary["name"], summary["price_text"]
        offer, regular = summary.get("offer_price"), summary.get("regular_price")
        if offer is not None and regular is not None and Decimal(str(regular)) > Decimal(str(offer)):
            first = f"{name} está en oferta a {price_text} (precio regular S/ {Decimal(str(regular)):.2f})."
        else:
            first = f"{name}: {price_text}."
        variants = summary.get("variants") or []
        sizes = _ordered_values(variant.get("talla") for variant in variants)
        colors = _ordered_values(variant.get("color") for variant in variants)
        facts = [label + _spanish_list(values) for label, values in
                 (("Tallas: ", sizes), ("Colores: ", colors)) if values]
        if summary.get("availability") == "AGOTADO":
            question = "Ahora está agotado."
        elif sizes:
            question = "¿En qué talla lo quieres?"
        else:
            question = "¿Lo agrego al carrito?"
        second = " · ".join(facts) + ". " + question if facts else question
        # Blank line: the chat renders Markdown, where a single newline is a space.
        return f"{first}\n\n{second}"

    @staticmethod
    def _detail_extras(data: dict, summary: dict[str, Any]) -> dict[str, Any]:
        """Full description, gallery and characteristics for SPEC-09 detail.

        These keys are additive on top of the card summary; SPEC-05 allows new
        block keys and cards keep their 90-character `short_description`. Variant
        images stay out: the selector only consumes `sku`, `talla` and `color`.
        """
        detail = normalize_detail(data)
        raw_description = detail.get("description")
        description = (
            raw_description.strip()
            if isinstance(raw_description, str) and raw_description.strip()
            else None
        )
        raw_images = detail.get("images")
        images = [
            url.strip() for url in raw_images
            if isinstance(url, str) and url.strip()
        ] if isinstance(raw_images, list) else []
        if not images and summary.get("image"):
            images = [summary["image"]]
        return {
            "description": description,
            "images": images,
            "characteristics": detail_characteristics(detail),
        }

    @staticmethod
    def _badge(statuses: dict, skus: list[str]) -> str | None:
        """Card badge from the published states; None when any status is missing."""
        if not skus:
            return None
        values = {statuses.get(sku) for sku in skus}
        if None in values or "" in values:
            return None
        if "DISPONIBLE" in values:
            return "DISPONIBLE"
        if "STOCK_BAJO" in values:
            return "POCAS_UNIDADES"
        if values == {"AGOTADO"}:
            return "AGOTADO"
        if values == {"INDETERMINADO"}:
            return "INDETERMINADO"
        return None

    async def _reference_price(self, data: dict) -> Decimal | None:
        """Price of the current product, from its SKU prices (detail carries none)."""
        skus = sellable_skus(data)
        prices = await self._prices_by_sku(skus) if skus else {}
        return self._price_from_skus(skus, prices)

    async def _find_similar(self, data: dict, reference: Decimal) -> list[dict]:
        """Same-category alternatives within ±20% of `reference`, with stock.

        Search rows carry no price (Productos 0.5.0), so candidates go through
        `_summarize` to get their real price and availability badge.
        """
        category_id = normalize_detail(data).get("category_id")
        try:
            page = await self._catalog.search_products(category_id=category_id, size=10)
        except Exception:
            return []
        candidates = page.get("items", [])
        if not candidates:
            return []
        summaries = await self._summarize(candidates)
        by_id = {summary["product_id"]: summary for summary in summaries}
        enriched: list[dict] = []
        stocked: set[str] = set()
        for candidate in candidates:
            product_id = str(candidate.get("product_id", ""))
            summary = by_id.get(product_id)
            if summary is None:
                continue
            enriched.append(
                {
                    **normalize_detail(candidate),
                    "precio_oferta": summary["price"],
                    "precio_regular": None,
                }
            )
            if not summary.get("missing_data") and summary["availability"] in ("DISPONIBLE", "POCAS_UNIDADES"):
                stocked.add(product_id)
        picks = self._similar.find(
            category_id, reference, enriched,
            available_skus=stocked,
            exclude={str(data.get("product_id"))},
        )
        return [
            {"product_id": str(p.get("product_id")), "name": str(p.get("name"))}
            for p in picks
        ]

    @staticmethod
    def _clarifying_question(filters) -> str:
        if filters.unresolved_category and filters.unresolved_brand:
            return (
                f"No ubico la categoría {filters.unresolved_category} y no "
                f"trabajamos la marca {filters.unresolved_brand}. "
                "Elige una opción disponible."
            )
        if filters.unresolved_category:
            return (
                f"No ubico la categoría {filters.unresolved_category}. "
                "¿Buscas alguna de estas?"
            )
        return (
            f"No trabajamos la marca {filters.unresolved_brand}. "
            "¿Buscas alguna de estas marcas?"
        )

    @classmethod
    def _clarifying_blocks(cls, filters, categories, brands) -> list[dict]:
        """Chips with up to `MAX_CHIPS` real categories/brands from the catalog."""
        actions: list[dict] = []
        if filters.unresolved_category:
            actions.extend(cls._option_actions(
                categories, "categoria", "BUSCAR_POR_CATEGORIA"
            ))
        if filters.unresolved_brand:
            actions.extend(cls._option_actions(
                brands, "marca", "BUSCAR_PRODUCTOS"
            ))
        unique: list[dict] = []
        seen: set[str] = set()
        for action in actions:
            key = action["etiqueta"].casefold()
            if key in seen:
                continue
            seen.add(key)
            unique.append(action)
            if len(unique) == MAX_CHIPS:
                break
        return [block("ACCIONES_RAPIDAS", {"acciones": unique})] if unique else []

    @staticmethod
    def _option_actions(options, field, action_id) -> list[dict]:
        names: list[str] = []
        for option in options:
            name = option.get("name")
            if isinstance(name, str) and name.strip() and name.strip() not in names:
                names.append(name.strip())
        return [
            {"id": action_id, "etiqueta": name, "payload": {field: name}}
            for name in names
        ]

    @staticmethod
    def map_module_error(exc: Exception, *, inactive: bool = False) -> CatalogError:
        if isinstance(exc, CatalogError):
            return exc
        if isinstance(exc, ModuleRequestError) and exc.status == 404 and inactive:
            return CatalogError("PRODUCTO_NO_DISPONIBLE", exc.code)
        if isinstance(exc, ModuleRequestError) and exc.status in (401, 403):
            return CatalogError("SERVICIO_NO_DISPONIBLE", "service credential rejected")
        if isinstance(exc, ModuleRequestError):
            return CatalogError(exc.code, exc.detail, status=exc.status,
                                retry_after=getattr(exc, "retry_after", None))
        if isinstance(exc, ModuleUnavailableError):
            return CatalogError("SERVICIO_NO_DISPONIBLE", exc.module,
                                retry_after=getattr(exc, "retry_after", None))
        # Unexpected failure: the customer gets a constant text and a correlation id;
        # the class, message and traceback stay in the internal log (#255).
        logger.error("Unexpected catalog failure: %s", type(exc).__name__, exc_info=exc)
        return CatalogError("SERVICIO_NO_DISPONIBLE", GENERIC_UNAVAILABLE_TEXT)


def _soles(amount: float) -> str:
    """"S/ 400" for whole amounts, "S/ 399.90" otherwise."""
    return f"S/ {amount:.0f}" if float(amount).is_integer() else f"S/ {amount:.2f}"


def _ordered_values(values) -> list[str]:
    """Unique non-empty values; numeric sizes go from smallest to largest."""
    unique = list(dict.fromkeys(str(value).strip() for value in values if value and str(value).strip()))
    try:
        return sorted(unique, key=lambda value: Decimal(value.replace(",", ".")))
    except ArithmeticError:
        return unique


def _spanish_list(values: list[str]) -> str:
    """"38, 40 y 42"."""
    return values[0] if len(values) == 1 else f"{', '.join(values[:-1])} y {values[-1]}"
