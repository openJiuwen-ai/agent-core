"""Task-wide model accounting shared by async callers and evaluation workers."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Event
from types import MethodType
from uuid import uuid4

from filelock import FileLock

from openjiuwen.core.foundation.llm import Model
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import write_json

_STAGE: ContextVar[str | None] = ContextVar("ppt_analysis_attempt", default=None)
_CURRENT: ContextVar[Budget | None] = ContextVar("ppt_budget", default=None)
_STOP_EVENT: ContextVar[Event | None] = ContextVar("ppt_stop_event", default=None)


class BudgetExceeded(RuntimeError):
    """No further model or skill work may start for this task."""


class Budget:
    def __init__(self, directory: str | Path):
        self.directory = Path(directory).resolve()

    @contextmanager
    def _data(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.directory / "ledger.lock")):
            path = self.directory / "ledger.json"
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            yield data
            write_json(path, data)

    def initialize(self, max_tokens: int | None, max_runtime_seconds: float, *, analyze=False) -> None:
        """Keep the legacy argument compatible; tokens are accounting only."""
        with self._data() as data:
            if not data:
                data.update(
                    max_tokens=None,
                    used_tokens=0,
                    max_runtime_seconds=max_runtime_seconds,
                    used_runtime_seconds=0,
                    active_since=None,
                    halted=False,
                    complete=True,
                    calls={},
                )
                if analyze:
                    data["analysis_attempts"] = {}
            # Also remove caps persisted by earlier task versions.
            data["max_tokens"] = None

    def snapshot(self) -> dict:
        with self._data() as data:
            result = {key: value for key, value in data.items() if key not in {"calls", "analysis_attempts"}}
            if data.get("active_since") is not None:
                result["used_runtime_seconds"] += max(0, time.time() - data["active_since"])
            return result

    def start(self) -> None:
        with self._data() as data:
            # A persisted active segment includes time lost to a crashed process.
            if data["active_since"] is not None:
                data["used_runtime_seconds"] += max(0, time.time() - data["active_since"])
            data["active_since"] = time.time()
            data["halted"] = False

    def pause(self) -> None:
        with self._data() as data:
            if data["active_since"] is not None:
                data["used_runtime_seconds"] += max(0, time.time() - data["active_since"])
                data["active_since"] = None
            data["halted"] = True

    def check(self) -> None:
        if (self.directory.parent / "cancel.json").exists():
            raise BudgetExceeded("用户终止")
        data = self.snapshot()
        if data.get("halted"):
            raise BudgetExceeded("任务当前未运行")
        if data["used_runtime_seconds"] >= data["max_runtime_seconds"]:
            raise BudgetExceeded("执行时间预算耗尽")

    def begin(self) -> str:
        self.check()
        call_id = uuid4().hex
        with self._data() as data:
            stage = _STAGE.get()
            record = {"status": "pending"}
            if stage is not None and stage in data.get("analysis_attempts", {}):
                record["attempt_id"] = stage
            data["calls"][call_id] = record
        return call_id

    def finish(self, call_id: str, usage) -> None:
        def get(name):
            return usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)

        total = None
        if usage is not None:
            total = get("total_tokens")
            if total is None:
                incoming = get("input_tokens")
                outgoing = get("output_tokens")
                if incoming is None:
                    incoming, outgoing = get("prompt_tokens"), get("completion_tokens")
                if incoming is not None and outgoing is not None:
                    total = incoming + outgoing
        with self._data() as data:
            if data["calls"].get(call_id, {}).get("status") == "done":
                return
            record = {**data["calls"].get(call_id, {}), "status": "done", "tokens": total}
            data["calls"][call_id] = record
            if total is None or not isinstance(total, int) or total < 0:
                data["complete"] = False
            else:
                data["used_tokens"] += max(0, int(total))
            write_json(self.directory / "calls" / f"{call_id}.json", record)

    def checkpoint_runtime(self) -> None:
        """Persist active time so restart never charges the offline interval."""
        with self._data() as data:
            if data["active_since"] is not None:
                now = time.time()
                data["used_runtime_seconds"] += max(0, now - data["active_since"])
                data["active_since"] = now

    def recover(self, *, discard_uncheckpointed_time: bool = False) -> None:
        with self._data() as data:
            if discard_uncheckpointed_time:
                data["active_since"] = None
            if any(call["status"] == "pending" for call in data["calls"].values()):
                data["complete"] = False


def current_budget() -> Budget | None:
    return _CURRENT.get()


def current_stop_event() -> Event | None:
    return _STOP_EVENT.get()


@contextmanager
def budget_scope(directory, *, attempt_id=None, stop_event: Event | None = None):
    stage_token = _STAGE.set(attempt_id)
    token = _CURRENT.set(Budget(directory) if directory else None)
    stop_token = _STOP_EVENT.set(stop_event)
    try:
        yield _CURRENT.get()
    finally:
        _STOP_EVENT.reset(stop_token)
        _CURRENT.reset(token)
        _STAGE.reset(stage_token)


def current_attempt_id() -> str | None:
    return _STAGE.get()


@contextmanager
def analysis_stage(kind, *, iteration=None, artifact_id=None):
    budget = current_budget()
    result = {}
    if budget is None:
        yield result
        return
    parent = _STAGE.get()
    attempt = uuid4().hex
    with budget._data() as data:
        attempts = data.get("analysis_attempts")
        enabled = attempts is not None and (
            kind != "evaluation_preparation" or attempts.get(parent, {}).get("kind") == "evaluate"
        )
        if enabled:
            attempts[attempt] = {
                "kind": kind, "iteration": iteration, "artifact_id": artifact_id, "parent_id": parent,
                "status": "interrupted",
            }
    if not enabled:
        yield result
        return
    marker = _STAGE.set(attempt)
    started = time.monotonic()
    status = "completed"
    try:
        yield result
    except asyncio.CancelledError:
        status = "interrupted"
        raise
    except BaseException:
        status = "failed"
        raise
    finally:
        elapsed = time.monotonic() - started
        _STAGE.reset(marker)
        with budget._data() as data:
            data["analysis_attempts"][attempt].update(
                started=started, elapsed_seconds=elapsed, status=status, **result,
            )


def budget_model(model):
    """Wrap the selected model so inherited subagent calls share accounting."""
    budget = current_budget()
    if budget is None or model is None:
        return model
    if isinstance(model, BudgetModel):
        return model.with_budget(budget)
    return BudgetModel(model, budget)


class BudgetModel(Model):
    """Delegate Model behavior while accounting each invoke/stream response."""

    def __init__(self, wrapped, budget):
        # The wrapped model already owns the client and registered callbacks.
        # pylint: disable=super-init-not-called
        self._wrapped = wrapped
        self._budget = budget

    def with_budget(self, budget):
        if self._budget.directory == budget.directory:
            return self
        return BudgetModel(self._wrapped, budget)

    def __getattr__(self, name):
        return getattr(self._wrapped, name)

    async def invoke(self, *args, **kwargs):
        call_id = self._budget.begin()
        usage = None
        try:
            response = await self._wrapped.invoke(*args, **kwargs)
            usage = getattr(response, "usage_metadata", None)
            return response
        finally:
            self._budget.finish(call_id, usage)

    async def stream(self, *args, **kwargs):
        call_id = self._budget.begin()
        usage = None
        try:
            async for chunk in self._wrapped.stream(*args, **kwargs):
                if getattr(chunk, "usage_metadata", None) is not None:
                    usage = chunk.usage_metadata
                yield chunk
        finally:
            self._budget.finish(call_id, usage)


def budget_vision_tools(config, language="cn"):
    """Use the existing vision tool cards with a task-accounted transport."""
    import asyncio

    from openai import OpenAI

    from openjiuwen.harness.tools.multimodal import vision
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.model_client import call_llm

    tools = vision.create_vision_tools(language=language, vision_model_config=config)

    async def invoke(tool, inputs, **kwargs):
        image = await vision.build_image_content(inputs.get("image_path_or_url"), tool.operation)
        client = OpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=120,
            max_retries=0,
            default_headers=vision.resolve_vision_headers(config.default_headers),
        )

        async def ask(prompt):
            content = [{"type": "text", "text": prompt}, image]
            text, _, _, _ = await asyncio.to_thread(call_llm, client, config.model, "Inspect the image.", content)
            return text

        try:
            if isinstance(tool, vision.ImageOCRTool):
                text = await ask(inputs.get("prompt") or vision.DEFAULT_OCR_PROMPT)
                return vision.ToolOutput(success=True, data={"text": text, "model": config.model})
            ocr = (
                await ask(inputs.get("ocr_prompt") or vision.DEFAULT_OCR_PROMPT)
                if inputs.get("include_ocr", True)
                else ""
            )
            question = inputs.get("question") or "Describe the image."
            prompt = vision.DEFAULT_VQA_PROMPT_TEMPLATE.format(ocr_text=ocr or "No OCR used", question=question)
            answer = await ask(prompt)
            return vision.ToolOutput(success=True, data={"answer": answer, "ocr_text": ocr, "model": config.model})
        finally:
            client.close()

    for tool in tools:
        setattr(tool, "invoke", MethodType(invoke, tool))
    return tools
