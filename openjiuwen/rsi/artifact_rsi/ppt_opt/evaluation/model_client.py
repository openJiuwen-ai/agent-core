"""Small OpenAI-compatible transport for synchronous evaluation workers."""

import time

from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import current_budget
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.runtime import request_slot
from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import log_event


def get_client(api="openai"):
    """Use OPENAI_API_KEY and optional OPENAI_BASE_URL, without CLI dependencies."""
    if api != "openai":
        raise invalid("Only the openai compatible backend is supported; configure OPENAI_BASE_URL")
    from openai import OpenAI

    return OpenAI(timeout=120, max_retries=0)


def call_llm(
    client, model, system_prompt, content, max_output_tokens=8192, log_prefix=None, *,
    response_format: dict | None = None, response_metadata: dict | None = None,
):
    """Return text and usage, optionally collecting metadata even when the body is empty."""
    started = time.monotonic()
    budget = current_budget()
    options = {"response_format": response_format} if response_format is not None else {}
    with request_slot():
        call_id = budget.begin() if budget else None
        try:
            response = client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": content}],
                max_tokens=max_output_tokens,
                **options,
            )
        except BaseException:
            if budget:
                budget.finish(call_id, None)
            raise
        if budget:
            budget.finish(call_id, response.usage)
    choice = response.choices[0] if response.choices else None
    raw = choice.message.content if choice else None
    usage = response.usage
    if response_metadata is not None:
        finish_reason = choice.finish_reason if choice else None
        output_tokens = usage.completion_tokens if usage else None
        response_metadata.update(
            finish_reason=finish_reason,
            output_tokens=output_tokens,
            max_output_tokens=max_output_tokens,
            response_chars=len(raw or ""),
            output_limit_reached=finish_reason == "length" or (output_tokens or 0) >= max_output_tokens,
        )
    elif response_format is not None:
        log_event(
            "grade.probe_generation.response", "收到动态 probe 生成响应",
            response_format=response_format["type"], finish_reason=choice.finish_reason if choice else None,
            output_tokens=usage.completion_tokens if usage else None, response_chars=len(raw or ""),
        )
    elif not raw:
        message = choice.message if choice else None
        completion_details = getattr(usage, "completion_tokens_details", None)
        log_event(
            "evaluation.model.empty_response", "评审模型未返回正文", level="WARNING",
            requested_model=model, response_model=getattr(response, "model", None),
            request_id=getattr(response, "_request_id", None), response_id=getattr(response, "id", None),
            choice_count=len(response.choices or ()), finish_reason=choice.finish_reason if choice else None,
            response_chars=len(raw or ""), has_refusal=bool(getattr(message, "refusal", None)),
            has_tool_calls=bool(getattr(message, "tool_calls", None)),
            has_reasoning_content=bool(
                getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None)
            ),
            input_tokens=usage.prompt_tokens if usage else None,
            output_tokens=usage.completion_tokens if usage else None,
            reasoning_tokens=getattr(completion_details, "reasoning_tokens", None),
            max_output_tokens=max_output_tokens, elapsed_seconds=time.monotonic() - started,
        )
        raise invalid("Model returned no review content")
    return (
        raw or "",
        usage.prompt_tokens if usage else 0,
        usage.completion_tokens if usage else 0,
        time.monotonic() - started,
    )
