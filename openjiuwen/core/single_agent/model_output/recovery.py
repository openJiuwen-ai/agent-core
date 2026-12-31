"""One-shot recovery handoff after the outer turn.step handler returns."""

import json
from dataclasses import dataclass

DEFAULT_HINT = "请继续未完成的任务，直接调用工具或给出结果，避免重复之前的推理。"
DECISION = "_output_recovery"
EXHAUSTED = object()
COUNT = "_output_continues"


@dataclass
class Stop:
    channel: str
    cut: int
    steering: str | None
    limit: int

    def sanitize(self, message):
        field = "reasoning_content" if self.channel == "reasoning" else "content"
        setattr(message, field, (getattr(message, field) or "")[: self.cut])
        message.provider_content = None
        for field in ("completion_token_ids", "logprobs", "parser_content"):
            if hasattr(message, field):
                setattr(message, field, None)
        message.tool_calls = [call for call in message.tool_calls or () if _complete(call)]


def _complete(call):
    if not call.id or not call.name:
        return False
    try:
        return isinstance(json.loads(call.arguments), dict)
    except (TypeError, ValueError):
        return False


def decide(ctx, message, can_continue):
    stop = ctx.extra.pop(DECISION, None)
    if message.tool_calls:
        ctx.extra.pop(COUNT, None)
        return None
    if not stop or (message.content and str(message.content).strip()):
        return None
    if not can_continue or ctx.extra.get(COUNT, 0) >= stop.limit:
        return EXHAUSTED
    return stop.steering or DEFAULT_HINT
