from __future__ import annotations

import asyncio
import gc
import weakref

import pytest
from prometheus_client import REGISTRY

from gramly_welcome.main import app


class RequestCycle:
    cycle: RequestCycle
    parent: list[RequestCycle]


def frozen_metric() -> float:
    return next(s.value for metric in REGISTRY.collect() for s in metric.samples
                if s.name == "welcome_api_gc_frozen_objects")


def test_startup_graph_is_frozen_but_request_cycles_are_collected() -> None:
    async def scenario() -> None:
        holder: list[RequestCycle] = []
        async with app.router.lifespan_context(app):
            assert gc.isenabled() and gc.get_freeze_count() > 0
            assert frozen_metric() > 0
            request = RequestCycle()
            request.cycle = request
            request.parent = holder
            holder.append(request)
            reference = weakref.ref(request)
            holder.clear()
            del request
            gc.collect(2)
            assert reference() is None
        assert gc.get_freeze_count() == 0 and frozen_metric() == 0

    asyncio.run(scenario())


def test_shutdown_unfreezes_the_heap_after_application_failure() -> None:
    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="application failure"):
            async with app.router.lifespan_context(app):
                assert gc.get_freeze_count() > 0
                raise RuntimeError("application failure")
        assert gc.get_freeze_count() == 0 and frozen_metric() == 0

    asyncio.run(scenario())
