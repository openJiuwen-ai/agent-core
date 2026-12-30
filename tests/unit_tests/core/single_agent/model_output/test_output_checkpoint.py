import asyncio
from types import SimpleNamespace

import pytest

from openjiuwen.core.events import Event, ExtensionEventBus, OPS_BUILD_EVENT_TYPE
from openjiuwen.core.events.builtins.event_types.output_checkpoint import (
    CHECKPOINT,
    CURRENT,
    Checkpoint,
    Invocation,
)


@pytest.mark.asyncio
async def test_target_and_invocation_lifetime():
    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    data = Checkpoint("one", "c", "w", "scan", "content", 0, 10, 0, True, False)
    inv = Invocation(data, SimpleNamespace(read=lambda *args: "authorized"))
    seen = []

    async def handler(event, ops, forward):
        inv.ops = ops
        inv.authorized = lambda: True
        seen.append(await ops.model.read_output("w", "content"))
        with pytest.raises(PermissionError):
            await asyncio.create_task(ops.model.read_output("w", "content"))
        return await forward(event)

    for name in ("one", "two"):
        bus.register_event_handler(CHECKPOINT, handler, {"subscription_id": name})
    token = CURRENT.set(inv)
    try:
        await bus.trigger(Event(CHECKPOINT, data), trigger_context=inv)
    finally:
        CURRENT.reset(token)
    assert seen == ["authorized"] and inv.arrivals == 1
    with pytest.raises(PermissionError):
        await inv.ops.model.read_output("w", "content")
