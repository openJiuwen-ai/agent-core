# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Strip leaked model control tokens from generated text.

Some serving stacks decode end-of-turn special tokens as plain text instead of
treating them as stop tokens (seen 2026-12-07 with openpangu-2.1-pro via
modelgw: ``<|message_end|>`` inside ``reasoning_content``). Kept in history,
the literal is replayed to the model and the server may tokenize it back into
the real special token, which marks the assistant turn as ended mid-thought.

Only tokens observed leaking in production are listed, so ordinary text that
merely mentions other chat-template markers is left untouched.
"""

MODEL_CONTROL_TOKENS: tuple[str, ...] = ("<|message_end|>",)


def strip_model_control_tokens(text: str | None) -> str | None:
    """Return ``text`` without leaked control tokens; non-str input is returned as is."""
    if not isinstance(text, str) or "<|" not in text:
        return text
    for token in MODEL_CONTROL_TOKENS:
        text = text.replace(token, "")
    return text


def contains_model_control_token(text: str | None) -> bool:
    if not isinstance(text, str) or "<|" not in text:
        return False
    return any(token in text for token in MODEL_CONTROL_TOKENS)
