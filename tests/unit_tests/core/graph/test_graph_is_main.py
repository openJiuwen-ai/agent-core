# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Main vs subgraph is decided by an explicit flag, not only by config being absent."""

from typing import Any

import pytest

# Import the workflow package first: graph imports vertex, which imports workflow.
from openjiuwen.core.workflow.workflow import Workflow

from openjiuwen.core.graph.graph import CompiledGraph, normalize_config, resolve_is_main
from openjiuwen.core.graph.pregel import IS_MAIN, PregelConfig
from openjiuwen.core.graph.pregel.config import create_inner_config

_ = Workflow  # keeps the import order above explicit


class _Session:
    def __init__(self, session_id: str = "s1", workflow_id: str = "wf1"):
        self._session_id = session_id
        self._workflow_id = workflow_id
        self.committed: Any = None

    def session_id(self) -> str:
        return self._session_id

    def workflow_id(self) -> str:
        return self._workflow_id

    def state(self):
        return self

    def commit_user_inputs(self, inputs):
        self.committed = inputs


class _Pregel:
    def __init__(self):
        self.config: Any = None

    async def run(self, config):
        self.config = config
        return "result"


class _Checkpointer:
    def __init__(self):
        self.calls: list[str] = []

    async def pre_workflow_execute(self, session, inputs):
        self.calls.append("pre")

    async def post_workflow_execute(self, session, result, exception):
        self.calls.append("post")


def _graph():
    pregel, checkpointer = _Pregel(), _Checkpointer()
    return CompiledGraph(pregel, checkpointer), pregel, checkpointer


class TestResolveIsMain:
    def test_no_config_is_the_main_graph(self):
        assert resolve_is_main(None) is True

    def test_explicit_flag_wins_over_the_config_being_present(self):
        assert resolve_is_main({IS_MAIN: True}) is True
        assert resolve_is_main({IS_MAIN: False}) is False

    def test_config_without_the_flag_keeps_the_subgraph_reading(self):
        assert resolve_is_main(PregelConfig(recursion_limit=5)) is False


class TestNormalizeConfig:
    def test_missing_session_keys_are_filled(self):
        resolved = normalize_config(PregelConfig(recursion_limit=5), "s1", "wf1")

        assert resolved["session_id"] == "s1"
        assert resolved["ns"] == "wf1"
        assert resolved["recursion_limit"] == 5

    def test_caller_values_are_kept(self):
        resolved = normalize_config({IS_MAIN: True, "session_id": "other", "ns": "ns2"}, "s1", "wf1")

        assert resolved["session_id"] == "other"
        assert resolved["ns"] == "ns2"


class TestInnerConfigDoesNotInheritIsMain:
    def test_flag_is_dropped_for_nested_calls(self):
        inner = create_inner_config(PregelConfig(is_main=True, session_id="s1"))

        assert IS_MAIN not in inner
        assert inner["session_id"] == "s1"


class TestInvokeSplit:
    @pytest.mark.asyncio
    async def test_no_config_runs_the_checkpoint_hooks(self):
        graph, pregel, checkpointer = _graph()
        session = _Session()

        await graph._invoke("in", session)

        assert checkpointer.calls == ["pre", "post"]
        assert pregel.config["session_id"] == "s1"
        assert pregel.config["ns"] == "wf1"

    @pytest.mark.asyncio
    async def test_explicit_main_config_also_runs_the_hooks_and_gets_session_keys(self):
        graph, pregel, checkpointer = _graph()

        await graph._invoke("in", _Session(), PregelConfig(is_main=True, recursion_limit=5))

        assert checkpointer.calls == ["pre", "post"]
        assert pregel.config["session_id"] == "s1"
        assert pregel.config["ns"] == "wf1"

    @pytest.mark.asyncio
    async def test_config_without_the_flag_stays_a_subgraph(self):
        graph, pregel, checkpointer = _graph()

        await graph._invoke("in", _Session(), PregelConfig(recursion_limit=5))

        assert checkpointer.calls == []
