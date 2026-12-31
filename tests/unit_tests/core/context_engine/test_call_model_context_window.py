# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Budget resolution must follow the model that actually serves the call."""

from types import SimpleNamespace

from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.context_engine.processor.budget_guard import effective_context_budget
from openjiuwen.core.context_engine.schema.config import ContextEngineConfig
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent

BOUND_WINDOW = 1048576
SMALLER_MODEL = "glm-52"
DEFAULT_WINDOW = 200000


def _context(**overrides) -> SessionModelContext:
    config = ContextEngineConfig(
        model_name="bound-model",
        model_context_window_tokens_override=BOUND_WINDOW,
        enable_openrouter_model_context_window_tokens=False,
        **overrides,
    )
    return SessionModelContext(
        context_id="ctx",
        session_id="sess",
        config=config,
        history_messages=[],
    )


def test_bound_model_override_does_not_size_another_model_call():
    context = _context()

    assert context._context_max_for_call({}) == BOUND_WINDOW
    assert context._context_max_for_call({"model_name": "bound-model"}) == BOUND_WINDOW
    # Another model has its own (here: unknown) window; falling back to the
    # bound model's 1M is what let history grow past the real 200k limit.
    assert context._context_max_for_call({"model_name": SMALLER_MODEL}) == DEFAULT_WINDOW


def test_bound_model_override_match_is_case_insensitive():
    context = _context()

    assert context._context_max_for_call({"model_name": "BOUND-MODEL"}) == BOUND_WINDOW


def test_global_window_tokens_still_applies_to_every_model():
    context = _context(context_window_tokens=500000)

    assert context._context_max_for_call({"model_name": SMALLER_MODEL}) == 500000


def test_per_call_model_mapping_wins_for_that_model():
    context = _context(model_context_window_tokens={SMALLER_MODEL: 64000})

    assert context._context_max_for_call({"model_name": SMALLER_MODEL}) == 64000
    assert context._context_max_for_call({}) == BOUND_WINDOW


def test_get_context_window_remembers_call_model_for_later_resolution():
    context = _context()

    context._remember_call_model({"model_name": SMALLER_MODEL})

    assert context._resolve_context_model_name({}) == SMALLER_MODEL
    assert context._context_max_for_call({}) == DEFAULT_WINDOW


def test_budget_guard_uses_active_call_model():
    context = _context()
    # A 1M compressor model used to make the stale bound-model override
    # acceptable, so compression was sized at 1M no matter what was called.
    model_config = SimpleNamespace(model_name="deepseek-v4-pro")

    assert effective_context_budget(context, model_config=model_config) == BOUND_WINDOW

    context._remember_call_model({"model_name": SMALLER_MODEL})

    assert effective_context_budget(context, model_config=model_config) == DEFAULT_WINDOW


def test_budget_guard_ignores_stale_call_model_after_rebind():
    """A rebind must not let the old call model size budget or compression."""
    context = _context()
    context._remember_call_model({"model_name": SMALLER_MODEL})
    model_config = SimpleNamespace(model_name="deepseek-v4-pro")

    context._model_name = "other-model"

    assert effective_context_budget(context, model_config=model_config) == BOUND_WINDOW
    assert context._context_max_for_call({}) == BOUND_WINDOW


def test_compression_trigger_ignores_stale_call_model_after_rebind():
    """Session memory must not size the trigger from the pre-rebind model."""
    context = _context()
    context._remember_call_model({"model_name": SMALLER_MODEL})
    assert context._context_max_for_call({}) == DEFAULT_WINDOW

    context._model_name = "other-model"

    assert context._context_max_for_call({}) == BOUND_WINDOW


def test_react_agent_reports_call_model_for_context_window():
    agent = ReActAgent.__new__(ReActAgent)
    agent._llm = SimpleNamespace(model_client_config=SimpleNamespace(model_name="glm-52"))

    assert agent._context_call_model_kwargs() == {"model_name": "glm-52"}


def test_react_agent_omits_model_name_when_unknown():
    agent = ReActAgent.__new__(ReActAgent)

    assert agent._context_call_model_kwargs() == {}


def test_context_window_tokens_follows_last_call_model():
    """The public accessor must report the window of the call being served."""
    context = _context()
    assert context.context_window_tokens() == BOUND_WINDOW

    context._remember_call_model({"model_name": SMALLER_MODEL})

    assert context.context_window_tokens() == DEFAULT_WINDOW


def test_rebound_engine_ignores_stale_call_model():
    """A call model recorded under another binding must not outrank the binding."""
    context = _context()
    context._remember_call_model({"model_name": SMALLER_MODEL})
    assert context._resolve_context_model_name({}) == SMALLER_MODEL

    # Engine rebound to a different model: the recorded call model is stale.
    context._model_name = "other-model"

    assert context._resolve_context_model_name({}) == "other-model"


def test_budget_guard_keeps_compressor_model_window():
    """The compressor's own (smaller) window must stay a candidate."""
    context = _context(model_context_window_tokens={SMALLER_MODEL: 64000})
    context._remember_call_model({"model_name": "another-model"})
    model_config = SimpleNamespace(model_name=SMALLER_MODEL)

    assert effective_context_budget(context, model_config=model_config) == 64000
