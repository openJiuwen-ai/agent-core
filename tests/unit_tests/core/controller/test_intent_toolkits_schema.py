# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""IntentToolkits tool schemas must stay in sync with handler signatures.

A schema-declared parameter the handler does not accept crashes the whole
intent round the moment the model passes it (issue #2742: create_task
declared dependent_task_id while the method takes only confidence and
task_description)."""

import inspect
from types import SimpleNamespace

from openjiuwen.core.controller.modules.intent_toolkits import IntentToolkits


def _toolkits() -> IntentToolkits:
    return IntentToolkits(SimpleNamespace(), 0.7)


class TestIntentToolkitsSchemaConsistency:

    @staticmethod
    def test_create_task_schema_has_no_ghost_parameter():
        tk = _toolkits()
        schema = tk._tool_schema_choices["create_task"]["function"]
        props = schema["parameters"]["properties"]
        assert "dependent_task_id" not in props
        assert set(props) == {"confidence", "task_description"}

    @staticmethod
    def test_schema_parameters_match_handler_signatures():
        tk = _toolkits()
        for name, tool in tk._tool_schema_choices.items():
            props = set(tool["function"]["parameters"]["properties"])
            handler = getattr(tk, name)
            sig_params = set(inspect.signature(handler).parameters)
            ghost = props - sig_params
            assert not ghost, (
                f"{name}: schema declares parameters the handler does not "
                f"accept, the model crashes the intent round when passing them: {ghost}"
            )

    @staticmethod
    def test_dependencies_route_to_dedicated_tool():
        tk = _toolkits()
        dep_props = set(
            tk._tool_schema_choices["create_dependent_task"]["function"]["parameters"]["properties"]
        )
        assert "dependent_task_ids" in dep_props
