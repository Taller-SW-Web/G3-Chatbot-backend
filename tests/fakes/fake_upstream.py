"""Recording proxies over the Productos/Inventario ports (issue #328).

`FakeCatalogPort`/`FakeInventoryPort` answer live reads from the seeds
(ADR-0022). These proxies add what the cart latency work needs: an ordered
record of every outbound read, an injectable failure and a fixed per-call
latency. With them a unit test asserts the exact number of G6 calls a cart
mutation makes, and the benchmark in `tests/performance/` compares the
before/after call graph and wall time without a network.

Test-only: nothing under `src/` imports this module.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from src.modules.mod_catalog.adapters.fake_products import (
    FakeCatalogPort,
    FakeInventoryPort,
)


class CallLog:
    """Ordered record of the outbound reads, with a deterministic latency model."""

    def __init__(self, latency_seconds: float = 0.0):
        self.latency_seconds = latency_seconds
        self.calls: list[dict[str, Any]] = []
        self.started_at = time.perf_counter()

    def reset(self) -> None:
        self.calls.clear()
        self.started_at = time.perf_counter()

    @property
    def ops(self) -> list[str]:
        return [call["op"] for call in self.calls]

    @property
    def total(self) -> int:
        return len(self.calls)

    def count(self, op: str) -> int:
        return self.ops.count(op)

    def details(self, op: str) -> list[Any]:
        return [call["detail"] for call in self.calls if call["op"] == op]

    def sequence(self) -> str:
        """One line with the call names in the order they were issued."""
        return " -> ".join(self.ops) or "(no upstream calls)"

    async def _enter(self, op: str, detail: Any, failures: dict[str, BaseException]) -> None:
        self.calls.append({
            "op": op,
            "detail": detail,
            "at_ms": (time.perf_counter() - self.started_at) * 1000,
        })
        if self.latency_seconds:
            await asyncio.sleep(self.latency_seconds)
        error = failures.get(op)
        if error is not None:
            raise error


class RecordingCatalog:
    """`ProductCatalogPort` proxy that records, delays and can fail per read."""

    def __init__(
        self,
        inner: FakeCatalogPort | None = None,
        *,
        log: CallLog,
        failures: dict[str, BaseException] | None = None,
    ):
        self.inner = inner if inner is not None else FakeCatalogPort()
        self.log = log
        self.failures = dict(failures or {})

    async def search_products(self, *, q=None, **kwargs):
        await self.log._enter("search_products", q, self.failures)
        return await self.inner.search_products(q=q, **kwargs)

    async def get_product_detail(self, product_id, **kwargs):
        await self.log._enter("get_product_detail", product_id, self.failures)
        return await self.inner.get_product_detail(product_id, **kwargs)

    async def get_price(self, sku, **kwargs):
        await self.log._enter("get_price", sku, self.failures)
        return await self.inner.get_price(sku, **kwargs)

    async def get_prices(self, skus, **kwargs):
        await self.log._enter("get_prices", list(skus), self.failures)
        return await self.inner.get_prices(skus, **kwargs)

    async def evaluate_promotions(self, lines, **kwargs):
        await self.log._enter(
            "evaluate_promotions", [dict(line) for line in lines], self.failures
        )
        return await self.inner.evaluate_promotions(lines, **kwargs)

    async def list_promotions(self, **kwargs):
        await self.log._enter("list_promotions", None, self.failures)
        return await self.inner.list_promotions(**kwargs)


class RecordingInventory:
    """`InventoryPort` proxy that records, delays and can fail per read."""

    def __init__(
        self,
        inner: FakeInventoryPort | None = None,
        *,
        log: CallLog,
        failures: dict[str, BaseException] | None = None,
    ):
        self.inner = inner if inner is not None else FakeInventoryPort({})
        self.log = log
        self.failures = dict(failures or {})

    async def get_availability(self, skus, **kwargs):
        await self.log._enter("get_availability", list(skus), self.failures)
        return await self.inner.get_availability(skus, **kwargs)

    async def verify_quantities(self, lines, **kwargs):
        await self.log._enter(
            "verify_quantities", [dict(line) for line in lines], self.failures
        )
        return await self.inner.verify_quantities(lines, **kwargs)

    async def get_sku_availability(self, sku, **kwargs):
        await self.log._enter("get_sku_availability", sku, self.failures)
        return await self.inner.get_sku_availability(sku, **kwargs)
