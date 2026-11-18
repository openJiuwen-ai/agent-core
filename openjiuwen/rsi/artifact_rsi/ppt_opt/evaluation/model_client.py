"""Small OpenAI-compatible transport for synchronous evaluation workers."""

import time

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.runtime import request_slot


def get_client(api="openai"):
    """Use OPENAI_API_KEY and optional OPENAI_BASE_URL, without CLI dependencies."""
    if api != "openai":
        raise invalid("Only the openai compatible backend is supported; configure OPENAI_BASE_URL")
    from openai import OpenAI

    return OpenAI(timeout=120, max_retries=0)


def call_llm(client, model, system_prompt, content, max_output_tokens=8192, log_prefix=None):
    """Return text, input tokens, output tokens and elapsed seconds."""
    started = time.monotonic()
    with request_slot():
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": content}],
            max_completion_tokens=max_output_tokens,
        )
    if not response.choices or not response.choices[0].message.content:
        raise invalid("Model returned no review content")
    usage = response.usage
    return (
        response.choices[0].message.content,
        usage.prompt_tokens if usage else 0,
        usage.completion_tokens if usage else 0,
        time.monotonic() - started,
    )
