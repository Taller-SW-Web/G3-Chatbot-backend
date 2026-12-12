"""Cart use case: add, change, remove, clear and view (SPEC-11, SPEC-10).

Owns cart lifecycle (anonymous per conversation with 7-day expiry,
single ACTIVE cart per customer), live stock checks, live totals and
TOOL audit rows. Applying coupons (SPEC-13) and quoting shipping
(SPEC-12) are out of scope: the stored coupon is only revalidated
through the promotions evaluation, and shipping stays empty until
checkout quotes it. Never imports FastAPI, httpx or SQLAlchemy: the
repositories (`CartRepository`, `CartItemRepository`) build the rows and
translate driver errors into `StaleCartError`/`CartConflictError`.
"""
import asyncio
import dataclasses
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from time import perf_counter
from typing import Any

from src.modules.mod_cart.application.coupon_attempts import CouponAttempts
from src.modules.mod_cart.application.live_reads import CartLiveReads
from src.modules.mod_cart.domain.cart_line_resolver import CartLineResolver
from src.modules.mod_cart.domain.totals_calculator import PricedLine, TotalsCalculator
from src.modules.mod_cart.ports.cart_repository_port import (
    CartConflictError,
    StaleCartError,
)
from src.modules.mod_catalog.public import (
    StockValidator,
    VariantResolver,
    amount,
    find_product_by_name,
    instant,
    known_selection,
    normalize_detail,
    price_projection,
    resolve_product_id,
    sellable_skus,
)
from src.shared.application.tools.tool_registry import ExecutionContext
from src.shared.domain.module_errors import (
    GENERIC_UNAVAILABLE_TEXT,
    ModuleRequestError,
    ModuleUnavailableError,
    failure_summary,
)
from src.shared.domain.request_context import correlation_id_var

logger = logging.getLogger(__name__)

MAX_PER_LINE = 10
MAX_LINES = 20
ANONYMOUS_TTL = timedelta(days=7)

# Compartido por todas las peticiones: un `ManageCartUseCase` se construye por
# request, así que el contador de intentos de cupón vive a nivel de módulo.
_DEFAULT_COUPON_ATTEMPTS = CouponAttempts()
_COUPON_SIN_CAMBIAR = object()


_NOT_SELLABLE_TEXT = {
    "SKU_AGOTADO": "Ese producto está agotado por ahora.",
}

_SELECTOR_AVAILABILITY = {"DISPONIBLE", "STOCK_BAJO", "AGOTADO", "INDETERMINADO"}


def _first_error(results) -> BaseException | None:
    """First failure in call order: concurrent reads keep the sequential precedence."""
    return next(
        (result for result in results if isinstance(result, BaseException)), None
    )


class CartError(Exception):
    def __init__(self, code: str, detail: str = "", data: dict | None = None):
        self.code = code
        self.detail = detail
        self.data = data or {}
        super().__init__(detail or code)


class ManageCartUseCase:
    def __init__(
        self,
        carts,
        items,
        catalog,
        inventory,
        conversation_context,
        uow,
        totals: TotalsCalculator | None = None,
        discovery=None,
        coupon_attempts: CouponAttempts | None = None,
    ):
        self._carts = carts
        self._items = items
        self._catalog = catalog
        self._inventory = inventory
        self._conversation_context = conversation_context
        self._uow = uow
        self._totals = totals or TotalsCalculator()
        self._coupon_attempts = coupon_attempts or _DEFAULT_COUPON_ATTEMPTS
        self._lines = CartLineResolver()
        self._variants = VariantResolver()
        self._stock = StockValidator()
        self._discovery = discovery

    # -- public operations ----------------------------------------------------

    async def add(self, caller, conversation_id: uuid.UUID | None, *, sku=None,
                  producto_ref=None, product_id=None, name=None, size=None, color=None,
                  quantity: int = 1, tool: str = "agregar_al_carrito", deliver_cross_sell: bool = True) -> dict:
        if not 1 <= quantity <= MAX_PER_LINE:
            raise CartError(
                "LIMITE_CANTIDAD",
                f"El máximo por producto es {MAX_PER_LINE} unidades.",
                {"cantidad_solicitada": quantity, "cantidad_maxima": MAX_PER_LINE},
            )
        added: list[dict] = []
        result = await self._mutate(
            caller, conversation_id, tool,
            lambda cart, live: self._add_line(cart, conversation_id, sku, producto_ref,
                                              product_id, size, color, quantity, live,
                                              added, name),
        )
        if deliver_cross_sell and added and added[-1] and self._discovery is not None and not result.get("requiere_variante"):
            context = ExecutionContext(
                conversacion_id=str(conversation_id) if conversation_id else None,
                cliente_id=str(caller.customer_id) if caller.customer_id else None,
                chat_sid=caller.anonymous_sid)
            try:
                result["bloques"].extend(await self._discovery.cross_sell(added[-1], context))
            except Exception:
                # The cart transaction has already committed. No failure here may undo it.
                await self._uow.rollback()
                logger.warning(
                    "cart cross-sell unavailable after successful add correlation_id=%s",
                    correlation_id_var.get(),
                )
        return result

    async def update_quantity(self, caller, conversation_id: uuid.UUID | None, *,
                              item_id=None, item_ref=None, name=None,
                              quantity: int = 0, tool: str = "cambiar_cantidad") -> dict:
        return await self._mutate(
            caller, conversation_id, tool,
            lambda cart, live: self._set_quantity(cart, item_id, item_ref, name, quantity, live),
        )

    async def remove_item(self, caller, conversation_id: uuid.UUID | None, *,
                          item_id=None, item_ref=None, name=None,
                          tool: str = "quitar_del_carrito") -> dict:
        return await self._mutate(
            caller, conversation_id, tool,
            lambda cart, live: self._drop_line(cart, item_id, item_ref, name),
        )

    async def clear(self, caller, conversation_id: uuid.UUID | None,
                    tool: str = "vaciar_carrito") -> dict:
        async def _clear(cart, live):
            for row in await self._items.listar_por_cart(cart.id):
                await self._items.eliminar(row.id)
            await self._carts.reset_checkout(cart.id)
            return "Vaciamos tu carrito."
        return await self._mutate(caller, conversation_id, tool, _clear)

    async def view(self, caller, conversation_id: uuid.UUID | None) -> dict:
        cart = await self._open_cart(caller, conversation_id, create=False)
        if cart is None:
            return self._empty_cart_view()
        live = CartLiveReads()
        started = perf_counter()
        # `_cart_view` persists the promotion evaluation and the prices it used.
        # A read request has no other commit point, so without this commit the
        # checkout would later read an older snapshot than the one the customer saw.
        try:
            result = await self._cart_view(cart, conversation_id, live)
            await self._uow.commit()
        except BaseException:
            await self._uow.rollback()
            raise
        self._log_timing("ver_carrito", started)
        return result

    async def apply_coupon(
        self,
        caller,
        conversation_id: uuid.UUID,
        *,
        codigo: str,
        confirmar_reemplazo: bool = False,
    ) -> dict:
        """Aplica un cupón validado contra Productos, sin consumirlo (SPEC-13).

        El uso se consume recién cuando Ventas confirma el pedido. Un carrito
        admite un solo cupón: reemplazarlo exige `confirmar_reemplazo`.
        """
        customer_id = self._require_customer(caller)
        espera = await self._coupon_attempts.blocked(customer_id)
        if espera is not None:
            raise CartError(
                "DEMASIADAS_SOLICITUDES",
                "Demasiados intentos de cupón. Intenta de nuevo más tarde.",
                {"reintentarEn": espera},
            )
        codigo = (codigo or "").strip().upper()
        if not codigo:
            raise CartError("VALIDACION", "El código del cupón es obligatorio.")
        cart = await self._open_cart(caller, conversation_id, create=False)
        if cart is None:
            raise CartError("RECURSO_NO_ENCONTRADO", "cart not found")
        if cart.coupon_code and cart.coupon_code != codigo and not confirmar_reemplazo:
            raise CartError(
                "REQUIERE_CONFIRMACION_REEMPLAZO",
                "Tu carrito ya tiene un cupón aplicado.",
                {"cuponActual": cart.coupon_code, "cuponNuevo": codigo},
            )
        rows = await self._items.listar_por_cart(cart.id)
        if not rows:
            raise CartError("VALIDACION", "Agrega productos antes de aplicar un cupón.")
        lines = [{"sku": row.sku, "quantity": row.quantity} for row in rows]
        try:
            evaluacion, sin_cupon = await asyncio.gather(
                self._catalog.evaluate_promotions(
                    lines, coupon_code=codigo, customer_ref=customer_id
                ),
                self._catalog.evaluate_promotions(lines, customer_ref=customer_id),
            )
        except Exception as exc:
            raise self._map_module_error(exc) from exc
        motivo = _coupon_rejection(evaluacion, sin_cupon)
        if motivo is not None:
            await self._coupon_attempts.record_failure(customer_id)
            raise CartError("CUPON_INVALIDO", _coupon_rejection_text(motivo), {"motivo": motivo})
        await self._coupon_attempts.clear(customer_id)
        await self._carts.set_coupon(cart.id, codigo)
        live = CartLiveReads()
        try:
            view = await self._cart_view(cart, conversation_id, live, coupon_code=codigo)
            await self._uow.commit()
        except BaseException:
            await self._uow.rollback()
            raise
        return {
            "code": "OK",
            "texto": f"Cupón {codigo} aplicado. {view['texto']}",
            "cupon": {
                "codigo": codigo,
                "descuento": float(_coupon_savings(evaluacion, sin_cupon)),
                "moneda": "PEN",
                "promocionId": evaluacion.get("promotion_id"),
            },
            "bloques": view["bloques"],
        }

    async def remove_coupon(self, caller, conversation_id: uuid.UUID) -> dict:
        """Quita el cupón del carrito y recalcula los totales (SPEC-13)."""
        self._require_customer(caller)
        cart = await self._open_cart(caller, conversation_id, create=False)
        if cart is None:
            raise CartError("RECURSO_NO_ENCONTRADO", "cart not found")
        await self._carts.set_coupon(cart.id, None)
        live = CartLiveReads()
        try:
            view = await self._cart_view(cart, conversation_id, live, coupon_code=None)
            await self._uow.commit()
        except BaseException:
            await self._uow.rollback()
            raise
        return {
            "code": "OK",
            "texto": "Quitamos el cupón de tu carrito.",
            "cupon": None,
            "bloques": view["bloques"],
        }

    @staticmethod
    def _require_customer(caller) -> str:
        if caller is None or caller.customer_id is None:
            raise CartError(
                "REQUIERE_SESION", "Se requiere una sesión de cliente para usar cupones."
            )
        return str(caller.customer_id)

    async def validate_cart(self, cart) -> dict[str, dict]:
        """Per-line live revalidation for checkout (SPEC-10 Req. 2)."""
        rows = await self._items.listar_por_cart(cart.id)
        skus = [row.sku for row in rows]
        if not skus:
            return {}
        statuses = {
            row.get("sku"): row for row in
            await self._inventory.get_availability(skus)
        }
        lines = [{"sku": row.sku, "quantity": row.quantity} for row in rows]
        verdicts = {
            v.get("sku"): v for v in
            await self._inventory.verify_quantities(lines)
        }
        outcome: dict[str, dict] = {}
        for row in rows:
            projection = self._stock.check_row(statuses.get(row.sku))
            quantity = self._stock.check_quantity(
                (verdicts.get(row.sku) or {}).get("result")
            )
            outcome[row.sku] = {
                "projection": projection.code,
                "quantity": quantity.code,
                "ok": projection.ok and quantity.ok,
            }
        return outcome

    async def recalculate_totals(self, cart) -> dict:
        """Re-evaluate prices/promotions for checkout recovery (SPEC-14 Req. 2).

        Uses the same view path as `GET /carrito`, so it refreshes the last seen
        prices and persists the snapshot the customer must confirm. The commit
        makes that snapshot visible to the next checkout attempt.
        """
        try:
            view = await self._cart_view(cart, None, CartLiveReads(), touch=False)
            await self._uow.commit()
        except BaseException:
            await self._uow.rollback()
            raise
        return view["bloques"][0]["datos"]

    async def mark_converted(self, cart_id: uuid.UUID) -> None:
        """Hook for the order flow (SPEC-15): a paid cart becomes CONVERTED."""
        try:
            await self._carts.cambiar_estado(cart_id, "CONVERTED")
            await self._uow.commit()
        except BaseException:
            await self._uow.rollback()
            raise

    # -- mutation frame -------------------------------------------------------

    async def _mutate(self, caller, conversation_id, tool, operation) -> dict:
        attempts = 0
        # One memo per operation (never per instance): the checkout and the
        # expiry worker reuse this use case across requests (issue #328).
        live = CartLiveReads()
        started = perf_counter()
        while True:
            attempts += 1
            try:
                cart = await self._open_cart(caller, conversation_id, create=True)
                texto = await operation(cart, live)
                view = await self._cart_view(cart, conversation_id, live, touch=False)
                if conversation_id is not None:
                    await self._audit(conversation_id, tool, view["code"], texto)
                await self._uow.commit()
                view["texto"] = self._with_summary(texto, view)
                self._log_timing(tool, started)
                return view
            except StaleCartError as exc:
                await self._uow.rollback()
                if attempts >= 2:
                    raise CartError("CONFLICTO", "concurrent modification, retry") from exc
            except CartConflictError as exc:
                await self._uow.rollback()
                raise CartError("CONFLICTO", "cart was modified concurrently") from exc
            except CartError as exc:
                await self._uow.rollback()
                if exc.code == "VARIANTE_REQUERIDA":
                    # The REST layer turns this into 409 problem+json; the
                    # tool layer keeps the SELECTOR_VARIANTE block for the UI.
                    return {
                        "code": "OK",
                        "texto": exc.detail,
                        "requiere_variante": True,
                        "faltantes": list(exc.data.get("faltantes", [])),
                        "product_id": exc.data.get("product_id"),
                        "seleccion": exc.data.get("seleccion", {}),
                        "cantidad": exc.data.get("cantidad", 1),
                        "bloques": [{
                            "id": uuid.uuid4().hex,
                            "tipo": "SELECTOR_VARIANTE",
                            "datos": exc.data,
                        }],
                    }
                raise
            except Exception as exc:
                await self._uow.rollback()
                logger.exception("cart mutation %s failed", tool)
                raise self._map_module_error(exc) from exc

    @staticmethod
    def _with_summary(texto: str, view: dict) -> str:
        bloques = view.get("bloques") or []
        if not bloques or bloques[0].get("tipo") != "CARRITO":
            return texto
        datos = bloques[0].get("datos", {})
        lineas = datos.get("lineas", [])
        # Blank line: the chat renders Markdown, where a single newline is a space (#390).
        return f"{texto}\n\n{_cart_count_text(len(lineas), datos.get('total', 0))}"

    async def _add_line(self, cart, conversation_id, sku, producto_ref,
                        product_id, size, color, quantity, live, added=None, name=None) -> str:
        resolved = await self._resolve_sku(
            cart, conversation_id, sku, producto_ref, product_id, size, color, name
        )
        if resolved is None:
            raise CartError(
                "PRODUCTO_NO_DISPONIBLE", "could not resolve a sellable SKU"
            )
        sku_value, detail, variant = resolved
        if sku_value is None:
            if isinstance(variant, dict) and variant.get("faltantes"):
                options = await self._variant_options(detail, live)
                raise self._variant_required_error(detail, variant, quantity, options)
            raise CartError(
                "PRODUCTO_NO_DISPONIBLE", "could not resolve a sellable SKU"
            )
        existing = await self._items.obtener_por_cart_y_sku(cart.id, sku_value)
        current = existing.quantity if existing else 0
        if current + quantity > MAX_PER_LINE:
            raise CartError(
                "LIMITE_CANTIDAD",
                "El máximo por producto es 10 unidades",
                {"max_agregable": MAX_PER_LINE - current},
            )
        if existing is None and await self._line_count(cart) >= MAX_LINES:
            raise CartError(
                "LIMITE_CANTIDAD", "Tu carrito llegó al máximo de 20 productos distintos"
            )
        try:
            warning, price = await self._sell_checks(sku_value, current + quantity, live)
        except CartError as exc:
            if exc.code == "SKU_AGOTADO":
                raise await self._exhausted_variant_error(
                    detail, sku_value, quantity, live
                ) from exc
            raise
        price_row = live.price(sku_value)
        if conversation_id is not None and price_row is not None:
            projection = price_projection(price_row)
            memory = await self._memory(conversation_id)
            snapshots = dict(memory.get("cartOfferPrices", {}))
            if projection["offer_price"] is not None:
                snapshots[sku_value] = {"name": detail.get("name"), **projection}
                # Context must stay JSON-serializable in the existing repository.
                snapshots[sku_value]["price"] = str(projection["price"])
                memory["cartOfferPrices"] = snapshots
                await self._conversation_context.save_context(conversation_id, memory)
        if existing is None:
            await self._items.agregar(
                cart_id=cart.id,
                product_id=str(detail.get("product_id") or ""),
                sku=sku_value,
                name=str(detail.get("name") or sku_value),
                variant_description=self._variant_label(variant),
                image_url=self._main_image(detail),
                quantity=quantity,
                unit_price_ref=float(price),
            )
        else:
            await self._items.set_quantity(
                existing.id, quantity=current + quantity, unit_price_ref=float(price)
            )
        if added is not None:
            added.append(str(detail.get("product_id")))
        # "Agregué Adidas Runfalcon 3.0 (38 / Gris) · S/ 249.90.": the variant
        # goes with the name, before the price (#390).
        quantity_text = f"{quantity} × " if quantity > 1 else ""
        unit = " c/u" if quantity > 1 else ""
        message = (
            f"Agregué {quantity_text}{detail.get('name') or sku_value}"
            f"{self._variant_suffix(variant)} · S/ {float(price):.2f}{unit}."
        )
        return f"{message} {warning}" if warning else message

    async def _set_quantity(self, cart, item_id, item_ref, name, quantity, live) -> str:
        row = await self._resolve_line(cart, item_id, item_ref, name)
        if quantity == 0:
            await self._items.eliminar(row.id)
            return f"Quité {row.name} del carrito."
        if not 1 <= quantity <= MAX_PER_LINE:
            raise CartError("LIMITE_CANTIDAD", "El máximo por producto es 10 unidades")
        warning, price = await self._sell_checks(row.sku, quantity, live)
        await self._items.set_quantity(
            row.id, quantity=quantity, unit_price_ref=float(price)
        )
        message = f"Cambié {row.name} a {quantity}."
        return f"{message} {warning}" if warning else message

    async def _drop_line(self, cart, item_id, item_ref, name) -> str:
        row = await self._resolve_line(cart, item_id, item_ref, name)
        await self._items.eliminar(row.id)
        return f"Quité {row.name} del carrito."

    # -- reads ----------------------------------------------------------------

    @staticmethod
    def _empty_cart_view() -> dict:
        """An empty cart still emits a CARRITO block so the UI replaces any earlier snapshot."""
        return {
            "code": "OK",
            "texto": "Tu carrito está vacío",
            "bloques": [{
                "id": uuid.uuid4().hex,
                "tipo": "CARRITO",
                "datos": {
                    "lineas": [], "subtotal": 0.0, "descuentos": [], "costoEnvio": None,
                    "envio": "se calcula al elegir la dirección", "total": 0.0, "avisos": [],
                    "promociones_ok": True, "promotion_reason": None,
                },
            }],
        }

    async def _cart_view(
        self, cart, conversation_id, live: CartLiveReads, *, touch=True,
        coupon_code=_COUPON_SIN_CAMBIAR,
    ) -> dict:
        rows = await self._items.listar_por_cart(cart.id)
        if not rows:
            return self._empty_cart_view()
        skus = [row.sku for row in rows]
        price_rows: dict = {}
        prices, (availability, availability_degraded) = await asyncio.gather(
            self._prices_map(skus, live, price_rows),
            self._availability_map(skus, live),
        )
        priced: list[PricedLine] = []
        unavailable_reasons: dict[str, str] = {}
        indeterminate_skus: set[str] = set()
        for row in rows:
            price = prices.get(row.sku)
            stock_check = availability.get(row.sku)
            # Precedence (gestion-carrito/spec.md:108-110): missing price / inactive SKU
            # is always "Ya no disponible", never "Agotado".
            if price is None:
                is_available = False
                unavailable_reasons[row.sku] = "NO_DISPONIBLE"
            elif stock_check is not None and stock_check.code == "SKU_AGOTADO":
                is_available = False
                unavailable_reasons[row.sku] = "AGOTADO"
            elif stock_check is not None and not stock_check.ok:
                is_available = False
                unavailable_reasons[row.sku] = "NO_DISPONIBLE"
            else:
                is_available = True
                if availability_degraded or (
                    stock_check is not None and stock_check.code == "INDETERMINADO"
                ):
                    indeterminate_skus.add(row.sku)
            priced.append(PricedLine(
                sku=row.sku,
                name=row.name,
                quantity=row.quantity,
                unit_price=price if price is not None else Decimal(str(row.unit_price_ref)),
                previous_price=Decimal(str(row.unit_price_ref)),
                image_url=row.image_url,
                variant_description=row.variant_description,
                available=is_available,
            ))
        sellable_rows = [row for row, line in zip(rows, priced, strict=True) if line.available]
        codigo_efectivo = (
            cart.coupon_code if coupon_code is _COUPON_SIN_CAMBIAR else coupon_code
        )
        sin_cupon: dict | None = None
        sin_cupon_ok = False
        if sellable_rows and codigo_efectivo:
            # The coupon's own savings are (with coupon) - (without coupon): both
            # come from Productos, evaluated together (SPEC-13).
            (evaluation, promotions_ok), (sin_cupon, sin_cupon_ok) = await asyncio.gather(
                self._evaluate(cart, sellable_rows, coupon_code=coupon_code),
                self._evaluate(cart, sellable_rows, coupon_code=None),
            )
        elif sellable_rows:
            evaluation, promotions_ok = await self._evaluate(
                cart, sellable_rows, coupon_code=coupon_code
            )
        else:
            evaluation, promotions_ok = None, True

        removed_coupon_notice: str | None = None
        if (
            codigo_efectivo
            and promotions_ok
            and evaluation is not None
            and _coupon_explicitly_rejected(evaluation)
        ):
            rejection_reason = str(evaluation.get("reason") or "").upper()
            await self._carts.set_coupon(cart.id, None)
            if "MINIMO" in rejection_reason or "MINIMUM" in rejection_reason:
                removed_coupon_notice = (
                    f"Quitamos el cupón {codigo_efectivo} porque tu compra ya no alcanza el mínimo"
                )
            else:
                removed_coupon_notice = (
                    f"Quitamos el cupón {codigo_efectivo} porque ya no es válido"
                )
            codigo_efectivo = None
            # Automatic promotions are not suppressed: use the evaluation without coupon.
            if sellable_rows:
                evaluation, promotions_ok = sin_cupon, sin_cupon_ok

        # No campaign lookup is needed when no campaign was applied. Preserve
        # every authoritative evaluated discount; only its display name is optional.
        coupon_split = bool(
            codigo_efectivo and promotions_ok and evaluation is not None
            and sin_cupon_ok and sin_cupon is not None
        )
        promo_ids = [e for e in (evaluation, sin_cupon if coupon_split else None)
                     if e and e.get("promotion_id")]
        names = await self._promotion_names() if promo_ids else {}
        coupon_name = f"Cupón {codigo_efectivo}" if codigo_efectivo else None
        if coupon_name and evaluation and evaluation.get("promotion_id") and not coupon_split:
            names[str(evaluation["promotion_id"])] = coupon_name
        totals = self._totals.calculate(
            priced, evaluation=evaluation, promotion_names=names
        )
        if coupon_split and coupon_name:
            totals = self._split_coupon_discount(
                totals, priced, evaluation, sin_cupon, names, coupon_name
            )
        elif coupon_name and totals.discounts:
            totals = dataclasses.replace(totals, discounts=tuple(
                {**d, "tipo": "CUPON"} for d in totals.discounts
            ))
        # `unit_price_ref` is the last price the customer saw (modelo-datos):
        # refresh it here so the checkout compares against the same prices this
        # view just showed. `previous_price` above keeps the change notice.
        for row, priced_line in zip(rows, priced, strict=True):
            if (
                priced_line.available
                and priced_line.unit_price != Decimal(str(row.unit_price_ref))
            ):
                await self._items.refresh_price(
                    row.id, unit_price_ref=float(priced_line.unit_price)
                )
        await self._carts.set_totals(cart.id, {
            "subtotal": str(totals.subtotal),
            "descuentos": [
                {"name": d["name"], "amount": str(d["amount"]), "tipo": d.get("tipo", "PROMOCION")}
                for d in totals.discounts
            ],
            "total": str(totals.total),
            # The checkout must know whether this snapshot could evaluate
            # promotions: a zero discount is not the same as an unavailable engine.
            "promociones_ok": promotions_ok,
            "promotion_reason": evaluation.get("reason") if evaluation else None,
            "tiene_no_disponibles": bool(unavailable_reasons),
            # Lets an incident match this snapshot with the G6 evaluation.
            "correlation_id": correlation_id_var.get(),
        })
        if touch:
            await self._carts.touch(cart.id)
            if conversation_id is not None:
                await self._touch(conversation_id)
        lines_out = [
            self._line_view(row, priced[i], price_rows, promotions_ok=promotions_ok)
            for i, row in enumerate(rows)
        ]
        unavailable = [line for i, line in enumerate(lines_out) if not priced[i].available]
        texto = _cart_count_text(len(rows), totals.total)
        notices = list(totals.notices)
        if removed_coupon_notice is not None:
            notices.append(removed_coupon_notice)
        if conversation_id is not None:
            memory = await self._memory(conversation_id)
            snapshots = dict(memory.get("cartOfferPrices", {}))
            changed = False
            for row in rows:
                prior = snapshots.get(row.sku, {})
                expiry = prior.get("offer_valid_until")
                if (expiry and instant(expiry) <= datetime.now(timezone.utc)
                        and prices.get(row.sku) is not None
                        and price_projection(price_rows.get(row.sku, {}))["offer_price"] is None):
                    notices.append(f"La oferta de {row.name} terminó; el precio ahora es S/ {prices[row.sku]:.2f}")
                    snapshots.pop(row.sku)
                    changed = True
            if changed:
                memory["cartOfferPrices"] = snapshots
                await self._conversation_context.save_context(conversation_id, memory)
        for line in unavailable:
            reason = unavailable_reasons.get(line["sku"], "NO_DISPONIBLE")
            if reason == "AGOTADO":
                notices.append(f"{line['nombre']} está agotado. Puedes quitarlo.")
                line["nota"] = "Agotado"
            else:
                notices.append(f"{line['nombre']} ya no está disponible. Puedes quitarlo.")
                line["nota"] = "Ya no disponible"
        if indeterminate_skus:
            for line in lines_out:
                if line["disponible"] and line["sku"] in indeterminate_skus:
                    line["nota"] = "No pudimos confirmar el stock"
            notices.append("No pudimos confirmar el stock")
        if not promotions_ok:
            notices.append("El checkout queda bloqueado hasta calcular promociones.")
        return {
            "code": "OK",
            "texto": texto,
            "bloques": [{
                "id": uuid.uuid4().hex,
                "tipo": "CARRITO",
                "datos": {
                    "lineas": lines_out,
                    "subtotal": float(totals.subtotal),
                    "descuentos": [
                        {
                            "nombre": d["name"],
                            "monto": float(d["amount"]),
                            "tipo": d.get("tipo", "PROMOCION"),
                        }
                        for d in totals.discounts
                    ],
                    "costoEnvio": None,
                    "envio": "se calcula al elegir la dirección",
                    "total": float(totals.total),
                    "avisos": notices,
                    "promociones_ok": promotions_ok,
                    "promotion_reason": evaluation.get("reason") if evaluation else None,
                },
            }],
        }

    # -- helpers ---------------------------------------------------------------

    async def _open_cart(self, caller, conversation_id, *, create: bool):
        if caller is None:
            raise CartError("REQUIERE_SESION", "cart needs a customer or a conversation")
        # A conversation id is only trusted after proving ownership, for any
        # caller: an authenticated customer must not read or write someone
        # else's conversation memory (ultimoCarrusel), audit rows or touch().
        if conversation_id is not None:
            owned = await self._conversation_context.find_owned(conversation_id, caller)
            if owned is None:
                raise CartError("RECURSO_NO_ENCONTRADO", "conversation not found")
        if caller.customer_id is not None:
            cart = await self._carts.obtener_abierto_por_cliente(caller.customer_id)
            if cart is None and create:
                cart = await self._carts.crear_para_cliente(caller.customer_id)
            return cart
        if conversation_id is None:
            raise CartError("RECURSO_NO_ENCONTRADO", "anonymous cart needs a conversation")
        cart = await self._carts.obtener_abierto_por_conversacion(conversation_id)
        if cart is not None and self._expired(cart):
            await self._carts.cambiar_estado(cart.id, "ABANDONED")
            cart = None
        if cart is None and create:
            cart = await self._carts.crear_anonimo(conversation_id)
        return cart

    @staticmethod
    def _expired(cart) -> bool:
        updated = getattr(cart, "updated_at", None)
        if updated is None:
            return False
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - updated > ANONYMOUS_TTL

    async def _line_count(self, cart) -> int:
        return len(await self._items.listar_por_cart(cart.id))

    @staticmethod
    def _line_view(
        row, priced: PricedLine, price_rows: dict, *, promotions_ok: bool
    ) -> dict:
        """Serialize a cart line with the regular price the totals use and G6's projection.

        `precio_regular` repeats the regular price that feeds the subtotal, so
        `subtotal == sum(precio_regular * cantidad)`. `precio_final` is
        `price_projection`: the valid offer when the promotion evaluation
        answered, the regular price otherwise. With `promociones_ok: false` the
        cart cannot apply the offer, so the final price falls back to the
        regular one and the offer extras stay null. Unavailable lines and lines
        without a G6 price row expose all four keys as null.
        """
        price_row = price_rows.get(row.sku)
        projection = (
            price_projection(price_row)
            if priced.available and price_row is not None
            else None
        )
        if projection is None:
            regular = final = savings = until = None
        else:
            regular = float(priced.unit_price)
            if promotions_ok and projection["price"] is not None:
                final = float(projection["price"])
                savings = projection["savings_pct"]
                until = projection["offer_valid_until"]
            else:
                final, savings, until = regular, None, None
        return {
            "item_id": str(row.id),
            "sku": row.sku,
            "nombre": row.name,
            "variante": row.variant_description,
            "cantidad": row.quantity,
            "precio": float(priced.unit_price) if priced.available else None,
            "precio_regular": regular,
            "precio_final": final,
            "ahorro_pct": savings,
            "oferta_hasta": until,
            "disponible": priced.available,
            "imagen": row.image_url,
        }

    async def _resolve_line(self, cart, item_id, item_ref, name):
        rows = await self._items.listar_por_cart(cart.id)
        refs = [{"item_id": str(r.id), "name": r.name} for r in rows]
        resolution = self._lines.resolve(
            refs, item_id=item_id, item_ref=item_ref, name=name
        )
        if not resolution.found:
            if resolution.ambiguous:
                options = ", ".join(o["name"] for o in resolution.ambiguous)
                raise CartError("LINEA_AMBIGUA", f"¿Cuáles? {options}",
                                {"opciones": list(resolution.ambiguous)})
            raise CartError("LINEA_NO_ENCONTRADA", "that cart line does not exist")
        for row in rows:
            if str(row.id) == resolution.item_id:
                return row
        raise CartError("LINEA_NO_ENCONTRADA", "that cart line does not exist")

    async def _resolve_sku(self, cart, conversation_id, sku, producto_ref,
                           product_id, size, color, name=None):
        if sku:
            return await self._sku_context(sku, size, color, product_id)
        memory = await self._memory(conversation_id)
        resolved_id = resolve_product_id(
            memory, producto_ref=producto_ref, product_id=product_id
        )
        if resolved_id is None and name:
            resolved_id = await self._resolve_name(name)
        if resolved_id is None:
            return None
        try:
            detail = await self._catalog.get_product_detail(resolved_id)
        except Exception as exc:
            raise self._map_module_error(exc, inactive=True) from exc
        match = self._variants.resolve(detail, size=size, color=color)
        if match.sku is not None:
            return match.sku, detail, {"sku": match.sku, "talla": size, "color": color}
        if match.missing:
            return None, detail, {
                "faltantes": list(match.missing),
                "seleccion": known_selection(size, color),
            }
        return None, detail, None

    async def _resolve_name(self, name: str) -> str:
        """Product id for a spoken name; a CartError carries the not-found or ambiguity answer."""
        try:
            lookup = await find_product_by_name(self._catalog, name)
        except Exception as exc:
            raise self._map_module_error(exc) from exc
        if lookup.product_id is not None:
            return lookup.product_id
        if not lookup.found:
            raise CartError(
                "PRODUCTO_NO_DISPONIBLE",
                f"No encontré un producto llamado {name}. ¿Puedes darme más detalle?",
            )
        raise CartError(
            "PRODUCTO_NO_DISPONIBLE",
            f"Encontré varios productos parecidos a {name}. ¿Cuál te interesa?",
        )

    async def _sku_context(self, sku, size, color, product_id=None):
        """Hydrate an explicit product, or verify exact SKU matches from bounded search.

        If G6 cannot resolve a bare SKU, retain the line without merchandising.
        """
        detail: dict[str, Any] | None = None
        if product_id:
            try:
                detail = await self._catalog.get_product_detail(product_id)
            except Exception as exc:
                raise self._map_module_error(exc, inactive=True) from exc
            variants = normalize_detail(detail)["variants"]
            match = next((row for row in variants if row.get("sku") == sku), None)
            if str(detail.get("product_id")) != product_id or (
                sku not in sellable_skus(detail)
            ):
                raise CartError("PRODUCTO_NO_DISPONIBLE", "SKU does not belong to the supplied product")
            for label, selected in (("talla", size), ("color", color)):
                actual = (match or {}).get(label)
                if selected is not None and (
                    not isinstance(actual, str) or selected.casefold() != actual.casefold()
                ):
                    raise CartError("PRODUCTO_NO_DISPONIBLE", "SKU attributes do not match the selection")
        else:
            try:
                page = await self._catalog.search_products(q=sku, size=10)
                for candidate in page.get("items", []):
                    try:
                        found = await self._catalog.get_product_detail(candidate["product_id"])
                    except ModuleRequestError as exc:
                        if exc.status == 404:
                            continue
                        raise
                    if sku in sellable_skus(found):
                        detail = found
                        break
            except Exception as exc:
                module, status, code = failure_summary(exc, default_module="products")
                logger.warning(
                    "cart product lookup failed module=%s status=%s code=%s correlation_id=%s",
                    module,
                    status,
                    code,
                    correlation_id_var.get(),
                )
        return sku, (detail or {"name": sku, "images": [], "product_id": ""}), {
            "sku": sku, "talla": size, "color": color,
        }

    async def _memory(self, conversation_id) -> dict:
        if conversation_id is None:
            return {}
        return await self._conversation_context.get_context(conversation_id)

    async def _check_can_sell(self, sku: str, total: int, live: CartLiveReads) -> str | None:
        """Reject a non-sellable SKU; return the warning to append when it is accepted.

        The commercial status and the quantity verdict are independent reads, so
        they run together (SPEC-10 Req. 1, issue #328). The status keeps
        precedence when both fail, exactly as the previous sequential version.
        """
        try:
            availability, verdicts = await asyncio.gather(
                self._availability_rows([sku], live),
                self._inventory.verify_quantities(
                    [{"sku": sku, "quantity": total}]
                ),
                return_exceptions=True,
            )
            error = _first_error((availability, verdicts))
            if error is not None:
                raise error
        except Exception as exc:
            module, status, code = failure_summary(exc, default_module="products")
            logger.warning(
                "cart inventory check failed module=%s status=%s code=%s correlation_id=%s",
                module,
                status,
                code,
                correlation_id_var.get(),
            )
            raise
        match = next((row for row in availability if row.get("sku") == sku), None)
        projection = self._stock.check_row(match)
        if not projection.ok:
            # Technical detail stays in the log; the customer gets Spanish text.
            logger.info(
                "cart sku rejected code=%s correlation_id=%s",
                projection.code,
                correlation_id_var.get(),
            )
            raise CartError(
                projection.code,
                _NOT_SELLABLE_TEXT.get(projection.code, GENERIC_UNAVAILABLE_TEXT),
            )
        verdict = next((row for row in verdicts if row.get("sku") == sku), None)
        quantity = self._stock.check_quantity((verdict or {}).get("result"))
        if not quantity.ok:
            raise CartError(quantity.code, _insufficient_stock_text(total),
                            {"cantidad_solicitada": total})
        return quantity.message or projection.message

    async def _sell_checks(
        self, sku: str, total: int, live: CartLiveReads
    ) -> tuple[str | None, Decimal]:
        """Stock validation and live price for one line, read concurrently.

        RN-CAR-01 (reject before adding) keeps its precedence: the stock answer
        is raised before a price failure even though both reads were issued.
        """
        warning, price = await asyncio.gather(
            self._check_can_sell(sku, total, live),
            self._live_price(sku, live),
            return_exceptions=True,
        )
        if isinstance(warning, BaseException):
            raise warning
        if isinstance(price, BaseException):
            raise price
        return warning, price

    async def _live_price(self, sku: str, live: CartLiveReads) -> Decimal:
        # SPEC-11 Req. 3: the subtotal is the *regular* price x quantity;
        # promotions add the discount through the single evaluation.
        row = live.price(sku)
        if row is None:
            try:
                fetched = await self._catalog.get_price(sku)
            except Exception as exc:
                raise self._map_module_error(exc, inactive=True) from exc
            try:
                price_projection(fetched)  # Validate currency/validity before reusing it.
            except ValueError as exc:
                raise self._map_module_error(exc) from exc
            row = live.remember_price(sku, fetched)
        try:
            regular = amount(row.get("precio_regular"))
        except ValueError as exc:
            raise self._map_module_error(exc) from exc
        if regular is None:
            raise CartError("PRODUCTO_NO_DISPONIBLE", "Precio no disponible")
        return regular

    async def _availability_rows(
        self, skus: list[str], live: CartLiveReads
    ) -> list[dict[str, Any]]:
        """Live availability rows for `skus`, reusing this operation's answers."""
        pending = live.missing_availability(skus)
        if pending:
            rows = await self._inventory.get_availability(pending)
            live.remember_availability(rows)
        return live.availability_rows(skus)

    async def _availability_map(
        self, skus: list[str], live: CartLiveReads
    ) -> tuple[dict[str, Any], bool]:
        """Batch-revalidate SKU availability in one call (no N+1, SPEC-11, #247)."""
        try:
            rows = await self._availability_rows(skus, live)
        except Exception as exc:
            module, status, code = failure_summary(exc, default_module="products")
            logger.warning(
                "cart availability batch check failed module=%s status=%s code=%s correlation_id=%s",
                module,
                status,
                code,
                correlation_id_var.get(),
            )
            return {}, True
        return self._stock.check_bulk(rows, requested=skus), False

    async def _prices_map(
        self, skus: list[str], live: CartLiveReads, captured=None
    ) -> dict[str, Decimal]:
        pending = live.missing_prices(skus)
        if pending:
            try:
                rows = await self._catalog.get_prices(pending)
            except Exception as exc:
                raise self._map_module_error(exc) from exc
            try:
                for row in rows:
                    price_projection(row)
            except ValueError as exc:
                raise self._map_module_error(exc) from exc
            for row in rows:
                live.remember_price(str(row["sku"]), row)
        prices: dict[str, Decimal] = {}
        for sku in skus:
            row = live.price(sku)
            if row is None:
                continue
            try:
                value = amount(row.get("precio_regular"))
            except ValueError as exc:
                raise self._map_module_error(exc) from exc
            key = str(row.get("sku") or sku)
            if captured is not None:
                captured[key] = row
            if value is not None:
                prices[key] = value
        return prices

    async def _evaluate(
        self, cart, rows, *, coupon_code=_COUPON_SIN_CAMBIAR
    ) -> tuple[dict | None, bool]:
        codigo = cart.coupon_code if coupon_code is _COUPON_SIN_CAMBIAR else coupon_code
        try:
            result = await self._catalog.evaluate_promotions(
                [{"sku": row.sku, "quantity": row.quantity} for row in rows],
                coupon_code=codigo,
                customer_ref=str(cart.customer_id) if cart.customer_id else None,
            )
            if result.get("currency") != "PEN":
                raise ValueError("unsupported evaluation currency")
            values = {key: amount(result.get(key)) for key in (
                "original_amount", "discount_amount", "result_amount")}
            if any(value is None for value in values.values()):
                raise ValueError("incomplete evaluation totals")
            if values["original_amount"] - values["discount_amount"] != values["result_amount"]:
                raise ValueError("inconsistent evaluation totals")
            return result, True
        except Exception as exc:
            # Degrading to `promociones_ok: false` is a product decision, but the
            # failure must stay traceable: module, upstream status/code and the
            # request correlation id, never the payload.
            module, status, code = failure_summary(exc, default_module="products")
            logger.warning(
                "cart promotions evaluation failed module=%s status=%s code=%s correlation_id=%s",
                module,
                status,
                code,
                correlation_id_var.get(),
            )
            return None, False

    def _split_coupon_discount(self, totals, priced, evaluation, sin_cupon, names, coupon_name):
        """Offers/promotions (without coupon) plus the coupon's own savings.

        The entries add up to the single discount Productos computed with the
        coupon, so `total` does not move. If the coupon adds nothing, only the
        promotions/offers remain. If the figures are inconsistent, the single
        entry is kept as the coupon.
        """
        gained = _coupon_savings(evaluation, sin_cupon)
        base = self._totals.calculate(priced, evaluation=sin_cupon, promotion_names=names)
        if gained <= 0:
            return dataclasses.replace(totals, discounts=base.discounts)
        if base.discount_total + gained != totals.discount_total:
            single = tuple(
                {**d, "name": coupon_name, "tipo": "CUPON"} for d in totals.discounts
            )
            return dataclasses.replace(totals, discounts=single)
        coupon_entry = {
            "promotion_id": evaluation.get("promotion_id"),
            "name": coupon_name,
            "amount": gained,
            "tipo": "CUPON",
        }
        return dataclasses.replace(totals, discounts=(*base.discounts, coupon_entry))

    async def _promotion_names(self) -> dict[str, str]:
        try:
            rows = await self._catalog.list_promotions()
        except Exception as exc:
            module, status, code = failure_summary(exc, default_module="products")
            logger.warning(
                "cart promotion names unavailable module=%s status=%s code=%s correlation_id=%s",
                module,
                status,
                code,
                correlation_id_var.get(),
            )
            return {}
        return {
            str(row.get("promotion_id")): str(row.get("name") or row.get("nombre") or "Descuento")
            for row in rows if row.get("promotion_id")
        }

    async def _audit(self, conversation_id, tool: str, code: str, texto: str) -> None:
        await self._conversation_context.add_tool_audit(
            conversation_id, tool=tool, code=code, text=texto
        )

    @staticmethod
    def _log_timing(tool: str, started: float) -> None:
        """One line per operation with its elapsed time (issue #328).

        The HTTP layer already exposes duration by route (`GET /metrics`); this
        line ties it to the cart operation and its correlation id, which is what
        a latency report needs. It never logs payloads, SKUs or personal data.
        """
        logger.info(
            "cart operation=%s completed_ms=%.0f correlation_id=%s",
            tool,
            (perf_counter() - started) * 1000,
            correlation_id_var.get(),
        )

    async def _touch(self, conversation_id) -> None:
        try:
            await self._conversation_context.touch(conversation_id)
        except Exception:
            logger.warning(
                "cart conversation touch failed correlation_id=%s",
                correlation_id_var.get(),
            )

    @staticmethod
    def _main_image(detail: dict[str, Any]) -> str | None:
        images = detail.get("images")
        if not images or isinstance(images, (str, bytes)):
            return None
        first = next(iter(images), None)
        return first.strip() or None if isinstance(first, str) else None

    @classmethod
    def _variant_required_error(
        cls, detail: dict[str, Any], variant: dict[str, Any], quantity: int = 1,
        variantes: list[dict[str, Any]] | None = None,
    ) -> CartError:
        """Build the VARIANTE_REQUERIDA error with product identity for the selector.

        `cantidad` travels with the selector so the add that completes the
        variant keeps the quantity the customer asked for (issue #382).
        """
        raw_name = detail.get("name")
        product_name = raw_name.strip() if isinstance(raw_name, str) else ""
        faltantes = variant["faltantes"]
        missing = " y ".join(faltantes)
        prompt = (
            f"{product_name}: ¿en qué {missing} lo buscas?"
            if product_name
            else f"¿En qué {missing} lo buscas?"
        )
        data: dict[str, Any] = {
            "product_id": detail.get("product_id"),
            "name": product_name or None,
            "image": cls._main_image(detail),
            "faltantes": faltantes,
            "seleccion": variant.get("seleccion", {}),
            "cantidad": quantity,
        }
        if variantes:
            data["variantes"] = variantes
        return CartError("VARIANTE_REQUERIDA", prompt, data)

    async def _variant_options(
        self, detail: dict[str, Any], live: CartLiveReads,
        exhausted_sku: str | None = None,
    ) -> list[dict[str, Any]]:
        """Selector options with their availability, from ONE batched read.

        A failed read never blocks the selector: the options go out with
        `availability: None` (never assumed AGOTADO). `exhausted_sku` is a SKU
        this operation already saw rejected as AGOTADO.
        """
        rows = [
            row for row in normalize_detail(detail)["variants"]
            if isinstance(row, dict) and row.get("sku")
        ]
        skus = [str(row["sku"]) for row in rows]
        statuses: dict[str, str] = {}
        if skus:
            try:
                for row in await self._availability_rows(skus, live):
                    if isinstance(row, dict) and row.get("status") in _SELECTOR_AVAILABILITY:
                        statuses[str(row.get("sku"))] = row["status"]
            except Exception as exc:
                module, status, code = failure_summary(exc, default_module="products")
                logger.warning(
                    "cart selector availability failed module=%s status=%s code=%s correlation_id=%s",
                    module,
                    status,
                    code,
                    correlation_id_var.get(),
                )
        if exhausted_sku is not None:
            statuses[exhausted_sku] = "AGOTADO"
        return [
            {
                "sku": str(row["sku"]),
                "talla": row.get("talla"),
                "color": row.get("color"),
                "availability": statuses.get(str(row["sku"])),
            }
            for row in rows
        ]

    async def _exhausted_variant_error(
        self, detail: dict[str, Any], sku: str, quantity: int, live: CartLiveReads
    ) -> CartError:
        """Friendly answer for an AGOTADO variant (validacion-stock, tarjetas-detalle-producto).

        With other variants left it re-opens the selector without the exhausted
        attribute; with none left it just says so. No quantities, no SKU text.
        """
        raw_name = detail.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        of_product = f" de {name}" if name else ""
        options = await self._variant_options(detail, live, exhausted_sku=sku)
        chosen = next((row for row in options if row["sku"] == sku), None)
        if chosen is None:
            return CartError("SKU_AGOTADO", f"Ese producto{of_product} está agotado por ahora.")
        remaining = [
            row for row in options
            if row["sku"] != sku and row["availability"] != "AGOTADO"
        ]
        if not remaining:
            if len(options) > 1:
                return CartError(
                    "SKU_AGOTADO", f"{name or 'Este producto'} está agotado en todas sus tallas."
                )
            return CartError("SKU_AGOTADO", f"{name or 'Este producto'} está agotado por ahora.")
        selection = {
            key: str(chosen[key]).strip()
            for key in ("talla", "color") if chosen.get(key)
        }
        kept = {
            key: value for key, value in selection.items()
            if any(
                isinstance(row.get(key), str) and row[key].casefold() == value.casefold()
                for row in remaining
            )
        }
        if len(kept) == 2:
            del kept["color"]  # the pair is exhausted: ask for the color again
        missing = [key for key in selection if key not in kept]
        if "talla" in selection:
            label = f"La talla {selection['talla']}"
            if "color" in selection:
                label += f" ({selection['color']})"
            verb = "agotada"
        elif "color" in selection:
            label, verb = f"El color {selection['color']}", "agotado"
        else:
            label, verb = "Esa opción", "agotada"
        return CartError(
            "VARIANTE_REQUERIDA",
            f"{label}{of_product} está {verb}. Elige otra opción:",
            {
                "product_id": detail.get("product_id"),
                "name": name or None,
                "image": self._main_image(detail),
                "faltantes": missing,
                "seleccion": kept,
                "cantidad": quantity,
                "variantes": options,
            },
        )

    @staticmethod
    def _variant_label(variant: dict | None) -> str | None:
        if not variant:
            return None
        parts = [p for p in (variant.get("talla"), variant.get("color")) if p]
        return " / ".join(str(p) for p in parts) or None

    @staticmethod
    def _variant_suffix(variant: dict | None) -> str:
        label = ManageCartUseCase._variant_label(variant)
        return f" ({label})" if label else ""

    @staticmethod
    def _map_module_error(exc: Exception, *, inactive: bool = False):
        if isinstance(exc, CartError):
            return exc
        if isinstance(exc, ModuleRequestError) and exc.status == 404 and inactive:
            return CartError("PRODUCTO_NO_DISPONIBLE", exc.code)
        if isinstance(exc, ModuleRequestError) and exc.status == 429:
            # A17: rate limiting is not a commercial state; keep the HTTP meaning.
            retry_after = getattr(exc, "retry_after", None)
            return CartError(
                "DEMASIADAS_SOLICITUDES",
                "Productos limitó las consultas; intenta en unos segundos.",
                {"retryAfter": retry_after} if retry_after else None,
            )
        if isinstance(exc, ModuleRequestError) and exc.status in (401, 403, 422):
            # Authorization and invalid-payload answers never become stock states.
            return CartError("SERVICIO_NO_DISPONIBLE", exc.code)
        if isinstance(exc, ModuleRequestError):
            return CartError(exc.code, exc.detail)
        if isinstance(exc, ModuleUnavailableError):
            return CartError("SERVICIO_NO_DISPONIBLE", exc.module)
        return CartError("SERVICIO_NO_DISPONIBLE", GENERIC_UNAVAILABLE_TEXT)


def _coupon_explicitly_rejected(evaluation: dict) -> bool:
    """Productos rejected the coupon in this evaluation.

    The published `POST /promociones/evaluar` response has no `coupon_applied`
    field: a rejected coupon comes back with `reason`. `coupon_applied: false`
    is still honoured for older payloads.
    """
    if "coupon_applied" in evaluation:
        return evaluation.get("coupon_applied") is False
    return bool(evaluation.get("reason"))


def _coupon_rejection(with_coupon: dict, without_coupon: dict) -> str | None:
    """Rejection reason for a coupon, or None when Productos applied it.

    Productos answers 200 with `reason: null` both when the coupon wins and when
    it is eligible but loses against a non-combinable automatic promotion; in
    the second case the discount is the same as without the coupon.
    """
    if "coupon_applied" in with_coupon:
        if with_coupon.get("coupon_applied"):
            return None
        return str(with_coupon.get("reason") or with_coupon.get("motivo") or "INEXISTENTE")
    if with_coupon.get("reason"):
        return str(with_coupon["reason"])
    gained = (amount(with_coupon.get("discount_amount")) or Decimal("0")) - (
        amount(without_coupon.get("discount_amount")) or Decimal("0")
    )
    return None if gained > 0 else "NO_COMBINABLE"


def _coupon_savings(with_coupon: dict, without_coupon: dict | None) -> Decimal:
    """Savings the coupon itself adds: discount with coupon minus without it."""
    zero = Decimal("0")
    with_amount = amount(with_coupon.get("discount_amount")) or zero
    without_amount = amount((without_coupon or {}).get("discount_amount")) or zero
    return max(with_amount - without_amount, zero)


def _coupon_rejection_text(motivo: str) -> str:
    """Customer-facing text for a coupon rejection; never the raw code."""
    code = motivo.upper()
    if "MINIMO" in code or "MINIMUM" in code:
        return "Tu compra no alcanza el monto mínimo de este cupón."
    if "COMBINABLE" in code:
        return (
            "El cupón no aplica a los productos de tu carrito o no se combina "
            "con la promoción que ya tienen."
        )
    if "PRODUCTO" in code or "ALCANCE" in code:
        return "El cupón no aplica a los productos de tu carrito."
    if "EXPIRADO" in code or "VIGENTE" in code:
        return "El cupón no está vigente."
    if "LIMITE" in code or "AGOTADO" in code:
        return "El cupón ya no tiene usos disponibles para tu cuenta."
    if "CANAL" in code:
        return "El cupón no está disponible en este canal."
    return "El cupón no es válido."


def _cart_count_text(lines: int, total) -> str:
    """"Tu carrito: 1 producto · S/ 249.90" (SPEC-11), singular for one line."""
    noun = "producto" if lines == 1 else "productos"
    return f"Tu carrito: {lines} {noun} · S/ {float(total):.2f}"


def _insufficient_stock_text(total: int) -> str:
    """Customer-facing stock rejection (#391).

    Productos only answers SUFICIENTE/INSUFICIENTE for the requested quantity,
    never the units left (SPEC-10, A16/A17), so the text cannot promise a
    number: it says so and offers trying with fewer units.
    """
    if total <= 1:
        return "No hay stock suficiente para agregar este producto ahora."
    return (f"No hay stock suficiente para {total} unidades. No podemos ver cuántas "
            "quedan; prueba con menos unidades.")
