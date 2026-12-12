# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

from unittest.mock import MagicMock

from openjiuwen.core.controller.modules.intent_toolkits import IntentToolkits


def _make_toolkits() -> IntentToolkits:
    return IntentToolkits(event=MagicMock(), confidence_threshold=0.5)


class TestGetOpenAIToolSchemas:
    def test_no_choices_returns_all_schemas(self):
        toolkits = _make_toolkits()
        schemas = toolkits.get_openai_tool_schemas()
        assert len(schemas) == len(toolkits._tool_schema_choices)

    def test_choices_filters_to_requested_keys_only(self):
        """A non-empty choices list must filter the schemas to exactly the
        requested keys, not return every registered schema."""
        toolkits = _make_toolkits()
        all_keys = list(toolkits._tool_schema_choices.keys())
        wanted = all_keys[:2]

        schemas = toolkits.get_openai_tool_schemas(wanted)

        names = [schema["function"]["name"] for schema in schemas]
        assert sorted(names) == sorted(wanted)

    def test_choices_with_unknown_key_is_skipped(self):
        """Keys absent from the registry are skipped instead of raising."""
        toolkits = _make_toolkits()
        first = list(toolkits._tool_schema_choices.keys())[0]

        schemas = toolkits.get_openai_tool_schemas([first, "not_a_real_choice"])

        names = [schema["function"]["name"] for schema in schemas]
        assert names == [first]

    def test_choices_with_duplicate_keys_returns_unique_schemas(self):
        """Duplicate keys in choices must yield one schema per key: repeated
        tool names in one request are rejected by OpenAI with a 400 error."""
        toolkits = _make_toolkits()
        first = list(toolkits._tool_schema_choices.keys())[0]

        schemas = toolkits.get_openai_tool_schemas([first, first, first])

        names = [schema["function"]["name"] for schema in schemas]
        assert names == [first]
