# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""A duplicate provider name must not silently replace the first factory."""

from __future__ import annotations

from typing import Any, Callable

import pytest

from openjiuwen.harness.manifest.registration import (
    ensure_builtin_elements_registered,
    register_from_catalog,
)
from openjiuwen.harness.schema import deep_agent_spec


def _factory_a(params: Any, context: Any) -> str:
    return "a"


def _factory_b(params: Any, context: Any) -> str:
    return "b"


REGISTRARS: list[tuple[str, str, Callable[..., Any]]] = [
    ("rail", "_RAIL_PROVIDER_REGISTRY", deep_agent_spec.register_rail_provider),
    ("tool", "_TOOL_PROVIDER_REGISTRY", deep_agent_spec.register_tool_provider),
    ("sub-agent", "_SUBAGENT_PROVIDER_REGISTRY", deep_agent_spec.register_subagent_provider),
]


class _RecordingLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str) -> None:
        self.warnings.append(message)


@pytest.fixture(autouse=True)
def empty_registries(monkeypatch):
    for _kind, attribute, _register in REGISTRARS:
        monkeypatch.setattr(deep_agent_spec, attribute, {})


@pytest.mark.parametrize("kind, attribute, register", REGISTRARS)
def test_a_different_factory_under_the_same_name_is_refused(kind, attribute, register):
    register("platform.demo", _factory_a)

    with pytest.raises(ValueError, match="already registered"):
        register("platform.demo", _factory_b)

    assert getattr(deep_agent_spec, attribute)["platform.demo"] is _factory_a


@pytest.mark.parametrize("kind, attribute, register", REGISTRARS)
def test_registering_the_same_factory_twice_is_a_no_op(kind, attribute, register):
    register("platform.demo", _factory_a)
    register("platform.demo", _factory_a)

    assert getattr(deep_agent_spec, attribute)["platform.demo"] is _factory_a


@pytest.mark.parametrize("kind, attribute, register", REGISTRARS)
def test_override_replaces_the_factory_and_warns(kind, attribute, register, monkeypatch):
    recorder = _RecordingLogger()
    monkeypatch.setattr(deep_agent_spec, "logger", recorder)
    register("platform.demo", _factory_a)

    register("platform.demo", _factory_b, override=True)

    assert getattr(deep_agent_spec, attribute)["platform.demo"] is _factory_b
    assert len(recorder.warnings) == 1
    assert kind in recorder.warnings[0]
    assert "platform.demo" in recorder.warnings[0]


def test_catalog_sync_can_run_twice():
    ensure_builtin_elements_registered()

    register_from_catalog()
    register_from_catalog()

    assert deep_agent_spec._TOOL_PROVIDER_REGISTRY
    assert deep_agent_spec._RAIL_PROVIDER_REGISTRY
