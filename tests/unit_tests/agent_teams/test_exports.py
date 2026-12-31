# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for the PEP 562 lazy re-exports of openjiuwen.agent_teams."""

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

import openjiuwen.agent_teams as agent_teams
import openjiuwen.agent_teams.workflow as workflow

EXPORT_MODULES = (
    pytest.param(agent_teams, id="agent_teams"),
    pytest.param(workflow, id="agent_teams.workflow"),
)

# Entry modules that used to fail when they were the first import of a fresh
# interpreter: the eager package __init__ masked import-order cycles between
# agent_teams submodules, lazy re-exports made every submodule a possible entry.
FRESH_IMPORT_MODULES = (
    "openjiuwen.agent_teams",
    "openjiuwen.agent_teams.extensions.events",
    "openjiuwen.agent_teams.external",
    "openjiuwen.agent_teams.group_chat.message_handler",
    "openjiuwen.agent_teams.team_workspace.layout",
    "openjiuwen.agent_teams.tools.database.message_dao",
    "openjiuwen.agent_teams.tools.models",
    "openjiuwen.agent_teams.workflow.runner",
)


@pytest.mark.level0
@pytest.mark.parametrize("module", EXPORT_MODULES)
def test_all_matches_lazy_export_table(module):
    """__all__ and _LAZY_EXPORTS must declare exactly the same symbols."""
    assert len(module.__all__) == len(set(module.__all__)), "__all__ contains duplicate symbols"
    assert set(module.__all__) == set(module._LAZY_EXPORTS)


@pytest.mark.level0
@pytest.mark.parametrize("module", EXPORT_MODULES)
def test_every_lazy_export_resolves(module):
    """Every (module, attr) pair must resolve to a real object and be cached in module globals."""
    for name in module.__all__:
        module_name, attr_name = module._LAZY_EXPORTS[name]
        expected = getattr(importlib.import_module(module_name), attr_name)
        assert getattr(module, name) is expected
        assert module.__dict__[name] is expected


@pytest.mark.level1
@pytest.mark.parametrize("module", EXPORT_MODULES)
def test_lazy_export_goes_through_module_getattr(module):
    """An export that is not cached yet must be resolved lazily on first access."""
    for name in module.__all__:
        module.__dict__.pop(name, None)

        value = getattr(module, name)

        module_name, attr_name = module._LAZY_EXPORTS[name]
        assert value is getattr(importlib.import_module(module_name), attr_name)
        assert module.__dict__[name] is value


@pytest.mark.level1
@pytest.mark.parametrize("module", EXPORT_MODULES)
def test_star_import_respects_all_order(module):
    """``from pkg import *`` must export exactly __all__, in declaration order."""
    namespace = {}
    exec(f"from {module.__name__} import *", namespace)
    imported = [key for key in namespace if key != "__builtins__"]
    assert imported == list(module.__all__)


@pytest.mark.level0
@pytest.mark.parametrize("module", EXPORT_MODULES)
def test_dir_contains_all_public_symbols(module):
    """dir(module) must be sorted and contain every symbol from __all__."""
    names = dir(module)
    assert names == sorted(names)
    assert set(module.__all__) <= set(names)


@pytest.mark.level0
@pytest.mark.parametrize("module", EXPORT_MODULES)
def test_unknown_attribute_raises_attribute_error(module):
    """Accessing an undeclared attribute must still raise AttributeError."""
    with pytest.raises(AttributeError, match="has no attribute 'definitely_not_an_export'"):
        getattr(module, "definitely_not_an_export")


@pytest.mark.level0
@pytest.mark.parametrize("dotted", FRESH_IMPORT_MODULES)
def test_submodule_imports_cleanly_as_first_import_of_fresh_interpreter(dotted):
    """Every entry module must import cleanly as the very first openjiuwen import of a process."""
    repo_root = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [sys.executable, "-c", f"import {dotted}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"import {dotted} failed in fresh interpreter:\n{result.stderr}"
