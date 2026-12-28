# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from typing import List, Optional

from openjiuwen.core.foundation.llm import Model
from openjiuwen.core.foundation.llm.utils.responses_utils import (
    OpenAIAccountResponsesError,
    ResponsesStreamInterruptedError,
)
from openjiuwen.core.single_agent.rail.base import AgentRail, AgentCallbackContext


def _exception_chain(exc: Optional[BaseException]) -> List[BaseException]:
    chain: List[BaseException] = []
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while isinstance(current, BaseException) and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        cause = getattr(current, "__cause__", None)
        if not isinstance(cause, BaseException):
            cause = getattr(current, "cause", None)
        if not isinstance(cause, BaseException) and not getattr(current, "__suppress_context__", False):
            context = getattr(current, "__context__", None)
            cause = context if isinstance(context, BaseException) else None
        current = cause if isinstance(cause, BaseException) else None
    return chain


def _is_cancelled_stream(chain: List[BaseException]) -> bool:
    """A Responses stream someone cancelled on purpose (the reader marks it "don't retry")."""
    for item in chain:
        details = getattr(item, "details", None)
        if isinstance(item, OpenAIAccountResponsesError) and isinstance(details, dict):
            if details.get("should_retry") is False:
                return True
    return False


class ModelBackupRail(AgentRail):
    """Switch to the next backup model when a model call fails, and try the call again.

    Two stream failures are treated apart:

    - A cancelled Responses stream switches nothing: someone stopped that answer on
      purpose, so no model is asked again.
    - A broken Responses stream (``ResponsesStreamInterruptedError``) is first retried on
      the same model when another rail (``ModelAnomalyDetectionRail``, which runs first)
      has already asked for that; the backup takes over once those retries are used up.
    """

    def __init__(self, backup_models: List[Model]):
        super().__init__()
        self.backup_models = backup_models
        self.index = 0

    async def on_model_exception(self, ctx: AgentCallbackContext) -> None:
        chain = _exception_chain(ctx.exception)
        if _is_cancelled_stream(chain):
            return
        broken_stream = any(isinstance(item, ResponsesStreamInterruptedError) for item in chain)
        if broken_stream and ctx.has_retry_request:
            return
        if hasattr(ctx.agent, "set_llm") and self.index < len(self.backup_models):
            ctx.agent.set_llm(self.backup_models[self.index])
            self.index += 1
            ctx.request_retry()
