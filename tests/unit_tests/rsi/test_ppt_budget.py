"""Accounting invariants across callers, retries and worker processes."""

import asyncio
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import Budget, BudgetExceeded, budget_model, budget_scope
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.model_client import call_llm


def ledger(tmp_path, maximum=100):
    budget = Budget(tmp_path / "budget")
    budget.initialize(maximum, 1800)
    return budget


def test_tokens_are_counted_without_limit_and_deduplicated(tmp_path):
    budget = ledger(tmp_path, 10)
    call = budget.begin()
    budget.finish(call, {"input_tokens": 8, "output_tokens": 4})
    budget.finish(call, {"total_tokens": 200})
    assert budget.snapshot()["used_tokens"] == 12
    budget.finish(budget.begin(), {"total_tokens": 200000})
    assert budget.snapshot()["used_tokens"] == 200012
    assert budget.snapshot()["max_tokens"] is None
    budget.check()


def test_interrupted_calls_mark_statistics_incomplete_without_stopping(tmp_path):
    budget = ledger(tmp_path)
    budget.begin()
    budget.recover()
    assert not budget.snapshot()["complete"]
    budget.check()


def test_shared_parallel_accounting(tmp_path):
    budget = ledger(tmp_path, 10000)

    def account(_):
        worker = Budget(budget.directory)
        call = worker.begin()
        worker.finish(call, {"total_tokens": 3})

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(account, range(20)))
    assert budget.snapshot()["used_tokens"] == 60


def test_waiting_time_is_excluded(monkeypatch, tmp_path):
    now = [100.0]
    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.budget.time.time", lambda: now[0])
    budget = ledger(tmp_path)
    budget.start()
    now[0] += 10
    budget.pause()
    now[0] += 180
    budget.start()
    now[0] += 5
    budget.pause()
    assert budget.snapshot()["used_runtime_seconds"] == 15


def test_execution_time_limit(monkeypatch, tmp_path):
    now = [100.0]
    monkeypatch.setattr("openjiuwen.rsi.artifact_rsi.ppt_opt.budget.time.time", lambda: now[0])
    budget = ledger(tmp_path)
    budget.start()
    now[0] += 1800
    with pytest.raises(BudgetExceeded, match="执行时间"):
        budget.begin()


def test_synchronous_transport_accounts_even_empty_response(tmp_path):
    budget = ledger(tmp_path)
    response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2), choices=[])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: response)))
    with budget_scope(budget.directory):
        with pytest.raises(Exception, match="no review content"):
            call_llm(client, "mock", "system", "content")
    assert budget.snapshot()["used_tokens"] == 5


def test_model_invoke_and_stream_accounting(tmp_path):
    budget = ledger(tmp_path)

    class MockModel:
        async def invoke(self, *args, **kwargs):
            return SimpleNamespace(usage_metadata={"total_tokens": 7})

        async def stream(self, *args, **kwargs):
            yield SimpleNamespace(usage_metadata=None)
            yield SimpleNamespace(usage_metadata={"total_tokens": 11})

    async def run():
        with budget_scope(budget.directory):
            model = budget_model(MockModel())
            await model.invoke("hello")
            async for _ in model.stream("hello"):
                pass

    asyncio.run(run())
    assert budget.snapshot()["used_tokens"] == 18


def test_missing_usage_does_not_stop_next_call(tmp_path):
    budget = ledger(tmp_path)
    budget.finish(budget.begin(), None)
    budget.finish(budget.begin(), {"total_tokens": 15})
    assert not budget.snapshot()["complete"]
    assert budget.snapshot()["used_tokens"] == 15


def test_old_ledger_cap_is_removed_without_losing_usage(tmp_path):
    import json

    from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import write_json

    budget = ledger(tmp_path)
    budget.finish(budget.begin(), {"total_tokens": 101})
    path = budget.directory / "ledger.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["max_tokens"] = 10
    write_json(path, data)
    budget.initialize(10, 1800)
    assert budget.snapshot()["max_tokens"] is None
    assert budget.snapshot()["used_tokens"] == 101
    budget.check()


def test_worker_process_uses_same_ledger(tmp_path):
    budget = ledger(tmp_path)
    script = (
        "import sys; from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import Budget; "
        "b=Budget(sys.argv[1]); b.finish(b.begin(), {'total_tokens': 13})"
    )
    subprocess.run([sys.executable, "-c", script, str(budget.directory)], check=True, timeout=30)
    assert budget.snapshot()["used_tokens"] == 13


def test_vision_tools_share_budget(monkeypatch, tmp_path):
    from openjiuwen.harness.schema.config import VisionModelConfig
    from openjiuwen.harness.tools.multimodal import vision
    from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import budget_vision_tools

    budget = ledger(tmp_path)
    response = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
        choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))],
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: response)), close=lambda: None
    )
    monkeypatch.setattr("openai.OpenAI", lambda **kwargs: client)

    async def image(*args):
        return {"type": "image_url", "image_url": {"url": "data:image/png;base64,mock"}}

    monkeypatch.setattr(vision, "_build_image_content", image)

    async def run():
        config = VisionModelConfig(api_key="mock-api-key", base_url="https://mock.invalid/v1", model="mock")
        with budget_scope(budget.directory):
            ocr, question = budget_vision_tools(config)
            result = await ocr.invoke({"image_path_or_url": "fixture.png"})
            assert result.success
            result = await question.invoke({"image_path_or_url": "fixture.png", "question": "What?"})
            assert result.success

    asyncio.run(run())
    assert budget.snapshot()["used_tokens"] == 15
