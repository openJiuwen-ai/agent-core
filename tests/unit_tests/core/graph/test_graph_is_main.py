# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Main vs subgraph is decided by an explicit flag, not only by config being absent."""

# Import the workflow package first: graph imports vertex, which imports workflow.
from openjiuwen.core.workflow.workflow import Workflow

from openjiuwen.core.graph.graph import resolve_is_main
from openjiuwen.core.graph.pregel import IS_MAIN, PregelConfig

_ = Workflow  # keeps the import order above explicit


class TestResolveIsMain:
    def test_no_config_is_the_main_graph(self):
        assert resolve_is_main(None) is True

    def test_explicit_flag_wins_over_the_config_being_present(self):
        assert resolve_is_main({IS_MAIN: True}) is True
        assert resolve_is_main({IS_MAIN: False}) is False

    def test_config_without_the_flag_keeps_the_subgraph_reading(self):
        assert resolve_is_main(PregelConfig(recursion_limit=5)) is False
