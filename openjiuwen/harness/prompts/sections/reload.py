# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offload prompt section for DeepAgent."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openjiuwen.harness.prompts.builder import PromptSection


CONTEXT_RELOAD_SECTION = "context_compression_and_reload"

RELOAD_HINT_CN = (
    "压缩后的内容可能包含 `[[OFFLOAD: handle=<id>, type=<type>, path=<path>]]`。"
    "需要原文时，用 `read_file` 读取 `path` 的相关部分。"
    "`handle` 是内容标识。没有 `path` 时说明无法精确回取，勿猜测路径。"
    "`filesystem` 将原文保存到 `path`，`in_memory` 仅保存在会话缓存。"
)

RELOAD_HINT_EN = (
    "Compressed content may use `[[OFFLOAD: handle=<id>, "
    "type=<type>, path=<path>]]`. Read needed portions via read_file using the exact path; handle is "
    "an ID, never a path. Without path, do not guess one: explain precise read_file recovery is "
    "unavailable. filesystem persists content at path; in_memory is session-cache-only and cannot be "
    "recovered through read_file without path. Retrieve only needed content.\n"
)


def build_reload_section(
    language: str = "cn",
    *,
    continuation: str = "",
    include_reload: bool = True,
) -> "PromptSection":
    """Build the shared compression and reload section."""
    from openjiuwen.harness.prompts.builder import PromptSection

    heading = "# 上下文压缩与重载" if language == "cn" else "# Context Compression and Reload"
    hint = RELOAD_HINT_CN if language == "cn" else RELOAD_HINT_EN
    parts = [heading]
    if continuation:
        parts.append(continuation)
    if include_reload:
        parts.append(hint)

    return PromptSection(
        name=CONTEXT_RELOAD_SECTION,
        content={language: "\n\n".join(parts)},
        priority=90,
    )
