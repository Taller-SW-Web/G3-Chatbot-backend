"""Deterministic latency benchmark for the cart mutations (issue #328).

The three mutations (`add`, `update_quantity`, `remove_item`) are measured
against the real use case with the seed-backed Productos/Inventario fakes
wrapped in recording proxies that charge a fixed latency per read. That makes
the measurement reproducible on any machine (no network, no database) and lets
the report show two things side by side: the upstream call graph and the wall
time of the operation.

Run from the repository root:

    python tests/performance/cart_latency_benchmark.py
    python tests/performance/cart_latency_benchmark.py --latency-ms 200 --iterations 30

The first iteration is a warm-up: it prints the call graph and is excluded from
the percentiles. `--latency-ms 0` measures pure orchestration overhead.
"""
from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.modules.mod_cart.application.manage_cart_use_case import (  # noqa: E402
    ManageCartUseCase,
)
from src.modules.mod_catalog.adapters.fake_products import (  # noqa: E402
    FakeInventoryPort,
)
from src.shared.domain.caller_identity import CallerIdentity  # noqa: E402
from tests.fakes.fake_commerce import (  # noqa: E402
    FakeCarts,
    FakeConversationContext,
    FakeItems,
    FakeUow,
)
from tests.fakes.fake_upstream import (  # noqa: E402
    CallLog,
    RecordingCatalog,
    RecordingInventory,
)

PRODUCT_ID = "prod-001"
SKU = "NIK-REV7-42-NEG"
OTHER_SKU = "ADI-PRED-42-NEG"
UNIT_PRICE = 10.0


class Harness:
    """Use case + fakes wired like the request scope, with a fresh cart per run."""

    def __init__(self, latency_seconds: float):
        self.log = CallLog(latency_seconds)
        self.carts = FakeCarts()
        self.items = FakeItems()
        self.uow = FakeUow()
        self.catalog = RecordingCatalog(log=self.log)
        self.inventory = RecordingInventory(
            FakeInventoryPort({}, default="DISPONIBLE"), log=self.log
        )
        self.caller = CallerIdentity(customer_id=uuid.uuid4())
        self.use_case = ManageCartUseCase(
            self.carts,
            self.items,
            self.catalog,
            self.inventory,
            FakeConversationContext(),
            self.uow,
        )

    async def fresh_cart(self, lines: tuple[str, ...] = ()):
        """One ACTIVE cart with the given lines, or an empty one (no upstream reads)."""
        for row in self.carts.rows.values():
            row.status = "CONVERTED"
        cart = await self.carts.crear_para_cliente(self.caller.customer_id)
        for sku in lines:
            await self.items.agregar(
                cart_id=cart.id,
                product_id=PRODUCT_ID,
                sku=sku,
                name=f"Producto {sku}",
                quantity=1,
                unit_price_ref=UNIT_PRICE,
            )
        return cart

    def line_id(self, cart, sku: str) -> str:
        row = next(
            row for row in self.items.rows.values()
            if row.cart_id == cart.id and row.sku == sku
        )
        return str(row.id)

    async def add(self):
        await self.fresh_cart()
        return await self.use_case.add(
            self.caller, None, sku=SKU, product_id=PRODUCT_ID, quantity=1,
            deliver_cross_sell=False,
        )

    async def add_to_existing_cart(self):
        """The line already in the cart needs its own live reads in the view."""
        await self.fresh_cart((OTHER_SKU,))
        return await self.use_case.add(
            self.caller, None, sku=SKU, product_id=PRODUCT_ID, quantity=1,
            deliver_cross_sell=False,
        )

    async def update_quantity(self):
        cart = await self.fresh_cart((SKU, OTHER_SKU))
        return await self.use_case.update_quantity(
            self.caller, None, item_id=self.line_id(cart, SKU), quantity=2,
        )

    async def update_quantity_single_line(self):
        """One-line cart: `_check_can_sell` already read everything the view needs."""
        cart = await self.fresh_cart((SKU,))
        return await self.use_case.update_quantity(
            self.caller, None, item_id=self.line_id(cart, SKU), quantity=2,
        )

    async def remove_item(self):
        cart = await self.fresh_cart((SKU, OTHER_SKU))
        return await self.use_case.remove_item(
            self.caller, None, item_id=self.line_id(cart, OTHER_SKU),
        )

    async def view(self):
        await self.fresh_cart((SKU, OTHER_SKU))
        return await self.use_case.view(self.caller, None)


OPERATIONS: tuple[tuple[str, str, Callable[[Harness], Awaitable[Any]]], ...] = (
    ("add", "POST /api/v1/carrito/items (empty cart)", Harness.add),
    ("add_to_existing_cart", "POST /api/v1/carrito/items (1 line)", Harness.add_to_existing_cart),
    ("update_quantity", "PATCH /api/v1/carrito/items/{item_id} (2 lines)", Harness.update_quantity),
    ("update_quantity_single_line", "PATCH /api/v1/carrito/items/{item_id} (1 line)", Harness.update_quantity_single_line),
    ("remove_item", "DELETE /api/v1/carrito/items/{item_id} (2 lines)", Harness.remove_item),
    ("view", "GET /api/v1/carrito (2 lines)", Harness.view),
)


def percentile(samples: list[float], value: float) -> float:
    ordered = sorted(samples)
    index = max(0, min(len(ordered) - 1, int(round((value / 100) * len(ordered) + 0.5)) - 1))
    return ordered[index]


async def measure(name, endpoint, operation, *, iterations: int, latency_seconds: float):
    harness = Harness(latency_seconds)
    samples: list[float] = []
    sequence = ""
    timeline: list[tuple[str, float]] = []
    for index in range(iterations + 1):
        harness.log.reset()
        started = time.perf_counter()
        await operation(harness)
        elapsed_ms = (time.perf_counter() - started) * 1000
        if index == 0:
            sequence = harness.log.sequence()
            timeline = [
                (call["op"], round(call["at_ms"], 1)) for call in harness.log.calls
            ]
            continue
        samples.append(elapsed_ms)
    return {
        "name": name,
        "endpoint": endpoint,
        "reads": harness.log.total,
        "breakdown": Counter(harness.log.ops),
        "sequence": sequence,
        "timeline": timeline,
        "p50": statistics.median(samples),
        "p95": percentile(samples, 95),
        "mean": statistics.fmean(samples),
        "samples": len(samples),
    }


def report(result, *, latency_ms: float) -> None:
    breakdown = ", ".join(
        f"{op}={count}" for op, count in sorted(result["breakdown"].items())
    ) or "none"
    timeline = " | ".join(f"{op}@{at:.0f}ms" for op, at in result["timeline"])
    print(f"== {result['name']} — {result['endpoint']}")
    print(f"   upstream reads: {result['reads']} ({breakdown})")
    print(f"   call graph: {result['sequence']}")
    print(f"   started at: {timeline}")
    print(
        f"   p50={result['p50']:.0f} ms  p95={result['p95']:.0f} ms  "
        f"mean={result['mean']:.0f} ms  n={result['samples']}  "
        f"(latency model {latency_ms:.0f} ms/read)"
    )
    print()


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latency-ms", type=float, default=120.0,
                        help="fixed latency charged per upstream read (default 120)")
    parser.add_argument("--iterations", type=int, default=15,
                        help="measured iterations per operation (default 15)")
    args = parser.parse_args(argv)
    latency_seconds = args.latency_ms / 1000

    results = []
    for name, endpoint, operation in OPERATIONS:
        results.append(await measure(
            name, endpoint, operation,
            iterations=args.iterations, latency_seconds=latency_seconds,
        ))

    print(f"Cart mutation latency — issue #328 (latency model {args.latency_ms:.0f} ms/read)")
    print(f"iterations={args.iterations} (+1 warm-up)\n")
    for result in results:
        report(result, latency_ms=args.latency_ms)

    print("| Operation | Endpoint | Upstream reads | p50 | p95 |")
    print("|---|---|---|---|---|")
    for result in results:
        print(
            f"| `{result['name']}` | `{result['endpoint']}` | {result['reads']} | "
            f"{result['p50']:.0f} ms | {result['p95']:.0f} ms |"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
