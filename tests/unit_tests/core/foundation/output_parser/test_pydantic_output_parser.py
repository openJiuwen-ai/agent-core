# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for PydanticOutputParser."""

from typing import List
from unittest.mock import patch

import pytest
from pydantic import BaseModel, Field

from openjiuwen.core.common.security.user_config import UserConfig
from openjiuwen.core.foundation.llm import AssistantMessage, AssistantMessageChunk, PydanticOutputParser

_SAMPLE_AGE = 30
_SAMPLE_SCORE = 95


class _Tag(BaseModel):
    """Nested tag model for testing structured validation."""

    name: str
    weight: int = Field(ge=1)


class _Person(BaseModel):
    """Sample person schema for parser tests."""

    name: str
    age: int = Field(ge=0)
    tags: List[_Tag] = Field(default_factory=list)


async def _aiter(items):
    """Convert an iterable into an async iterator."""
    for item in items:
        yield item


class TestPydanticOutputParser:
    """Tests for PydanticOutputParser parsing, streaming, validation, and schema instructions."""

    @staticmethod
    def test_init_rejects_non_base_model():
        """Initializing with a non-BaseModel type raises TypeError."""
        with pytest.raises(TypeError, match="BaseModel subclass"):
            PydanticOutputParser(dict)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="BaseModel subclass"):
            PydanticOutputParser("not-a-model")  # type: ignore[arg-type]

    @staticmethod
    def test_format_instructions_contains_json_schema():
        """get_format_instructions embeds the Pydantic model's JSON Schema."""
        parser = PydanticOutputParser(_Person)
        assert parser.pydantic_model is _Person
        instructions = parser.get_format_instructions()
        assert "```json" in instructions
        assert '"name"' in instructions
        assert '"age"' in instructions
        assert '"tags"' in instructions

    @pytest.mark.asyncio
    @staticmethod
    async def test_parse_raw_fenced_and_assistant_message():
        """parse() handles raw JSON, fenced JSON blocks, and AssistantMessage inputs."""
        parser = PydanticOutputParser(_Person)

        raw = await parser.parse('{"name": "Alice", "age": 30, "tags": [{"name": "eng", "weight": 2}]}')
        assert isinstance(raw, _Person)
        assert raw.name == "Alice"
        assert raw.age == _SAMPLE_AGE
        assert raw.tags[0].name == "eng"

        fenced = await parser.parse('Here is the result:\n```json\n{"name": "Bob", "age": 25}\n```\nDone.')
        assert isinstance(fenced, _Person)
        assert fenced.name == "Bob"

        msg = AssistantMessage(content='{"name": "Carol", "age": 40}')
        from_msg = await parser.parse(msg)
        assert isinstance(from_msg, _Person)
        assert from_msg.name == "Carol"

    @pytest.mark.asyncio
    @staticmethod
    async def test_strict_mode_and_validation_failure_return_none():
        """strict=True rejects type coercion and invalid payloads return None in both log modes."""
        lenient = PydanticOutputParser(_Person, strict=False)
        coerced = await lenient.parse('{"name": "Dan", "age": "30"}')
        assert isinstance(coerced, _Person)
        assert coerced.age == _SAMPLE_AGE

        strict_parser = PydanticOutputParser(_Person, strict=True)
        with patch.object(UserConfig, "is_sensitive", return_value=False):
            assert await strict_parser.parse('{"name": "Dan", "age": "30"}') is None
        with patch.object(UserConfig, "is_sensitive", return_value=True):
            assert await strict_parser.parse('{"name": "Dan", "age": -5}') is None

        # Invalid JSON, empty string, and unsupported type all return None gracefully.
        assert await lenient.parse("{broken") is None
        assert await lenient.parse("") is None
        assert await lenient.parse(12345) is None  # type: ignore[arg-type]

    @pytest.mark.asyncio
    @staticmethod
    async def test_stream_parse_yields_validated_models():
        """stream_parse yields validated models from chunked strings and AssistantMessageChunks."""
        parser = PydanticOutputParser(_Person)

        str_chunks = _aiter([
            'Prefix ```json\n{"name": "Ada", ',
            '"age": 30}\n``` middle ',
            '```json\n{"name": "Bad", "age": -1}\n``` ',
            '```json\n{"name": "Grace", "age": 95}\n```',
        ])
        results = [item async for item in parser.stream_parse(str_chunks)]
        assert [p.name for p in results] == ["Ada", "Grace"]
        assert results[1].age == _SAMPLE_SCORE

        msg_chunks = _aiter([
            AssistantMessageChunk(content='```json\n{"name": "Linus", '),
            AssistantMessageChunk(content='"age": 30}\n```'),
        ])
        chunk_results = [item async for item in parser.stream_parse(msg_chunks)]
        assert len(chunk_results) == 1
        assert chunk_results[0].name == "Linus"
