# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared rail that evicts stale screenshot images from multimodal context."""

from __future__ import annotations

from typing import Iterable

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm import (
    OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA,
    OPENJIUWEN_MESSAGE_SOURCE_KIND_TOOL_RESULT_IMAGES,
)
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentRail,
    ModelCallInputs,
)
from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_TOOL_ATTACHMENTS_METADATA

ARCHIVED_SCREEN_PLACEHOLDER = (
    "Screenshot from an earlier step is no longer attached to save context. "
    "The UI may have changed since then; rely on the most recent screenshot for the current screen. "
    "If you need to reason about that past state, summarize what you already inferred from it in prior turns."
)


def _has_image_url(msg) -> bool:
    if not isinstance(msg.content, list):
        return False
    return any(isinstance(b, dict) and b.get("type") == "image_url" for b in msg.content)


def _is_tool_image_message(msg) -> bool:
    # ReActAgent marks the user message that carries tool-result images.
    metadata = getattr(msg, "metadata", None) or {}
    return metadata.get(OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA) == OPENJIUWEN_MESSAGE_SOURCE_KIND_TOOL_RESULT_IMAGES


def _replace_archived_screenshot_images(msg) -> None:
    """Swap removed screenshot blobs for explicit placeholder text (keeps multimodal shape)."""
    if not isinstance(msg.content, list):
        return
    next_content: list = []
    for block in msg.content:
        if isinstance(block, dict) and block.get("type") == "image_url":
            next_content.append({"type": "text", "text": ARCHIVED_SCREEN_PLACEHOLDER})
        else:
            next_content.append(block)
    if not next_content:
        next_content = [{"type": "text", "text": ARCHIVED_SCREEN_PLACEHOLDER}]
    msg.content = next_content


ARCHIVED_ATTACHMENT_PLACEHOLDER = (
    "A file, audio or video from an earlier step is no longer attached to save context. "
    "If you need it, rely on what you already inferred from it in prior turns."
)
# User-message parts that carry a file, audio or video.
_ATTACHMENT_PART_TYPES = frozenset({"file", "input_file", "input_audio", "video_url", "input_video"})


def _has_attachments(msg) -> bool:
    """Whether ``msg`` sends a file, audio or video: a user part, or a tool's file kept for Responses mode."""
    if msg.role == "tool":
        return bool((getattr(msg, "metadata", None) or {}).get(OPENJIUWEN_TOOL_ATTACHMENTS_METADATA))
    if msg.role != "user" or not isinstance(msg.content, list):
        return False
    return any(isinstance(b, dict) and b.get("type") in _ATTACHMENT_PART_TYPES for b in msg.content)


def _archive_attachments(msg) -> None:
    """Stop sending ``msg``'s files, audio and video; a tool message keeps each file's text or note."""
    if msg.role == "tool":
        metadata = dict(msg.metadata)
        metadata.pop(OPENJIUWEN_TOOL_ATTACHMENTS_METADATA, None)
        msg.metadata = metadata
        return
    next_content: list = []
    for block in msg.content:
        if isinstance(block, dict) and block.get("type") in _ATTACHMENT_PART_TYPES:
            block = {"type": "text", "text": ARCHIVED_ATTACHMENT_PLACEHOLDER}
        next_content.append(block)
    msg.content = next_content


class MultimodalContextSummarizerRail(AgentRail):
    """Archive older screenshots, files, audio and video to save context.

    With ``tool_images_only``, count and archive only tool-result images and
    attachments from tool messages. Media the user sent stays in context.
    """

    priority: int = 85

    def __init__(
        self,
        screenshots_to_keep: int = 3,
        *,
        protected_user_message_names: Iterable[str] = (),
        tool_images_only: bool = False,
    ) -> None:
        super().__init__()
        self._screenshots_to_keep = screenshots_to_keep
        self._protected_user_message_names = frozenset(protected_user_message_names)
        self._tool_images_only = tool_images_only

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        if not isinstance(ctx.inputs, ModelCallInputs):
            return
        if ctx.context is None:
            return
        self._archive_old_screenshot_images(ctx)
        self._archive_old_attachments(ctx)

    def _archive_old_screenshot_images(self, ctx: AgentCallbackContext) -> None:
        all_msgs = ctx.context.get_messages()
        if not all_msgs:
            return

        screenshot_indices: list[int] = []
        for i, msg in enumerate(all_msgs):
            if msg.role != "user":
                continue
            if not _has_image_url(msg):
                continue
            if getattr(msg, "name", None) in self._protected_user_message_names:
                continue
            if self._tool_images_only and not _is_tool_image_message(msg):
                continue
            screenshot_indices.append(i)

        if len(screenshot_indices) <= self._screenshots_to_keep:
            return

        old_indices = screenshot_indices[: -self._screenshots_to_keep]
        replaced = 0

        for ss_idx in old_indices:
            user_msg = all_msgs[ss_idx]
            if not _has_image_url(user_msg):
                continue
            _replace_archived_screenshot_images(user_msg)
            replaced += 1

        if replaced:
            ctx.context.set_messages(all_msgs)
            logger.info(
                "[MultimodalContextSummarizerRail] replaced screenshot images in %s older turn(s)",
                replaced,
            )

    def _archive_old_attachments(self, ctx: AgentCallbackContext) -> None:
        """Stop sending the files, audio and video of older turns, keeping as many turns as screenshots.

        A turn is what one model call is given: the messages after the previous call, such as the
        results of its parallel tool calls (one tool message each). The newest turn, which the model
        hasn't seen yet, is always kept. A tool's file keeps its text or note in the tool message; a
        user's part becomes a placeholder.
        """
        all_msgs = ctx.context.get_messages()
        turns: dict[int, list[int]] = {}
        last_call = -1
        for i, msg in enumerate(all_msgs or []):
            if msg.role == "assistant":
                last_call = i
            elif self._tool_images_only and msg.role != "tool":
                continue
            elif _has_attachments(msg) and getattr(msg, "name", None) not in self._protected_user_message_names:
                turns.setdefault(last_call, []).append(i)
        keep = max(self._screenshots_to_keep, 1 if last_call in turns else 0)
        if len(turns) <= keep:
            return
        old_turns = list(turns.values())[: len(turns) - keep]
        for turn in old_turns:
            for index in turn:
                _archive_attachments(all_msgs[index])
        ctx.context.set_messages(all_msgs)
        logger.info(
            "[MultimodalContextSummarizerRail] stopped sending files, audio and video in %s older turn(s)",
            len(old_turns),
        )
