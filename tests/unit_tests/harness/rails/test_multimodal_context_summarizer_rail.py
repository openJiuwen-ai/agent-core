# coding: utf-8
"""Tests for the shared MultimodalContextSummarizerRail."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall, ToolMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_TOOL_ATTACHMENTS_METADATA
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent
from openjiuwen.core.single_agent.rail.base import ModelCallInputs
from openjiuwen.harness.rails.multimodal_context_summarizer_rail import (
    ARCHIVED_ATTACHMENT_PLACEHOLDER,
    ARCHIVED_SCREEN_PLACEHOLDER,
    MultimodalContextSummarizerRail,
)


def _image_user(*, name: str | None = None) -> UserMessage:
    return UserMessage(
        name=name,
        content=[
            {"type": "text", "text": "stub"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QQ=="}},
        ],
    )


def _tool_image_user(*sources: str) -> UserMessage:
    """A user turn as ReActAgent adds it for tool-result images."""
    return ReActAgent._build_multimodal_message_from_items(
        [{"type": "image", "source": "mcp", "source_path": source, "data_url": "data:image/png;base64,QQ=="}
         for source in sources]
    )


def _fake_message_context(messages: list[Any]) -> SimpleNamespace:
    class _MessageContext:
        def __init__(self, items: list[Any]) -> None:
            self._items = list(items)

        def get_messages(self) -> list[Any]:
            return self._items

        def set_messages(self, items: list[Any]) -> None:
            self._items = list(items)

    return SimpleNamespace(context=_MessageContext(messages))


def test_keeps_last_n_screenshots_and_archives_older_in_place():
    messages = [_image_user() for _ in range(5)]
    ctx = _fake_message_context(messages)

    rail = MultimodalContextSummarizerRail(screenshots_to_keep=3)
    rail._archive_old_screenshot_images(ctx)

    updated = ctx.context.get_messages()
    for idx in (0, 1):
        archived_block = updated[idx].content[1]
        assert archived_block == {"type": "text", "text": ARCHIVED_SCREEN_PLACEHOLDER}
    for idx in (2, 3, 4):
        assert updated[idx].content[1].get("type") == "image_url"


def test_keep_one_retains_only_the_newest_screenshot():
    messages = [_image_user() for _ in range(3)]
    ctx = _fake_message_context(messages)

    rail = MultimodalContextSummarizerRail(1)
    rail._archive_old_screenshot_images(ctx)

    updated = ctx.context.get_messages()
    assert updated[0].content[1].get("type") == "text"
    assert updated[1].content[1].get("type") == "text"
    assert updated[2].content[1].get("type") == "image_url"


def test_default_protects_no_message_names():
    messages = [_image_user(name="multimodal_skill") for _ in range(4)]
    ctx = _fake_message_context(messages)

    rail = MultimodalContextSummarizerRail(screenshots_to_keep=1)
    rail._archive_old_screenshot_images(ctx)

    updated = ctx.context.get_messages()
    assert [m.content[1].get("type") for m in updated] == ["text", "text", "text", "image_url"]


def test_protected_names_are_excluded_from_retention_budget():
    protected = [_image_user(name="protected_turn") for _ in range(4)]
    unnamed = [_image_user() for _ in range(2)]
    ctx = _fake_message_context(protected + unnamed)

    rail = MultimodalContextSummarizerRail(
        screenshots_to_keep=1,
        protected_user_message_names={"protected_turn"},
    )
    rail._archive_old_screenshot_images(ctx)

    updated = ctx.context.get_messages()
    for idx in range(4):
        assert updated[idx].content[1].get("type") == "image_url"
    assert updated[4].content[1].get("type") == "text"
    assert updated[5].content[1].get("type") == "image_url"


def test_tool_images_only_never_archives_images_the_user_sent():
    # A user's own image whose text looks like the tool caption is still the user's.
    user_caption = UserMessage(content=[
        {"type": "text", "text": "Image loaded from tool: my_photo.png"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,QQ=="}},
    ])
    messages = [
        _image_user(),
        _tool_image_user("browser_take_screenshot"),
        _tool_image_user("a.png", "b.png"),
        user_caption,
        _tool_image_user("browser_take_screenshot"),
    ]
    ctx = _fake_message_context(messages)

    rail = MultimodalContextSummarizerRail(screenshots_to_keep=1, tool_images_only=True)
    rail._archive_old_screenshot_images(ctx)

    updated = ctx.context.get_messages()
    image_parts = [sum(block.get("type") == "image_url" for block in message.content) for message in updated]
    assert image_parts == [1, 0, 0, 1, 1]


def test_archived_note_does_not_say_where_the_newest_screenshot_is():
    # In Responses mode the newest screenshot can sit inside its tool result, not in a user message.
    assert "most recent screenshot" in ARCHIVED_SCREEN_PLACEHOLDER
    assert "user message" not in ARCHIVED_SCREEN_PLACEHOLDER


def test_mobile_shim_subclasses_shared_rail_and_protects_skill_turns():
    from openjiuwen.harness.tools.mobile_gui.rails.multimodal_context_summarizer_rail import (
        ARCHIVED_SCREEN_PLACEHOLDER as shim_placeholder,
    )
    from openjiuwen.harness.tools.mobile_gui.rails.multimodal_context_summarizer_rail import (
        MultimodalContextSummarizerRail as MobileRail,
    )
    from openjiuwen.harness.tools.mobile_gui.rails.multimodal_skill_read_rail import (
        USER_MESSAGES_PROTECTED_FROM_SCREENSHOT_ARCHIVE,
    )

    assert shim_placeholder is ARCHIVED_SCREEN_PLACEHOLDER
    assert issubclass(MobileRail, MultimodalContextSummarizerRail)
    rail = MobileRail(screenshots_to_keep=3)
    assert rail._protected_user_message_names == frozenset(USER_MESSAGES_PROTECTED_FROM_SCREENSHOT_ARCHIVE)


_STORED_FILE = {"type": "file", "mime_type": "application/pdf", "data_url": "data:application/pdf;base64,JVBE"}
_AUDIO = {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}}


def _model_step(count: int) -> list[Any]:
    """One model call that read ``count`` PDFs in parallel: its message, then one tool message per call."""
    calls = [ToolCall(id=f"call_{index}", type="function", name="read_pdf", arguments="{}") for index in range(count)]
    results = [
        ToolMessage(
            content=f"Report {index} fetched.\n\n[File q{index}.pdf (application/pdf) shown as its text: ...]",
            tool_call_id=f"call_{index}",
            metadata={OPENJIUWEN_TOOL_ATTACHMENTS_METADATA: [_STORED_FILE]},
        )
        for index in range(count)
    ]
    return [AssistantMessage(content="", tool_calls=calls), *results]


def _sends_file(message: Any) -> bool:
    return OPENJIUWEN_TOOL_ATTACHMENTS_METADATA in message.metadata


def test_old_files_and_audio_stop_being_sent_like_old_screenshots():
    old_audio = UserMessage(content=[{"type": "text", "text": "Listen."}, _AUDIO])
    task_part = {"type": "file", "file": {"file_data": "data:application/pdf,"}}
    task_file = UserMessage(name="task", content=[task_part])
    new_audio = UserMessage(content=[{"type": "text", "text": "And this."}, _AUDIO])
    reply = AssistantMessage(content="Both reports are read.")
    ctx = _fake_message_context([old_audio, *_model_step(2), task_file, reply, new_audio])

    rail = MultimodalContextSummarizerRail(screenshots_to_keep=1, protected_user_message_names=("task",))
    rail._archive_old_attachments(ctx)

    updated = ctx.context.get_messages()
    assert updated[0].content == [
        {"type": "text", "text": "Listen."},
        {"type": "text", "text": ARCHIVED_ATTACHMENT_PLACEHOLDER},
    ]
    for index, message in enumerate(updated[2:4]):
        assert not _sends_file(message)
        assert message.content.startswith(f"Report {index} fetched.\n\n[File q{index}.pdf")
    assert updated[4].content == [task_part]
    assert updated[6].content[1] == _AUDIO


@pytest.mark.parametrize(("keep", "earlier_kept"), [(3, True), (1, False), (0, False)])
def test_files_from_parallel_calls_stay_until_the_model_has_seen_them(keep, earlier_kept):
    # A turn is one model step, not one tool message: four parallel reads are one turn, the newest.
    earlier, newest = _model_step(1), _model_step(4)
    ctx = _fake_message_context([UserMessage(content="Read the reports."), *earlier, *newest])

    MultimodalContextSummarizerRail(screenshots_to_keep=keep)._archive_old_attachments(ctx)

    assert _sends_file(earlier[1]) is earlier_kept
    assert [_sends_file(message) for message in newest[1:]] == [True, True, True, True]


@pytest.mark.asyncio
async def test_old_files_stop_being_sent_before_each_model_call():
    reply = AssistantMessage(content="Heard it.")
    ctx = _fake_message_context([UserMessage(content=[_AUDIO]), reply, UserMessage(content=[_AUDIO])])
    ctx.inputs = ModelCallInputs()

    await MultimodalContextSummarizerRail(screenshots_to_keep=1).before_model_call(ctx)

    updated = ctx.context.get_messages()
    assert updated[0].content == [{"type": "text", "text": ARCHIVED_ATTACHMENT_PLACEHOLDER}]
    assert updated[2].content == [_AUDIO]


def test_tool_images_only_neither_counts_nor_archives_user_attachments():
    user_file = {"type": "file", "file": {"file_data": "data:application/pdf;base64,JVBE"}}
    first = UserMessage(content=[user_file])
    earlier, newest = _model_step(1), _model_step(2)
    last = UserMessage(content=[_AUDIO])
    ctx = _fake_message_context([first, *earlier, *newest, AssistantMessage(content="Read."), last])

    rail = MultimodalContextSummarizerRail(screenshots_to_keep=1, tool_images_only=True)
    rail._archive_old_attachments(ctx)

    assert first.content == [user_file]
    assert not _sends_file(earlier[1])
    assert all(_sends_file(message) for message in newest[1:])
    assert last.content == [_AUDIO]
