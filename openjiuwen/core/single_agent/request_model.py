# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Model execution scoped to one request. Only opaque references cross task queues."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, replace
from typing import Any
from weakref import WeakValueDictionary

from openjiuwen.core.common.run_context import RunContext

REQUEST_MODEL_REF = "_execution_model_ref"
_active = ContextVar("execution_model", default=None)
_references = WeakValueDictionary()


@dataclass(frozen=True)
class RequestModelBinding:
    model: Any
    authorize: Callable[[], bool]
    context_window: int | None = None

    def check(self) -> None:
        if not self.authorize():
            raise PermissionError("Request model authorization expired")


def _with_ref(context, key, ref):
    if isinstance(context, RunContext):
        return replace(context, extra={**context.extra, key: ref})
    context = dict(context or {})
    context.pop(key, None)
    context["extra"] = {**(context.get("extra") or {}), key: ref}
    return context


class RequestModelLease:
    """The host owns this lease until its final stream/round is closed."""

    def __init__(self, agent, binding: RequestModelBinding):
        binding.check()
        self.agent = agent
        self.binding = binding
        self.ref = secrets.token_urlsafe(32)
        self.closed = False
        self.view = self._create_view(agent)
        _references[self.ref] = self

    def _create_view(self, agent):
        # Share tools/rails but never write model fields or context caches on the owner.
        view = copy(agent)
        view._config = agent._config.model_copy()
        view.context_engine = agent.context_engine.for_request(view._config.context_engine_config)
        if not getattr(self.binding.model.model_config, "model_name", None):
            raise ValueError("Missing request model name")
        view.set_llm(self.binding.model)
        if self.binding.context_window:
            view.update_model_context(model_name=view._config.model_name, model=self.binding.model,
                                      context_window_tokens=self.binding.context_window)
        view._request_model_lease = self
        return view

    def check(self):
        if self.closed or self.view._llm is not self.binding.model:
            raise PermissionError("Request model is no longer active")
        self.binding.check()

    def attach(self, inputs: dict) -> dict:
        """Preserve all existing round metadata, including tool references."""
        self.check()
        run = dict(inputs.get("run") or {})
        if inputs.get("run_context") is not None:
            return {**inputs, "run_context": _with_ref(inputs["run_context"], REQUEST_MODEL_REF, self.ref)}
        run["context"] = _with_ref(run.get("context"), REQUEST_MODEL_REF, self.ref)
        return {**inputs, "run": run}

    @contextmanager
    def activate(self):
        self.check()
        token = _active.set(self)
        try:
            yield self.view
        finally:
            _active.reset(token)

    def close(self):
        if not self.closed:
            self.closed = True
            _references.pop(self.ref, None)
            self.view.context_engine.invalidate_compaction_candidates()


def request_agent(agent, inputs):
    """Resolve once at ReAct entry, including direct dispatch from task-loop executors."""
    bound = getattr(agent, "_request_model_lease", None)
    if isinstance(bound, RequestModelLease):
        bound.check()
        return agent
    lease = _active.get()
    if isinstance(inputs, Mapping):
        context = inputs.get("run_context")
        if context is None and isinstance(inputs.get("run"), Mapping):
            context = inputs["run"].get("context")
        extra = context.get("extra") if isinstance(context, Mapping) else getattr(context, "extra", None)
        if isinstance(extra, Mapping) and REQUEST_MODEL_REF in extra:
            ref = extra[REQUEST_MODEL_REF]
            lease = _references.get(ref) if isinstance(ref, str) else None
            if not isinstance(lease, RequestModelLease) or agent is not lease.agent:
                raise PermissionError("Invalid request model reference")
    if lease is None or agent is not lease.agent:
        return agent
    lease.check()
    return lease.view


_PREPARE_REF = "_execution_model_prepare"


class RequestModelPreparer:
    """Host-owned callback for independently scheduled members in the same process."""

    def __init__(self, prepare):
        self.prepare = prepare
        self.ref = secrets.token_urlsafe(32)
        _references[self.ref] = self

    def attach(self, context):
        return _with_ref(context, _PREPARE_REF, self.ref)

    def close(self):
        _references.pop(self.ref, None)


async def prepare_request_agent(agent, inputs):
    view = request_agent(agent, inputs)
    if view is not agent or getattr(agent, "_request_model_lease", None) is not None:
        return view
    context = inputs.get("run_context") if isinstance(inputs, Mapping) else None
    if context is None and isinstance(inputs, Mapping) and isinstance(inputs.get("run"), Mapping):
        context = inputs["run"].get("context")
    extra = context.get("extra") if isinstance(context, Mapping) else getattr(context, "extra", None)
    if not isinstance(extra, Mapping) or _PREPARE_REF not in extra:
        return agent
    ref = extra[_PREPARE_REF]
    preparer = _references.get(ref) if isinstance(ref, str) else None
    if not isinstance(preparer, RequestModelPreparer):
        raise PermissionError("Invalid request model preparer")
    lease = await preparer.prepare(agent, inputs)
    if _references.get(ref) is not preparer:
        if lease is not None:
            lease.close()
        raise PermissionError("Request model preparer expired")
    if lease is None:
        return agent
    if lease.agent is not agent:
        raise PermissionError("Request model owner mismatch")
    lease.check()
    return lease.view


def inherited_model(agent, configured, default):
    """Only an inheriting child created by the bound parent may use its selection."""
    lease = _active.get()
    if lease is None or lease.agent is not agent:
        return configured or default
    if configured is None or configured is default:
        lease.check()
        return lease.binding.model
    return configured or default
