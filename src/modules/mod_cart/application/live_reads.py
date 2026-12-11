"""Per-operation memo of live Productos (G6) reads (SPEC-10, issue #328).

A single cart mutation reads the same live answers twice: `_check_can_sell`
asks for the commercial availability of the line and `_cart_view` asks for it
again for the whole cart; `_live_price` asks for the regular price and
`_prices_map` asks for that same SKU again in the bulk read. SPEC-10 keeps
those reads live ("las decisiones de agregar o hacer checkout usan una consulta
en vivo, sin caché ... solo se reutilizan dentro del mismo turno"), so the
reuse is bounded to one operation: the memo is created when the operation
starts and dropped with it. It is never stored on the instance, because
`mod_checkout` and the expiry worker reuse a `ManageCartUseCase` across
requests.

Fail-closed rule: only rows that came back as a contract answer are remembered.
An absent SKU (no availability row, no price row) is never memoized, so the next
read asks again instead of freezing "not obtained" as if it were a state.
"""
from typing import Any, Iterable


class CartLiveReads:
    """The live price and availability rows one cart operation already read."""

    def __init__(self) -> None:
        self._prices: dict[str, dict[str, Any]] = {}
        self._availability: dict[str, dict[str, Any]] = {}

    # -- prices ---------------------------------------------------------------

    def price(self, sku: str) -> dict[str, Any] | None:
        return self._prices.get(str(sku))

    def missing_prices(self, skus: Iterable[str]) -> list[str]:
        return [str(sku) for sku in skus if str(sku) not in self._prices]

    def remember_price(self, sku: str, row: dict[str, Any]) -> dict[str, Any]:
        """Memoize a valid price row and return it with its `sku` normalized."""
        stored = {**row, "sku": str(row.get("sku") or sku)}
        self._prices[str(sku)] = stored
        return stored

    # -- commercial availability ---------------------------------------------

    def availability(self, sku: str) -> dict[str, Any] | None:
        return self._availability.get(str(sku))

    def availability_rows(self, skus: Iterable[str]) -> list[dict[str, Any]]:
        rows = (self._availability.get(str(sku)) for sku in skus)
        return [row for row in rows if row is not None]

    def missing_availability(self, skus: Iterable[str]) -> list[str]:
        return [str(sku) for sku in skus if str(sku) not in self._availability]

    def remember_availability(self, rows: Iterable[dict[str, Any]]) -> None:
        for row in rows:
            sku = str(row.get("sku") or "")
            if sku:
                self._availability[sku] = row
