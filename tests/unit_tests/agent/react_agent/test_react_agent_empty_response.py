# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""
Regression tests for empty no-tool turns in ReActAgent.

A model turn that has no assistant text and no tool_calls is not a valid
ReAct answer even when reasoning_content is present. After one same-round
retry with an [EMPTY_RESPONSE] notice, it must end with an explicit error
instead of a silent empty ``answer`` (2026-09-11 team stall: reasoning-only
empty turn left the claimed board task IN_PROGRESS until the relay 300s
stall watchdog killed the stream).
"""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from openjiuwen.core.context_engine.base import ContextWindow
from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall, UserMessage
from openjiuwen.core.foundation.llm.schema.message import UsageMetadata

from openjiuwen.core.single_agent.agents.react_agent import (
    EMPTY_RESPONSE_MAX_RETRIES,
    EMPTY_RESPONSE_MSG,
    EMPTY_RESPONSE_NOTICE,
    ReActAgent,
    ReActAgentConfig,
    SOFT_STOP_FALLBACK_STEERING,
    SOFT_STOP_MAX_CONTINUES,
    SOFT_STOP_NEEDS_CONTINUE_KEY,
    SOFT_STOP_RECOVERY_FAILED_MSG,
    log_llm_response,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard

from tests.unit_tests.fixtures.mock_llm import MockLLMModel

EMPTY_RESPONSE_TAG = "[EMPTY_RESPONSE]"
MESSAGE_END = "<|message_end|>"


def _make_agent(max_iterations: int = 5) -> ReActAgent:
    card = AgentCard(
        name="test-empty-turn-agent",
        description="test agent for empty no-tool turns",
    )
    config = ReActAgentConfig(
        model_name="mock-model",
        max_iterations=max_iterations,
    )
    agent = ReActAgent(card=card)
    agent.configure(config)
    return agent


def _mock_context_engine():
    mock_context = MagicMock()
    mock_context.add_messages = AsyncMock()
    mock_context.get_context_window = AsyncMock(return_value=MagicMock(
        get_messages=MagicMock(return_value=[]),
        get_tools=MagicMock(return_value=None),
    ))
    mock_context.session_id = MagicMock(return_value="test-session")

    mock_context_engine = MagicMock()
    mock_context_engine.save_contexts = AsyncMock()
    mock_context_engine.create_context = AsyncMock(return_value=mock_context)
    return mock_context_engine, mock_context


def _mock_session():
    mock_session = MagicMock()
    mock_session.get_state.return_value = None
    mock_session.write_stream = AsyncMock()
    mock_session.get_session_id = MagicMock(return_value="test-session")
    return mock_session


def _list_backed_context():
    """Mock context whose messages live in a real list; window mutators run as in ContextEngine."""
    store = []
    context = MagicMock()

    async def _add(messages, **_kwargs):
        items = messages if isinstance(messages, list) else [messages]
        store.extend(items)
        return items

    def _get(size=None, with_history=True):
        return list(store if size is None else store[-size:])

    def _pop(size=1, with_history=True):
        popped = store[-size:]
        del store[-size:]
        return popped

    async def _window(*_args, window_mutators=None, **_kwargs):
        window = ContextWindow(context_messages=list(store))
        for mutator in window_mutators or []:
            window = await mutator(context, window)
        return window

    context.add_messages = AsyncMock(side_effect=_add)
    context.get_messages = MagicMock(side_effect=_get)
    context.pop_messages = MagicMock(side_effect=_pop)
    context.get_context_window = AsyncMock(side_effect=_window)
    context.session_id = MagicMock(return_value="test-session")
    return context, store


def _usage(output_tokens: int = 100) -> UsageMetadata:
    return UsageMetadata(
        model_name="mock-model",
        input_tokens=100,
        output_tokens=output_tokens,
        total_tokens=100 + output_tokens,
    )


def _reasoning_only_empty() -> AssistantMessage:
    """事故形态：content 空、tool_calls 空、reasoning_content 非空。"""
    return AssistantMessage(
        content="",
        tool_calls=None,
        reasoning_content="long reasoning without any actionable output",
        finish_reason="stop",
        usage_metadata=_usage(output_tokens=10889),
    )


def _reasoning_cut_by_message_end(text: str = "梳理证据：\n1. 合伙协议\n-") -> AssistantMessage:
    """E-1207-0910-aafe shape: reasoning cut mid-list by a leaked end-of-turn token."""
    return AssistantMessage(
        content="",
        tool_calls=None,
        reasoning_content=text + MESSAGE_END,
        finish_reason="stop",
        usage_metadata=_usage(output_tokens=168),
    )


def _fully_empty() -> AssistantMessage:
    return AssistantMessage(
        content="",
        tool_calls=None,
        reasoning_content=None,
        finish_reason="stop",
        usage_metadata=_usage(),
    )


def _text_answer(content: str = "Done") -> AssistantMessage:
    return AssistantMessage(
        content=content,
        finish_reason="stop",
        usage_metadata=_usage(output_tokens=20),
    )


def _length_empty() -> AssistantMessage:
    return AssistantMessage(
        content="",
        finish_reason="length",
        usage_metadata=_usage(output_tokens=4096),
    )


def _tool_call_answer(name: str = "view_task") -> AssistantMessage:
    return AssistantMessage(
        content="",
        tool_calls=[
            ToolCall(
                id="call_1",
                type="function",
                name=name,
                arguments="{}",
            )
        ],
        finish_reason="tool_calls",
        usage_metadata=_usage(output_tokens=30),
    )


class TestEmptyNoToolTurn(unittest.IsolatedAsyncioTestCase):
    def _make_agent_with_mocks(self, max_iterations: int = 5):
        agent = _make_agent(max_iterations=max_iterations)
        context_engine, context = _mock_context_engine()
        agent.context_engine = context_engine
        return agent, context_engine, context

    async def _invoke(self, agent, responses):
        mock_llm = MockLLMModel()
        mock_llm.set_responses(responses)
        session = _mock_session()
        with patch.object(agent, "_get_llm", return_value=mock_llm):
            result = await agent.invoke({"query": "continue"}, session=session)
        return result, mock_llm, session

    async def test_reasoning_only_retries_once_then_succeeds(self):
        """首次 reasoning-only 空帧同轮重试一次；第二次有正文则成功。纠偏提示只进重试请求，不进上下文。"""
        agent = _make_agent()

        result, mock_llm, store = await self._invoke_list_backed(
            agent,
            [_reasoning_only_empty(), _text_answer("recovered")],
        )

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "recovered")
        self.assertEqual(mock_llm.call_count, EMPTY_RESPONSE_MAX_RETRIES + 1)
        self.assertTrue(
            any(EMPTY_RESPONSE_NOTICE in str(m.content or "") for m in mock_llm.call_history[1]),
            "EMPTY_RESPONSE notice required in the retry request",
        )
        self.assertFalse(
            [m for m in store if EMPTY_RESPONSE_TAG in str(m.content or "")],
            "a recovered round must not keep the notice in context",
        )
        self.assertEqual(store[-1].content, "recovered")

    async def test_reasoning_only_exhausts_as_error(self):
        """连续空帧耗尽同轮预算后必须显式 error，不得静默空 answer。"""
        agent, _, context = self._make_agent_with_mocks()

        result, mock_llm, _ = await self._invoke(
            agent,
            [_reasoning_only_empty(), _reasoning_only_empty()],
        )

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["output"], EMPTY_RESPONSE_MSG)
        self.assertEqual(result["finish_reason"], "stop")
        self.assertTrue(result["reasoning_present"])
        self.assertEqual(mock_llm.call_count, EMPTY_RESPONSE_MAX_RETRIES + 1)

        added = [c[0][0] for c in context.add_messages.call_args_list if c[0]]
        assistant_idxs = [
            i for i, msg in enumerate(added) if isinstance(msg, AssistantMessage)
        ]
        notice_idxs = [
            i for i, msg in enumerate(added)
            if isinstance(msg, UserMessage)
            and EMPTY_RESPONSE_TAG in (msg.content or "")
        ]
        self.assertFalse(assistant_idxs, "empty AssistantMessage must not be committed")
        self.assertFalse(notice_idxs, "the notice is per-call only, never committed")

    async def _invoke_list_backed(self, agent, responses):
        context, store = _list_backed_context()
        context_engine = MagicMock()
        context_engine.save_contexts = AsyncMock()
        context_engine.create_context = AsyncMock(return_value=context)
        agent.context_engine = context_engine
        result, mock_llm, _ = await self._invoke(agent, responses)
        return result, mock_llm, store

    async def test_retry_does_not_replay_failed_reasoning(self):
        """重试请求里只有纠偏提示，没有上一次被截断的 reasoning；提示并入末尾用户消息，不产生连续 user。"""
        agent = _make_agent()
        cut = _reasoning_cut_by_message_end()

        result, mock_llm, store = await self._invoke_list_backed(agent, [cut, _text_answer("证据清单")])

        self.assertEqual(result["result_type"], "answer")
        retry_request = mock_llm.call_history[1]
        self.assertFalse(
            [m for m in retry_request if isinstance(m, AssistantMessage)],
            "failed reasoning-only turn must not be replayed on retry",
        )
        self.assertIsInstance(retry_request[-1], UserMessage)
        self.assertTrue(retry_request[-1].content.endswith(EMPTY_RESPONSE_NOTICE))
        self.assertFalse(
            any(
                isinstance(a, UserMessage) and isinstance(b, UserMessage)
                for a, b in zip(retry_request, retry_request[1:])
            ),
            "the notice must not add a second consecutive user message",
        )
        self.assertFalse(any(MESSAGE_END in str(getattr(m, "reasoning_content", "") or "") for m in store))
        self.assertEqual(store[-1].content, "证据清单")

    async def test_exhausted_round_leaves_no_failed_messages(self):
        """耗尽后会话里只留用户问题，后续轮次不会回放失败内容或纠偏提示。"""
        agent = _make_agent()

        result, mock_llm, store = await self._invoke_list_backed(
            agent,
            [_reasoning_cut_by_message_end(), _reasoning_cut_by_message_end("梳理证据：\n")],
        )

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["output"], EMPTY_RESPONSE_MSG)
        self.assertTrue(result["reasoning_present"])
        self.assertEqual(mock_llm.call_count, EMPTY_RESPONSE_MAX_RETRIES + 1)
        self.assertFalse([m for m in store if isinstance(m, AssistantMessage)])
        self.assertFalse(
            [m for m in store if isinstance(m, UserMessage) and EMPTY_RESPONSE_TAG in (m.content or "")],
            "EMPTY_RESPONSE notices must never reach context",
        )
        self.assertTrue(store, "the user's own query stays in context")

    async def test_notice_after_tool_turn_is_its_own_message(self):
        """工具轮之后的空帧：提示作为单独 user 消息只进重试请求，上下文里没有提示。"""
        agent = _make_agent(max_iterations=8)

        async def _fake_execute(ctx, tool_calls, session, context):
            return [{"tool_name": "bash", "tool_result": "ok"}] * len(tool_calls)

        context, store = _list_backed_context()
        context_engine = MagicMock()
        context_engine.save_contexts = AsyncMock()
        context_engine.create_context = AsyncMock(return_value=context)
        agent.context_engine = context_engine
        mock_llm = MockLLMModel()
        mock_llm.set_responses([
            _tool_call_answer("bash"),
            _reasoning_only_empty(),
            _text_answer("done"),
        ])
        with patch.object(agent, "_get_llm", return_value=mock_llm), \
                patch.object(agent, "_execute_tool_call", side_effect=_fake_execute), \
                patch.object(agent, "_after_execute_tool_call_for_hitl", return_value=(None, None)), \
                patch.object(agent, "_after_execute_tool_call", return_value=None):
            result = await agent.invoke({"query": "work"}, session=_mock_session())

        self.assertEqual(result["output"], "done")
        retry_request = mock_llm.call_history[2]
        self.assertIsInstance(retry_request[-1], UserMessage)
        self.assertEqual(retry_request[-1].content, EMPTY_RESPONSE_NOTICE)
        self.assertFalse([m for m in store if EMPTY_RESPONSE_TAG in str(m.content or "")])

    async def test_empty_on_hard_limit_iteration_keeps_empty_response_error(self):
        """max_iterations_hard_limit 小于 max_iterations 时，最后一轮空帧仍报空响应，不漂成 max-iterations。"""
        agent = ReActAgent(card=AgentCard(name="hard-limit", description="hard limit"))
        agent.configure(ReActAgentConfig(model_name="mock-model", max_iterations=5, max_iterations_hard_limit=1))
        context_engine, _ = _mock_context_engine()
        agent.context_engine = context_engine

        result, mock_llm, _ = await self._invoke(agent, [_reasoning_only_empty(), _text_answer("never")])

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["output"], EMPTY_RESPONSE_MSG)
        self.assertEqual(mock_llm.call_count, 1)

    async def test_control_token_stripped_before_truncation_notice(self):
        """截断重试分支看到的已是去掉控制符的消息（流事件和截断提示都不带控制符）。"""
        agent, _, _ = self._make_agent_with_mocks(max_iterations=3)
        cut = AssistantMessage(
            content="部分正文" + MESSAGE_END,
            finish_reason="length",
            usage_metadata=_usage(output_tokens=4096),
        )

        result, _, session = await self._invoke(agent, [cut, _text_answer("continued")])

        self.assertEqual(result["output"], "continued")
        payloads = [
            c[0][0].payload
            for c in session.write_stream.call_args_list
            if getattr(c[0][0], "type", None) == "truncation_retry"
        ]
        self.assertTrue(payloads)
        self.assertFalse([p for p in payloads if MESSAGE_END in str(p.get("truncated_content", ""))])

    async def test_soft_stop_partial_is_still_committed(self):
        """soft-stop 续跑依赖已提交的部分 reasoning，行为不变。"""
        agent, _, context = self._make_agent_with_mocks(max_iterations=5)
        calls = {"n": 0}

        async def _fake_call_model(ctx, _context, _tools):
            calls["n"] += 1
            if calls["n"] == 1:
                ctx.extra[SOFT_STOP_NEEDS_CONTINUE_KEY] = True
                return _reasoning_only_empty()
            return _text_answer("ok")

        with patch.object(agent, "_call_model", side_effect=_fake_call_model):
            await agent.invoke({"query": "work"}, session=_mock_session())

        added = [c[0][0] for c in context.add_messages.call_args_list if c[0]]
        partials = [m for m in added if isinstance(m, AssistantMessage) and not (m.content or "")]
        self.assertTrue(partials, "soft-stop partial must stay in context for the continue step")

    async def test_control_token_stripped_before_commit(self):
        """非流式路径或跨 chunk 的控制符在入上下文前被去掉，正文照常提交。"""
        agent = _make_agent()
        answer = AssistantMessage(
            content="清单如下" + MESSAGE_END,
            reasoning_content="先列主张" + MESSAGE_END,
            finish_reason="stop",
            usage_metadata=_usage(),
        )

        result, _, store = await self._invoke_list_backed(agent, [answer])

        self.assertEqual(result["output"], "清单如下")
        committed = store[-1]
        self.assertIsInstance(committed, AssistantMessage)
        self.assertEqual(committed.content, "清单如下")
        self.assertEqual(committed.reasoning_content, "先列主张")

    async def test_token_only_content_counts_as_empty(self):
        """正文只有控制符时等同空回复，走空响应重试。"""
        agent = _make_agent()
        token_only = AssistantMessage(content=MESSAGE_END, finish_reason="stop", usage_metadata=_usage())

        result, mock_llm, _ = await self._invoke_list_backed(agent, [token_only, _text_answer("ok")])

        self.assertEqual(result["output"], "ok")
        self.assertEqual(mock_llm.call_count, 2)

    async def test_symbol_only_content_is_a_valid_answer(self):
        """emoji / 数学符号等符号字符属于有效终答，不得按空响应重试。"""
        agent = _make_agent()
        symbol_only = AssistantMessage(
            content="👍",
            finish_reason="stop",
            usage_metadata=_usage(output_tokens=3),
        )

        result, mock_llm, _ = await self._invoke_list_backed(
            agent, [symbol_only, _text_answer("unexpected retry")]
        )

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "👍")
        self.assertEqual(mock_llm.call_count, 1)

    async def test_punctuation_only_content_counts_as_empty(self):
        """正文只有标点等同空回复，走空响应重试而非直接 answer。"""
        agent = _make_agent()
        punctuation_only = AssistantMessage(
            content=":\n",
            finish_reason="stop",
            reasoning_content="",
            usage_metadata=_usage(output_tokens=1370),
        )

        result, mock_llm, store = await self._invoke_list_backed(
            agent, [punctuation_only, _text_answer("20 个随机名字已生成")]
        )

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "20 个随机名字已生成")
        self.assertEqual(mock_llm.call_count, 2)
        self.assertTrue(
            any(EMPTY_RESPONSE_NOTICE in str(m.content or "") for m in mock_llm.call_history[1]),
            "punctuation-only 终答必须触发 EMPTY_RESPONSE 纠偏",
        )
        self.assertFalse(
            [m for m in store if isinstance(m, AssistantMessage) and (m.content or "").strip() == ":"]
        )

    async def test_punctuation_only_content_exhausts_as_error(self):
        """连续纯标点终答耗尽重试后必须显式 error，不得静默判成功。"""
        agent, _, _ = self._make_agent_with_mocks(max_iterations=5)
        punctuation_only = AssistantMessage(
            content="：",
            finish_reason="stop",
            usage_metadata=_usage(output_tokens=1370),
        )

        result, mock_llm, _ = await self._invoke(
            agent, [punctuation_only, punctuation_only]
        )

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["output"], EMPTY_RESPONSE_MSG)
        self.assertEqual(mock_llm.call_count, EMPTY_RESPONSE_MAX_RETRIES + 1)

    async def test_empty_on_last_iteration_keeps_empty_response_error(self):
        """最后一格 iteration 空帧不得 continue 漂成 max-iterations。

        continue 在无下一轮时会落入 for-else，误报
        ``Max iterations reached without completion``，并丢失
        finish_reason / reasoning_present；此处必须仍走 OA.05000090。
        """
        agent, _, _ = self._make_agent_with_mocks(max_iterations=1)

        result, mock_llm, _ = await self._invoke(agent, [_reasoning_only_empty()])

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["output"], EMPTY_RESPONSE_MSG)
        self.assertEqual(result["finish_reason"], "stop")
        self.assertTrue(result["reasoning_present"])
        self.assertEqual(mock_llm.call_count, 1)
        self.assertNotEqual(
            result["output"],
            "Max iterations reached without completion",
        )

    async def test_fully_empty_turn_is_error(self):
        """content 与 reasoning 均空：耗尽同轮重试后仍为 error。"""
        agent, _, _ = self._make_agent_with_mocks()

        result, mock_llm, _ = await self._invoke(
            agent,
            [_fully_empty(), _fully_empty()],
        )

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["output"], EMPTY_RESPONSE_MSG)
        self.assertFalse(result["reasoning_present"])
        self.assertEqual(mock_llm.call_count, EMPTY_RESPONSE_MAX_RETRIES + 1)

    async def test_whitespace_only_content_is_error(self):
        """纯空白正文等价于空正文；耗尽同轮重试后 error。"""
        blank = AssistantMessage(
            content="   \n\t",
            finish_reason="stop",
            reasoning_content="thinking",
            usage_metadata=_usage(),
        )
        agent, _, _ = self._make_agent_with_mocks()

        result, mock_llm, _ = await self._invoke(agent, [blank, blank])

        self.assertEqual(result["result_type"], "error")
        self.assertTrue(result["reasoning_present"])
        self.assertEqual(mock_llm.call_count, EMPTY_RESPONSE_MAX_RETRIES + 1)

    async def test_normal_text_answer_unaffected(self):
        agent, _, _ = self._make_agent_with_mocks()

        result, mock_llm, _ = await self._invoke(agent, [_text_answer("hello")])

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "hello")
        self.assertNotIn("reasoning_present", result)
        self.assertEqual(mock_llm.call_count, 1)

    async def test_empty_content_with_tool_calls_is_not_error(self):
        """有 tool_calls 时 content 为空是正常 ReAct 步骤，不得判为空回复错误。"""
        agent, _, _ = self._make_agent_with_mocks(max_iterations=3)

        async def _fake_execute(ctx, tool_calls, session, context):
            return [{"tool_name": "view_task", "tool_result": "ok"}] * len(tool_calls)

        mock_llm = MockLLMModel()
        mock_llm.set_responses([_tool_call_answer(), _text_answer("listed")])
        session = _mock_session()

        with patch.object(agent, "_get_llm", return_value=mock_llm), \
                patch.object(agent, "_execute_tool_call", side_effect=_fake_execute), \
                patch.object(agent, "_after_execute_tool_call_for_hitl",
                             return_value=(None, None)), \
                patch.object(agent, "_after_execute_tool_call", return_value=None):
            result = await agent.invoke({"query": "work"}, session=session)

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "listed")
        self.assertNotEqual(result["output"], EMPTY_RESPONSE_MSG)

    async def test_exhausted_iterations_report_finish_reason(self):
        agent, _, _ = self._make_agent_with_mocks(max_iterations=1)

        async def _fake_execute(ctx, tool_calls, session, context):
            return [{"tool_name": "view_task", "tool_result": "ok"}] * len(tool_calls)

        mock_llm = MockLLMModel()
        mock_llm.set_responses([_tool_call_answer()])
        session = _mock_session()

        with patch.object(agent, "_get_llm", return_value=mock_llm), \
                patch.object(agent, "_execute_tool_call", side_effect=_fake_execute), \
                patch.object(agent, "_after_execute_tool_call_for_hitl",
                             return_value=(None, None)), \
                patch.object(agent, "_after_execute_tool_call", return_value=None):
            result = await agent.invoke({"query": "work"}, session=session)

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["finish_reason"], "max_iterations")

    async def test_length_turn_uses_truncation_retry_not_empty_error(self):
        """finish_reason=length 必须走截断续跑，不被空回复判定吞掉。"""
        agent, _, _ = self._make_agent_with_mocks(max_iterations=3)

        result, mock_llm, session = await self._invoke(
            agent,
            [_length_empty(), _text_answer("continued after retry")],
        )

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "continued after retry")
        self.assertEqual(mock_llm.call_count, 2)
        truncation_schemas = [
            c[0][0]
            for c in session.write_stream.call_args_list
            if getattr(c[0][0], "type", None) == "truncation_retry"
        ]
        self.assertTrue(truncation_schemas)

    async def test_soft_stop_empty_continues_once_then_succeeds(self):
        """RAS-style soft-stop empty partial: continue once, then accept answer."""
        agent, _, context = self._make_agent_with_mocks(max_iterations=5)
        calls = {"n": 0}

        async def _fake_call_model(ctx, _context, _tools):
            calls["n"] += 1
            if calls["n"] == 1:
                ctx.extra[SOFT_STOP_NEEDS_CONTINUE_KEY] = True
                return _reasoning_only_empty()
            return _text_answer("recovered after soft-stop")

        session = _mock_session()
        with patch.object(agent, "_call_model", side_effect=_fake_call_model):
            result = await agent.invoke({"query": "work"}, session=session)

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "recovered after soft-stop")
        self.assertEqual(calls["n"], 2)
        # Fallback steering injected when queue has no pending messages.
        added = [c[0][0] for c in context.add_messages.call_args_list if c[0]]
        steering = [
            m for m in added
            if isinstance(m, UserMessage)
            and "[STEERING]" in (m.content or "")
            and SOFT_STOP_FALLBACK_STEERING[:40] in (m.content or "")
        ]
        self.assertTrue(steering, "fallback steering required when queue empty")

    async def test_soft_stop_empty_exhausts_as_explicit_error(self):
        """Second soft-stop empty after N=1 continue must hard-fail (no silent success)."""
        agent, _, _ = self._make_agent_with_mocks(max_iterations=5)
        calls = {"n": 0}

        async def _fake_call_model(ctx, _context, _tools):
            calls["n"] += 1
            ctx.extra[SOFT_STOP_NEEDS_CONTINUE_KEY] = True
            return _reasoning_only_empty()

        session = _mock_session()
        with patch.object(agent, "_call_model", side_effect=_fake_call_model):
            result = await agent.invoke({"query": "work"}, session=session)

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["output"], SOFT_STOP_RECOVERY_FAILED_MSG)
        self.assertTrue(result.get("soft_stop_recovery_exhausted"))
        self.assertNotEqual(result["output"], EMPTY_RESPONSE_MSG)
        # initial empty + one continue empty → stop (N=SOFT_STOP_MAX_CONTINUES)
        self.assertEqual(calls["n"], SOFT_STOP_MAX_CONTINUES + 1)

    async def test_soft_stop_exhausted_output_includes_last_assistant_content(self):
        """耗尽收尾保留最后一段已生成的 assistant 正文，而不是只有裸文案。"""
        agent = _make_agent(max_iterations=5)
        context, store = _list_backed_context()
        context_engine = MagicMock()
        context_engine.save_contexts = AsyncMock()
        context_engine.create_context = AsyncMock(return_value=context)
        agent.context_engine = context_engine
        store.append(AssistantMessage(
            content="第一题：A；第二题：C；第三题：无法识别",
            finish_reason="stop",
            usage_metadata=_usage(),
        ))

        async def _fake_call_model(ctx, _context, _tools):
            ctx.extra[SOFT_STOP_NEEDS_CONTINUE_KEY] = True
            return _reasoning_only_empty()

        session = _mock_session()
        with patch.object(agent, "_call_model", side_effect=_fake_call_model):
            result = await agent.invoke({"query": "work"}, session=session)

        self.assertEqual(result["result_type"], "error")
        self.assertIn(SOFT_STOP_RECOVERY_FAILED_MSG, result["output"])
        self.assertIn("最近输出：", result["output"])
        self.assertIn("第一题：A", result["output"])

    async def test_soft_stop_uses_pending_steering_without_duplicate_fallback(self):
        """When steering is already queued, continue without injecting fallback text."""
        agent, _, context = self._make_agent_with_mocks(max_iterations=5)
        calls = {"n": 0}

        async def _fake_call_model(ctx, _context, _tools):
            calls["n"] += 1
            if calls["n"] == 1:
                ctx.extra[SOFT_STOP_NEEDS_CONTINUE_KEY] = True
                ctx.bind_steering_queue(__import__("asyncio").Queue())
                ctx.push_steering("already-queued recovery steer")
                return _reasoning_only_empty()
            return _text_answer("ok")

        session = _mock_session()
        with patch.object(agent, "_call_model", side_effect=_fake_call_model):
            result = await agent.invoke({"query": "work"}, session=session)

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(calls["n"], 2)
        added = [c[0][0] for c in context.add_messages.call_args_list if c[0]]
        fallback = [
            m for m in added
            if isinstance(m, UserMessage)
            and SOFT_STOP_FALLBACK_STEERING[:40] in (m.content or "")
        ]
        self.assertFalse(fallback, "must not duplicate fallback when queue has steering")

    async def _invoke_with_tools(self, agent, responses):
        async def _fake_execute(ctx, tool_calls, session, context):
            return [{"tool_name": "bash", "tool_result": "ok"}] * len(tool_calls)

        mock_llm = MockLLMModel()
        mock_llm.set_responses(responses)
        session = _mock_session()
        with patch.object(agent, "_get_llm", return_value=mock_llm), \
                patch.object(agent, "_execute_tool_call", side_effect=_fake_execute), \
                patch.object(agent, "_after_execute_tool_call_for_hitl",
                             return_value=(None, None)), \
                patch.object(agent, "_after_execute_tool_call", return_value=None):
            result = await agent.invoke({"query": "work"}, session=session)
        return result, mock_llm

    async def test_tool_turn_resets_empty_retry_budget(self):
        agent, _, _ = self._make_agent_with_mocks(max_iterations=8)

        result, mock_llm = await self._invoke_with_tools(
            agent,
            [
                _reasoning_only_empty(),
                _tool_call_answer("bash"),
                _reasoning_only_empty(),
                _text_answer("recovered again"),
            ],
        )

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "recovered again")
        self.assertEqual(mock_llm.call_count, 4)

    async def test_tool_turn_resets_soft_stop_budget(self):
        """工具轮成功交付后，软停续跑预算重置；长任务里隔一段再软停仍可续一次。"""
        agent, _, _ = self._make_agent_with_mocks(max_iterations=8)
        calls = {"n": 0}

        async def _fake_execute(ctx, tool_calls, session, context):
            return [{"tool_name": "bash", "tool_result": "ok"}] * len(tool_calls)

        async def _fake_call_model(ctx, _context, _tools):
            calls["n"] += 1
            if calls["n"] in (1, 3):
                ctx.extra[SOFT_STOP_NEEDS_CONTINUE_KEY] = True
                return _reasoning_only_empty()
            if calls["n"] == 2:
                return _tool_call_answer("bash")
            return _text_answer("recovered after both soft-stops")

        session = _mock_session()
        with patch.object(agent, "_call_model", side_effect=_fake_call_model), \
                patch.object(agent, "_execute_tool_call", side_effect=_fake_execute), \
                patch.object(agent, "_after_execute_tool_call_for_hitl",
                             return_value=(None, None)), \
                patch.object(agent, "_after_execute_tool_call", return_value=None):
            result = await agent.invoke({"query": "work"}, session=session)

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "recovered after both soft-stops")
        self.assertEqual(calls["n"], 4)

    async def test_consecutive_empties_after_tool_turn_still_bounded(self):
        agent, _, _ = self._make_agent_with_mocks(max_iterations=8)

        result, mock_llm = await self._invoke_with_tools(
            agent,
            [
                _tool_call_answer("bash"),
                _reasoning_only_empty(),
                _reasoning_only_empty(),
            ],
        )

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["output"], EMPTY_RESPONSE_MSG)
        self.assertTrue(result["reasoning_present"])
        self.assertEqual(mock_llm.call_count, 1 + EMPTY_RESPONSE_MAX_RETRIES + 1)

    async def test_empty_retry_budget_independent_of_soft_stop(self):
        """普通空响应重试预算与 soft-stop 续跑互相独立。"""
        agent, _, _ = self._make_agent_with_mocks(max_iterations=8)
        calls = {"n": 0}

        async def _fake_call_model(ctx, _context, _tools):
            calls["n"] += 1
            # 1st: soft-stop empty → soft-stop continue
            # 2nd: ordinary empty → EMPTY_RESPONSE retry
            # 3rd: text answer
            if calls["n"] == 1:
                ctx.extra[SOFT_STOP_NEEDS_CONTINUE_KEY] = True
                return _reasoning_only_empty()
            if calls["n"] == 2:
                return _reasoning_only_empty()
            return _text_answer("ok after both budgets")

        session = _mock_session()
        with patch.object(agent, "_call_model", side_effect=_fake_call_model):
            result = await agent.invoke({"query": "work"}, session=session)

        self.assertEqual(result["result_type"], "answer")
        self.assertEqual(result["output"], "ok after both budgets")
        self.assertEqual(calls["n"], 3)

    async def test_empty_response_sets_code_and_forwards_in_stream(self):
        """普通空响应（如 finish_reason=stop）在 invoke 与 stream 结果中均带 code=model_empty_response。"""
        agent, _, _ = self._make_agent_with_mocks(max_iterations=3)

        result, _, _ = await self._invoke(
            agent,
            [_reasoning_only_empty(), _reasoning_only_empty()],
        )

        self.assertEqual(result["result_type"], "error")
        self.assertEqual(result["code"], "model_empty_response")

        stream_session = _mock_session()
        await agent._write_invoke_result_to_stream(result, stream_session)  # pylint: disable=protected-access
        written = [
            c[0][0]
            for c in stream_session.write_stream.call_args_list
            if getattr(c[0][0], "type", None) == "answer"
        ]
        self.assertTrue(written)
        self.assertEqual(written[-1].payload.get("code"), "model_empty_response")

    async def test_empty_response_moderation_finish_reason_omits_model_empty_code(self):
        """sensitive / content_filter 审核拦截不写入 model_empty_response，避免覆盖审核码。"""
        for reason in ("sensitive", "content_filter"):
            agent, _, _ = self._make_agent_with_mocks(max_iterations=3)
            blocked = AssistantMessage(
                content="",
                finish_reason=reason,
                reasoning_content="",
                usage_metadata=_usage(),
            )
            result, _, _ = await self._invoke(agent, [blocked, blocked])

            self.assertEqual(result["result_type"], "error")
            self.assertEqual(result["finish_reason"], reason)
            self.assertNotIn("code", result)

            stream_session = _mock_session()
            await agent._write_invoke_result_to_stream(result, stream_session)  # pylint: disable=protected-access
            written = [
                c[0][0]
                for c in stream_session.write_stream.call_args_list
                if getattr(c[0][0], "type", None) == "answer"
            ]
            self.assertTrue(written)
            self.assertNotIn("code", written[-1].payload)
            self.assertEqual(written[-1].payload.get("finish_reason"), reason)

    async def test_empty_response_logs_include_finish_reason(self):
        """log_llm_response（敏感/非敏感）与同轮重试日志均记录 finish_reason。"""
        msg = _reasoning_only_empty()
        fake_log = MagicMock()
        with patch(
            "openjiuwen.core.single_agent.agents.react_agent.UserConfig.is_sensitive",
            return_value=True,
        ):
            log_llm_response(fake_log, msg)
        with patch(
            "openjiuwen.core.single_agent.agents.react_agent.UserConfig.is_sensitive",
            return_value=False,
        ):
            log_llm_response(fake_log, msg)

        logged_lines = [call.args[0] for call in fake_log.info.call_args_list]
        self.assertEqual(len(logged_lines), 2)
        for line in logged_lines:
            self.assertIn("finish_reason=stop", line)

        agent, _, _ = self._make_agent_with_mocks(max_iterations=3)
        with patch("openjiuwen.core.single_agent.agents.react_agent.logger") as mock_logger:
            await self._invoke(agent, [_reasoning_only_empty(), _text_answer("ok")])

        retry_infos = [
            call.args[0] % call.args[1:]
            for call in mock_logger.info.call_args_list
            if call.args and "same-round retry=" in str(call.args[0])
        ]
        self.assertTrue(retry_infos)
        self.assertTrue(any("finish_reason=stop" in line for line in retry_infos))


if __name__ == "__main__":
    unittest.main()
