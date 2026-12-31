"""Operations bound to one live model-output handler."""

from openjiuwen.core.events import OPS_BUILD_EVENT_TYPE, HandlerLevel
from openjiuwen.core.events.builtins.event_types.output_checkpoint import checked


async def read_output(ops, snapshot_id, channel, latest=False):
    return checked(ops).read(snapshot_id, channel, latest)


async def schedule_checkpoint(ops, channel, **options):
    return checked(ops).schedule(channel, **options)


async def hold_output(ops, channel, evidence):
    return await checked(ops).hold(channel, evidence)


async def soft_stop(ops, channel, cut, reason, evidence, steering=None):
    return checked(ops).stop(channel, cut, reason, evidence, steering)


async def _build(event, ops, next_handler):
    builder = await next_handler(event)
    builder.add_namespace("model")
    for method in (read_output, schedule_checkpoint, hold_output):
        builder.add_method("model", method.__name__, method)
    builder.add_namespace("loop")
    builder.add_method("loop", "soft_stop", soft_stop)
    return builder


def register(bus):
    bus.register_event_handler(OPS_BUILD_EVENT_TYPE, _build, {}, HandlerLevel.BUILTIN)
