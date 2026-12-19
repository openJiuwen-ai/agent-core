# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from openjiuwen.extensions.semantic_cache import CacheScope, SemanticResponseCache


def _load_read_only_qa_example():
    root = Path(__file__).resolve().parents[4]
    example_path = root / "examples/semantic_cache/read_only_qa.py"
    spec = importlib.util.spec_from_file_location("qa_example", example_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to create module spec for {example_path}")
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    return example


class TestReadOnlyQAExample(unittest.IsolatedAsyncioTestCase):
    async def test_model_invocation_and_storage_approval(self):
        example = _load_read_only_qa_example()
        response = SimpleNamespace(content="answer", finish_reason="stop", tool_calls=None)
        model = SimpleNamespace(invoke=AsyncMock(return_value=response))
        backend = SimpleNamespace(lookup=AsyncMock(return_value=None), store=AsyncMock())
        cache = SemanticResponseCache(backend, enabled=True)
        scope = CacheScope("t", "a", "app", "model", "template", "context", "generation", "embedding")
        for reason, approved in [("stop", True), ("length", True), ("stop", False)]:
            response.finish_reason = reason
            backend.store.reset_mock()
            result = await example.answer_question(
                model,
                cache,
                "question",
                system_prompt="policy",
                scope=scope,
                can_reuse=AsyncMock(return_value=False),
                may_store=lambda _, flag=approved: flag,
            )
            self.assertEqual(result.text, "answer")
            self.assertEqual(backend.store.await_count, int(reason == "stop" and approved))
        model.invoke.assert_called_with(
            [{"role": "system", "content": "policy"}, {"role": "user", "content": "question"}]
        )

        may_store = Mock(return_value=True)
        for text in ("", "   "):
            response.content = text
            response.finish_reason = "stop"
            backend.store.reset_mock()
            await example.answer_question(
                model, cache, "question", system_prompt="policy", scope=scope,
                can_reuse=AsyncMock(return_value=False), may_store=may_store,
            )
            may_store.assert_not_called()
            backend.store.assert_not_awaited()

        response.content = "sensitive"
        response.finish_reason = "stop"
        backend.store.reset_mock()
        with self.assertRaises(TypeError):
            await example.answer_question(
                model, cache, "question", system_prompt="policy", scope=scope,
                can_reuse=AsyncMock(return_value=False), may_store=lambda _: "false",
            )
        backend.store.assert_not_awaited()

        async def _async_may_store(_resp):
            return False

        with self.assertRaises(TypeError):
            await example.answer_question(
                model, cache, "question", system_prompt="policy", scope=scope,
                can_reuse=AsyncMock(return_value=False), may_store=_async_may_store,
            )
        backend.store.assert_not_awaited()

        fake_bool = Mock(spec=bool, wraps=False)
        with self.assertRaises(TypeError):
            await example.answer_question(
                model, cache, "question", system_prompt="policy", scope=scope,
                can_reuse=AsyncMock(return_value=False), may_store=lambda _: fake_bool,
            )
        backend.store.assert_not_awaited()
