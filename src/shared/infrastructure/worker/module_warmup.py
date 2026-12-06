"""Best-effort background warm-up tasks that modules may publish (`warm_up_*` coroutines).

A module declares `WARM_UP_TASKS = (coroutine_function, ...)` in its `module.py`. Each one
runs as a detached task for the life of the process: it never blocks or fails startup, an
error is logged, and shutdown cancels it. Used to keep G7 service tokens warm so no user
request pays for a cold fetch.
"""
import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from types import ModuleType

logger = logging.getLogger(__name__)


async def _run_guarded(name: str, task: Callable[[], Awaitable[None]]) -> None:
    try:
        await task()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Warm-up task %s stopped: %s: %s", name, type(exc).__name__, exc)


@asynccontextmanager
async def module_warmup_lifespan(modules: Iterable[ModuleType]):
    """Compose with another lifespan: starts every module's WARM_UP_TASKS, cancels them on exit."""
    tasks: list[asyncio.Task] = []
    for module in modules:
        for warm_up in getattr(module, "WARM_UP_TASKS", ()):
            name = f"warm-up:{module.__name__.rsplit('.', 2)[-2]}.{warm_up.__name__}"
            tasks.append(asyncio.create_task(_run_guarded(name, warm_up), name=name))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

