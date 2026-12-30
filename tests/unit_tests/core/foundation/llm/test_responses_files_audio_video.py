# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PDFs, audio and video in a Responses request: natively where the rules row takes them, text or a note elsewhere.

Nothing is dropped: a provider that can't take a file gets its text (PDFs) or a note, and one that
can't take audio or video gets a note saying so.
"""

from __future__ import annotations

import base64
import dataclasses
import threading
from typing import Any

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.llm.utils import message_attachments
from openjiuwen.core.foundation.llm.utils.endpoint_profiles import AttachmentLimits
from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_TOOL_ATTACHMENTS_METADATA
from openjiuwen.core.foundation.llm.utils.message_attachments import (
    add_tool_attachments,
    reads_user_files,
    tool_attachment_rules,
)
from openjiuwen.core.foundation.llm.utils.request_parameter_fallback import RequestParameterFallback
from openjiuwen.core.foundation.llm.utils.responses_plan import resolve_request_plan
from openjiuwen.core.foundation.llm.utils.responses_utils import build_request_body
from openjiuwen.core.foundation.tool import make_tool_attachment, pdf_text, tool_output_with_attachments
from openjiuwen.core.foundation.tool.pdf_text import extract_pdf_text
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.callback.events import LLMCallEvents
from tests.unit_tests.fixtures.fake_llm_servers import fake_model_server  # noqa: F401  (a fixture)
from tests.unit_tests.fixtures.tiny_office import tiny_docx
from tests.unit_tests.fixtures.tiny_pdf import cut_pdf, damaged_pdf, fuzzed_pdf, tiny_pdf

_PDF = tiny_pdf("The code is K7-QX2")
_PDF_URL = "data:application/pdf;base64," + base64.b64encode(_PDF).decode()
_PDF_TEXT = (
    "[File q3.pdf (application/pdf) shown as its text: this model can't take files here.]\n"
    "## Page 1\nThe code is K7-QX2"
)
_WAV = base64.b64encode(b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(20)).decode()
_AUDIO_NOTE = "[Audio read_aloud.wav (audio/wav) not attached: this model can't take audio here.]"
_AUDIO_POINTER = "[Audio read_aloud.wav (audio/wav) attached in the message after the tool results.]"
_AUDIO_LABEL = {"type": "input_text", "text": "Audio loaded from mcp: read_aloud, returned by call call_1"}
_VIDEO_URL = "data:video/mp4;base64," + base64.b64encode(b"\x00\x00\x00\x18ftypmp42" + bytes(20)).decode()
_WEBM = b"\x1aE\xdf\xa3" + bytes(20)
_CALL = ToolCall(id="call_1", type="function", name="fetch_report", arguments="{}")

_ROWS = {
    "openai": {"client_provider": "OpenAI", "api_base": "https://api.openai.com/v1"},
    "chatgpt": {"client_provider": "OpenAIAccount", "api_base": "https://chatgpt.com/backend-api/codex"},
    "openrouter": {"client_provider": "OpenRouter", "api_base": "https://openrouter.ai/api/v1"},
    "zhipu": {"client_provider": "OpenAI", "endpoint_profile": "zhipu", "api_base": "https://open.bigmodel.cn/api/v1"},
    "dashscope": {"client_provider": "DashScope", "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
    "moonshot": {"client_provider": "Moonshot", "api_base": "https://api.moonshot.ai/v1"},
    "deepseek": {"client_provider": "DeepSeek", "api_base": "https://api.deepseek.com"},
    "minimax": {"client_provider": "MiniMax", "api_base": "https://api.minimax.io/v1"},
    "default": {"client_provider": "OpenAI", "api_base": "https://api.example.test/v1"},
}


def _plan(row: str, model: str = "gpt-test", limits: AttachmentLimits | None = None):
    """The row's request plan; ``limits`` replace its attachment limits, so a test needs no 50 MB file."""
    plan = resolve_request_plan(ModelClientConfig(api_key="sk-test", api_mode="responses", **_ROWS[row]), model=model)
    if limits is None:
        return plan
    return dataclasses.replace(plan, rules=plan.rules.model_copy(update={"attachment_limits": limits}))


def _input(row: str, messages: list, model: str = "gpt-test", limits: AttachmentLimits | None = None) -> list[dict]:
    body = build_request_body(model=model, messages=messages, plan=_plan(row, model, limits))
    return [item for item in body["input"] if item.get("type") != "function_call"]


def _call_output(items: list[dict]) -> Any:
    """The output of the only ``function_call_output`` in ``items``."""
    (output,) = [item["output"] for item in items if item.get("type") == "function_call_output"]
    return output


def _tool_turn() -> list:
    """A tool that returned a PDF and an audio clip, stored as ReActAgent stores it."""
    report = make_tool_attachment(_PDF, source="reports", source_path="/data/q3.pdf")
    clip = make_tool_attachment(_WAV, source="mcp", source_path="read_aloud", mime_type="audio/wav")
    message = ToolMessage(content="Report fetched.", tool_call_id="call_1")
    add_tool_attachments(message, tool_output_with_attachments("Report fetched.", [report, clip]))
    return [UserMessage(content="Fetch the report."), AssistantMessage(content="", tool_calls=[_CALL]), message]


@pytest.mark.parametrize(
    ("row", "audio"),
    [
        pytest.param("openai", _AUDIO_NOTE, id="openai"),
        pytest.param("chatgpt", _AUDIO_NOTE, id="chatgpt"),
        pytest.param("openrouter", _AUDIO_POINTER, id="openrouter"),  # it takes audio in a user message
    ],
)
def test_tool_pdfs_go_inside_their_call_output_where_the_rules_allow_it(row, audio):
    output = _call_output(_input(row, _tool_turn()))

    assert output == [
        {"type": "input_text", "text": f"Report fetched.\n\n{audio}"},
        {"type": "input_text", "text": "File loaded from reports: /data/q3.pdf"},
        {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL},
    ]


_CSV = b"name,code\nmain,7589"
_DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _file_turn(*files: dict, row: str = "openai") -> list:
    """A tool that returned ``files``, stored as ReActAgent stores it for a model on ``row``."""
    message = ToolMessage(content="Exported.", tool_call_id="call_1")
    add_tool_attachments(message, tool_output_with_attachments("Exported.", list(files)), keep=_plan(row).rules)
    return [UserMessage(content="Export it."), AssistantMessage(content="", tool_calls=[_CALL]), message]


@pytest.mark.parametrize("row", ["openai", "chatgpt"])
def test_other_tool_files_go_inside_their_call_output_on_openai(row):
    # OpenAI's input_file takes over 100 types besides PDFs, of which "the API extracts text only".
    table = make_tool_attachment(_CSV, mime_type="text/csv", source="export", source_path="/data/sales.csv")
    letter = make_tool_attachment(tiny_docx("7589"), mime_type=_DOCX_TYPE, source="export", source_path="letter.docx")
    notes = make_tool_attachment(b"The code is 7589", mime_type="text/plain", source="export", source_path="notes.txt")

    assert _input(row, _file_turn(table, letter, notes, row=row))[-1]["output"] == [
        {"type": "input_text", "text": "Exported."},
        {"type": "input_text", "text": "File loaded from export: /data/sales.csv"},
        {"type": "input_file", "filename": "sales.csv", "file_data": table["data_url"]},
        {"type": "input_text", "text": "File loaded from export: letter.docx"},
        {"type": "input_file", "filename": "letter.docx", "file_data": letter["data_url"]},
        {"type": "input_text", "text": "File loaded from export: notes.txt"},
        {"type": "input_file", "filename": "notes.txt", "file_data": notes["data_url"]},
    ]


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        pytest.param("openrouter", "this model can't take this type of file here", id="openrouter"),
        pytest.param("deepseek", "this model can't take files here", id="deepseek"),
        pytest.param("minimax", "this model can't take files here", id="minimax"),
        pytest.param("default", "this model can't take files here", id="default"),
    ],
)
def test_other_tool_files_go_as_their_text_where_their_type_isnt_taken(row, reason):
    # OpenRouter documents only PDFs for input_file.
    table = make_tool_attachment(_CSV, mime_type="text/csv", source_path="/data/sales.csv")

    assert _input(row, _file_turn(table, row=row))[-1]["output"] == (
        f"Exported.\n\n[File sales.csv (text/csv) shown as its text: {reason}.]\nname,code\nmain,7589"
    )


def test_a_tool_file_of_a_type_openai_doesnt_list_gets_a_note_saying_so():
    archive = make_tool_attachment(b"PK\x03\x04", mime_type="application/zip", source_path="codes.zip")

    assert _input("openai", _file_turn(archive))[-1]["output"] == (
        "Exported.\n\n[File codes.zip (application/zip) not attached: this model can't take this type of file here, "
        "and it has no text to show.]"
    )


@pytest.mark.parametrize(
    ("size", "native"),
    [pytest.param(len(_CSV), True, id="at_the_limit"), pytest.param(len(_CSV) - 1, False, id="over_the_limit")],
)
def test_a_tool_file_over_the_size_limit_goes_as_its_text_saying_so(size, native):
    table = make_tool_attachment(_CSV, mime_type="text/csv", source_path="sales.csv")

    output = _input("openai", _file_turn(table), limits=AttachmentLimits(max_file_bytes=size))[-1]["output"]

    if native:
        assert output[-1] == {"type": "input_file", "filename": "sales.csv", "file_data": table["data_url"]}
    else:
        assert output == (
            "Exported.\n\n[File sales.csv (text/csv) shown as its text: it's over this model's size limit for files.]\n"
            "name,code\nmain,7589"
        )


def test_a_tool_file_kept_without_its_data_stays_text_on_a_model_that_takes_its_type():
    # Stored for OpenRouter, which takes only PDFs, so a later OpenAI model gets the text it was stored with.
    table = make_tool_attachment(_CSV, mime_type="text/csv", source_path="sales.csv")

    assert _input("openai", _file_turn(table, row="openrouter"))[-1]["output"] == (
        "Exported.\n\n[File sales.csv (text/csv) shown as its text: this model can't take files here.]\n"
        "name,code\nmain,7589"
    )


@pytest.mark.parametrize("row", ["zhipu", "dashscope", "moonshot", "deepseek", "minimax", "default"])
def test_tool_pdfs_go_as_their_text_elsewhere_and_audio_as_a_note(row):
    output = _input(row, _tool_turn())[-1]["output"]

    assert output == f"Report fetched.\n\n{_PDF_TEXT}\n\n{_AUDIO_NOTE}"


@pytest.mark.parametrize("row", ["openai", "openrouter", "default"])
@pytest.mark.parametrize(
    "pdf",
    [
        pytest.param(cut_pdf("The code is K7"), id="cut_off"),
        pytest.param(fuzzed_pdf("The code is K7"), id="fuzzed"),
        pytest.param(fuzzed_pdf("The code is K7", seed=1), id="no_pages"),
    ],
)
def test_a_tool_pdf_that_cant_be_read_goes_as_a_note_on_every_row(row, pdf):
    # Providers refuse such a file ("badly formatted or corrupted"), and the history would resend it.
    messages = [UserMessage(content="Fetch the report."), *_pdf_turn("call_1", pdf)]

    assert _input(row, messages)[-1]["output"] == (
        "Report fetched.\n\n[File q3.pdf (application/pdf) not attached: it can't be read and may be damaged.]"
    )
    assert OPENJIUWEN_TOOL_ATTACHMENTS_METADATA not in messages[-1].metadata


@pytest.mark.parametrize("row", ["openai", "chatgpt", "deepseek"])
@pytest.mark.parametrize(
    ("data", "mime_type"),
    [
        pytest.param(b"name,code\ncaf\xe9,7589", "text/csv", id="latin1_csv"),
        pytest.param(b"PK\x03\x04 cut off", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     id="cut_off_xlsx"),
    ],
)
def test_a_tool_file_that_cant_be_read_goes_as_a_note_on_every_row(row, data, mime_type):
    # Live, the ChatGPT login refused both with HTTP 400 ("badly formatted or corrupted"), on every later turn too.
    file = make_tool_attachment(data, mime_type=mime_type, filename="codes", source_path="/data/codes")
    messages = _file_turn(file, row=row)

    assert _input(row, messages)[-1]["output"] == (
        f"Exported.\n\n[File codes ({mime_type}) not attached: it can't be read and may be damaged.]"
    )
    assert OPENJIUWEN_TOOL_ATTACHMENTS_METADATA not in messages[-1].metadata


@pytest.mark.parametrize(
    ("row", "model", "mime_type", "note"),
    [
        pytest.param("chatgpt", "gpt-test", "text/plain", "[File empty (text/plain) not attached: it's empty.]",
                     id="text_on_chatgpt"),
        pytest.param(
            "openai", "gpt-test", "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "[File empty (application/vnd.openxmlformats-officedocument.presentationml.presentation) not attached: "
            "it's empty.]",
            id="pptx_on_openai",
        ),
        pytest.param("openrouter", "gpt-test", "video/mp4", "[Video empty (video/mp4) not attached: it's empty.]",
                     id="video_after_the_results_on_openrouter"),
        pytest.param("minimax", "MiniMax-M4", "video/mp4", "[Video empty (video/mp4) not attached: it's empty.]",
                     id="video_inside_on_minimax"),
        pytest.param("openai", "gpt-6.3-astra", "audio/wav", "[Audio empty (audio/wav) not attached: it's empty.]",
                     id="audio_after_the_results_on_openai"),
        pytest.param("openrouter", "gpt-test", "audio/wav", "[Audio empty (audio/wav) not attached: it's empty.]",
                     id="audio_after_the_results_on_openrouter"),
    ],
)
def test_a_tool_attachment_with_no_bytes_goes_as_a_note_saying_its_empty(row, model, mime_type, note):
    empty = make_tool_attachment(b"", mime_type=mime_type, filename="empty", source_path="/data/empty")
    message = ToolMessage(content="Exported.", tool_call_id="call_1")
    add_tool_attachments(message, tool_output_with_attachments("Exported.", [empty]), keep=_plan(row, model).rules)
    messages = [UserMessage(content="Export it."), AssistantMessage(content="", tool_calls=[_CALL]), message]

    assert _input(row, messages, model)[1:] == [
        {"type": "function_call_output", "call_id": "call_1", "output": f"Exported.\n\n{note}"},
    ]
    assert OPENJIUWEN_TOOL_ATTACHMENTS_METADATA not in messages[-1].metadata


def test_a_scanned_tool_pdf_still_goes_natively():
    scan = tiny_pdf("")
    scan_url = "data:application/pdf;base64," + base64.b64encode(scan).decode()
    messages = [UserMessage(content="Fetch the scan."), *_pdf_turn("call_1", scan)]

    native = {"type": "input_file", "filename": "q3.pdf", "file_data": scan_url}
    assert _input("openai", messages)[-1]["output"][-1] == native


@pytest.mark.parametrize(
    ("row", "api_mode", "name"),
    [
        pytest.param("openai", "responses", "openai", id="openai"),
        pytest.param("chatgpt", None, "chatgpt", id="chatgpt_login"),
        pytest.param("openai", None, None, id="openai_chat"),
        pytest.param("minimax", "responses", "minimax", id="minimax"),
        pytest.param("default", "responses", "default", id="default"),
    ],
)
def test_tool_attachments_follow_the_rules_row_only_in_responses_mode(row, api_mode, name):
    rules = tool_attachment_rules(ModelClientConfig(api_key="sk-test", api_mode=api_mode, **_ROWS[row]))

    assert (rules.name if rules else None) == name
    assert tool_attachment_rules(None) is None


def test_a_tool_file_keeps_its_data_with_keep_true_and_nothing_with_keep_false():
    report = make_tool_attachment(_PDF, source="reports", source_path="/data/q3.pdf")
    table = make_tool_attachment(b"a,b\n1,2\n", mime_type="text/csv", source_path="/data/sales.csv")
    result = tool_output_with_attachments("Exported.", [report, table])
    kept, not_kept = ToolMessage(content="Exported.", tool_call_id="call_1"), ToolMessage(content="", tool_call_id="c")

    add_tool_attachments(kept, result)
    add_tool_attachments(not_kept, result, keep=False)

    pdf, csv = kept.metadata[OPENJIUWEN_TOOL_ATTACHMENTS_METADATA]
    assert pdf["data_url"] == _PDF_URL
    assert csv["data_url"] == "data:text/csv;base64," + base64.b64encode(b"a,b\n1,2\n").decode()
    assert OPENJIUWEN_TOOL_ATTACHMENTS_METADATA not in not_kept.metadata
    assert "## Page 1\nThe code is K7-QX2" in not_kept.content, "the model still reads the PDF's text"


@pytest.mark.parametrize(
    ("row", "kept"),
    [
        pytest.param(
            "openai",
            {"application/pdf": True, "text/csv": True, "application/zip": False, "audio/wav": True},
            id="openai",
        ),
        pytest.param(
            "openrouter",
            {
                "application/pdf": True, "text/csv": False, "application/zip": False, "audio/wav": True,
                "video/mp4": True, "video/webm": True,
            },
            id="openrouter",
        ),
        pytest.param("minimax", {"video/mp4": True, "video/webm": False}, id="minimax"),
        pytest.param("dashscope", {"audio/wav": True}, id="dashscope_takes_only_video_links"),
        pytest.param("deepseek", {}, id="deepseek"),
    ],
)
def test_a_tool_attachment_keeps_its_data_only_where_the_row_sends_it(row, kept):
    report = make_tool_attachment(_PDF, source="reports", source_path="/data/q3.pdf")
    table = make_tool_attachment(_CSV, mime_type="text/csv", source_path="sales.csv")
    archive = make_tool_attachment(b"PK\x03\x04", mime_type="application/zip", source_path="codes.zip")
    clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path="clip.mp4")
    webm = make_tool_attachment(_WEBM, source="camera", source_path="clip.webm")
    voice = make_tool_attachment(_WAV, source="mcp", source_path="read_aloud", mime_type="audio/wav")
    message = ToolMessage(content="Recorded.", tool_call_id="call_1")
    rules = tool_attachment_rules(ModelClientConfig(api_key="sk-test", api_mode="responses", **_ROWS[row]))
    result = tool_output_with_attachments("Recorded.", [report, table, archive, clip, webm, voice])

    add_tool_attachments(message, result, keep=rules)

    entries = message.metadata.get(OPENJIUWEN_TOOL_ATTACHMENTS_METADATA, [])
    assert {entry["mime_type"]: "data_url" in entry for entry in entries} == kept


def _video_turn(*videos: dict, keep: Any = None) -> list:
    """A tool that returned ``videos``, stored as ReActAgent stores it on MiniMax unless ``keep`` says otherwise."""
    message = ToolMessage(content="Recorded.", tool_call_id="call_1")
    result = tool_output_with_attachments("Recorded.", list(videos))
    add_tool_attachments(message, result, keep=_plan("minimax", "MiniMax-M4").rules if keep is None else keep)
    return [UserMessage(content="Record it."), AssistantMessage(content="", tool_calls=[_CALL]), message]


def test_a_tool_video_goes_inside_its_call_output_on_minimax():
    # MiniMax's function_call_output takes the parts a message does, input_video among them (MP4, AVI, MOV, MKV).
    mov = b"\x00\x00\x00\x14ftypqt  " + bytes(20)
    mov_url = "data:video/quicktime;base64," + base64.b64encode(mov).decode()
    clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path="/videos/clip.mp4")
    scene = make_tool_attachment(mov, mime_type="video/quicktime", source="camera", source_path="/videos/scene.mov")

    assert _input("minimax", _video_turn(clip, scene), model="MiniMax-M4")[-1]["output"] == [
        {"type": "input_text", "text": "Recorded."},
        {"type": "input_text", "text": "Video loaded from camera: /videos/clip.mp4"},
        {"type": "input_video", "video_url": _VIDEO_URL},
        {"type": "input_text", "text": "Video loaded from camera: /videos/scene.mov"},
        {"type": "input_video", "video_url": mov_url},
    ]


@pytest.mark.parametrize(
    ("size", "sent"),
    [
        pytest.param(len(_VIDEO_URL), {"type": "input_video", "video_url": _VIDEO_URL}, id="at_the_limit"),
        pytest.param(len(_VIDEO_URL) - 1, None, id="over_the_limit"),
    ],
)
def test_a_tool_video_over_minimaxs_size_limit_gets_a_note(size, sent):
    clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path="clip.mp4")
    limits = AttachmentLimits(max_media_data_url_chars=size)

    output = _input("minimax", _video_turn(clip), "MiniMax-M4", limits)[-1]["output"]

    if sent:
        assert output[-1] == sent
    else:
        assert output == (
            "Recorded.\n\n[Video clip.mp4 (video/mp4) not attached: it's over this model's size limit for video.]"
        )


@pytest.mark.parametrize("keep", [None, True], ids=["kept_for_minimax", "kept_with_its_data"])
def test_a_tool_video_of_a_type_minimax_doesnt_take_gets_a_note_saying_so(keep):
    webm = make_tool_attachment(_WEBM, source="camera", source_path="clip.webm")

    assert _input("minimax", _video_turn(webm, keep=keep), model="MiniMax-M4")[-1]["output"] == (
        "Recorded.\n\n[Video clip.webm (video/webm) not attached: this model can't take this type of video here.]"
    )


@pytest.mark.parametrize("row", ["openai", "chatgpt", "dashscope", "default"])
def test_a_tool_video_stays_a_note_on_rows_that_dont_take_it_in_tool_results_or_user_messages(row):
    clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path="clip.mp4")
    message = ToolMessage(content="Recorded.", tool_call_id="call_1")
    add_tool_attachments(message, tool_output_with_attachments("Recorded.", [clip]))  # kept with its data
    turn = [UserMessage(content="Record it."), AssistantMessage(content="", tool_calls=[_CALL]), message]

    assert _input(row, turn)[-1]["output"] == (
        "Recorded.\n\n[Video clip.mp4 (video/mp4) not attached: this model can't take video here.]"
    )


def _audio_turn(*clips: dict, row: str = "openrouter", model: str = "gpt-test") -> list:
    """A tool that returned ``clips``, stored as ReActAgent stores it for ``model`` on ``row``."""
    message = ToolMessage(content="Read aloud.", tool_call_id="call_1")
    result = tool_output_with_attachments("Read aloud.", list(clips))
    add_tool_attachments(message, result, keep=_plan(row, model).rules)
    return [UserMessage(content="Read it."), AssistantMessage(content="", tool_calls=[_CALL]), message]


def _voice(data: Any = _WAV, **kwargs: Any) -> dict:
    return make_tool_attachment(data, source="mcp", source_path="read_aloud", **kwargs)


@pytest.mark.parametrize(
    ("row", "model", "part"),
    [
        pytest.param(
            "openai", "gpt-6.3-astra", {"type": "input_audio", "audio_url": f"data:audio/wav;base64,{_WAV}"},
            id="openai",
        ),
        pytest.param(
            "chatgpt", "gpt-6.3-astra", {"type": "input_audio", "audio_url": f"data:audio/wav;base64,{_WAV}"},
            id="chatgpt",
        ),
        pytest.param(
            "openrouter", "gpt-test", {"type": "input_audio", "input_audio": {"data": _WAV, "format": "wav"}},
            id="openrouter",
        ),
        pytest.param(
            "dashscope", "qwen3.8-omni-flash",
            {"type": "input_audio", "format": "wav", "data": f"data:audio/wav;base64,{_WAV}"},
            id="qwen_omni",
        ),
    ],
)
def test_a_tool_audio_goes_in_a_user_message_after_the_tool_results(row, model, part):
    # No provider documents audio in a tool result; these take it in a user message (OpenAI: "only in a user
    # message's content array"). Live, OpenRouter dropped audio inside a tool result without an error.
    assert _input(row, _audio_turn(_voice(), row=row, model=model), model=model)[1:] == [
        {"type": "function_call_output", "call_id": "call_1", "output": f"Read aloud.\n\n{_AUDIO_POINTER}"},
        {"role": "user", "content": [_AUDIO_LABEL, part]},
    ]


@pytest.mark.parametrize(
    ("row", "model"),
    [("openai", "gpt-test"), ("chatgpt", "gpt-5.6-luna"), ("dashscope", "qwen3.8-flash"), ("minimax", "MiniMax-M4"),
     ("deepseek", "gpt-test"), ("default", "gpt-test")],
)
def test_a_tool_audio_stays_a_note_where_the_model_takes_no_audio(row, model):
    assert _input(row, _audio_turn(_voice(), row=row, model=model), model=model)[1:] == [
        {"type": "function_call_output", "call_id": "call_1", "output": f"Read aloud.\n\n{_AUDIO_NOTE}"},
    ]


@pytest.mark.parametrize(
    ("row", "model", "data", "note"),
    [
        pytest.param(
            "openrouter", "gpt-test", b"OggS" + bytes(20),
            "[Audio read_aloud.ogg (audio/ogg) not attached: only WAV and MP3 audio can be sent here.]",
            id="ogg_on_openrouter",
        ),
        pytest.param(
            "openai", "gpt-6.3-astra", b"fLaC" + bytes(20),
            "[Audio read_aloud.flac (audio/flac) not attached: only WAV, MP3, M4A, WebM, OGG and PCM audio can be "
            "sent here.]",
            id="flac_on_openai",
        ),
        pytest.param(
            "openai", "gpt-6.3-astra", bytes(24),
            "[Audio read_aloud.pcm (audio/pcm) not attached: PCM audio needs its sample rate, from 8,000 to 48,000 "
            "Hz.]",
            id="pcm_without_its_rate_on_openai",
        ),
    ],
)
def test_a_tool_audio_of_a_format_the_row_doesnt_take_gets_a_note_saying_so(row, model, data, note):
    # The name mimetypes gives a type differs by platform, and PCM has no first bytes to recognise.
    mime_type = note.split("(")[1].split(")")[0]
    voice = _voice(data, filename=note.split()[1], mime_type=mime_type)
    output = _input(row, _audio_turn(voice, row=row, model=model), model=model)[-1]["output"]

    assert output == f"Read aloud.\n\n{note}"


def test_an_ogg_tool_audio_goes_after_the_tool_results_on_openai():
    ogg = base64.b64encode(b"OggS" + bytes(20)).decode()

    items = _input("openai", _audio_turn(_voice(ogg), row="openai", model="gpt-6.3-astra"), model="gpt-6.3-astra")

    assert items[-1]["content"][-1] == {"type": "input_audio", "audio_url": f"data:audio/ogg;base64,{ogg}"}


@pytest.mark.parametrize(
    ("size", "goes"),
    [
        pytest.param(len(f"data:audio/wav;base64,{_WAV}"), True, id="at_the_limit"),
        pytest.param(len(f"data:audio/wav;base64,{_WAV}") - 1, False, id="over_the_limit"),
    ],
)
def test_a_tool_audio_over_the_size_limit_gets_a_note(size, goes):
    limits = AttachmentLimits(max_media_data_url_chars=size)

    items = _input("openrouter", _audio_turn(_voice()), limits=limits)

    if goes:
        assert items[-1]["role"] == "user"
    else:
        assert items[-1]["output"] == (
            "Read aloud.\n\n[Audio read_aloud.wav (audio/wav) not attached: it's over this model's size limit for "
            "audio.]"
        )


def test_a_tool_audio_keeps_its_own_note_on_a_row_without_audio():
    voice = _voice(_WAV, mime_type="audio/x-wav", filename="read_aloud.wav")

    assert _input("deepseek", _audio_turn(voice, row="openrouter"))[-1]["output"] == (
        "Read aloud.\n\n[Audio read_aloud.wav (audio/x-wav) not attached: this model can't take audio here.]"
    )


def test_a_tool_video_kept_without_its_data_keeps_its_note():
    # Stored for MiniMax, which takes no WebM, so OpenRouter later gets the note it was stored with.
    webm = make_tool_attachment(_WEBM, source="camera", source_path="clip.webm")

    assert _input("openrouter", _video_turn(webm))[-1]["output"] == (
        "Recorded.\n\n[Video clip.webm (video/webm) not attached: this model can't take video here.]"
    )


def test_a_tool_video_over_the_size_limit_gets_a_note_on_openrouter():
    clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path="clip.mp4")
    limits = AttachmentLimits(max_media_data_url_chars=len(_VIDEO_URL) - 1)

    output = _input("openrouter", _video_turn(clip, keep=True), limits=limits)[-1]["output"]

    assert output == (
        "Recorded.\n\n[Video clip.mp4 (video/mp4) not attached: it's over this model's size limit for video.]"
    )


def test_a_tool_video_goes_in_a_user_message_after_the_tool_results_on_openrouter():
    clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path="clip.mp4")

    assert _input("openrouter", _video_turn(clip, keep=_plan("openrouter").rules))[1:] == [
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "Recorded.\n\n[Video clip.mp4 (video/mp4) attached in the message after the tool results.]",
        },
        {"role": "user", "content": [
            {"type": "input_text", "text": "Video loaded from camera: clip.mp4, returned by call call_1"},
            {"type": "input_video", "video_url": _VIDEO_URL},
        ]},
    ]


def test_the_audio_of_a_run_of_tool_outputs_goes_in_one_user_message_after_the_run():
    second_call = ToolCall(id="call_2", type="function", name="read_again", arguments="{}")
    messages = [UserMessage(content="Read both."), AssistantMessage(content="", tool_calls=[_CALL, second_call])]
    for call_id, path in (("call_1", "first"), ("call_2", "second")):
        message = ToolMessage(content="Read aloud.", tool_call_id=call_id)
        add_tool_attachments(message, tool_output_with_attachments("Read aloud.", [
            make_tool_attachment(_WAV, source="mcp", source_path=path, mime_type="audio/wav"),
        ]))
        messages.append(message)
    messages.append(UserMessage(content="Which is louder?"))

    items = _input("openrouter", messages)

    part = {"type": "input_audio", "input_audio": {"data": _WAV, "format": "wav"}}
    assert [item.get("type") or item["role"] for item in items] == [
        "user", "function_call_output", "function_call_output", "user", "user",
    ]
    assert items[3]["content"] == [
        {"type": "input_text", "text": "Audio loaded from mcp: first, returned by call call_1"}, part,
        {"type": "input_text", "text": "Audio loaded from mcp: second, returned by call call_2"}, part,
    ]
    assert items[4]["content"] == [{"type": "input_text", "text": "Which is louder?"}]


def test_a_tool_audio_goes_after_the_tool_results_with_a_pdf_inside_them():
    output, followup = _input("openrouter", _tool_turn())[1:]

    assert output["output"][0] == {"type": "input_text", "text": f"Report fetched.\n\n{_AUDIO_POINTER}"}
    assert output["output"][-1]["type"] == "input_file"
    assert followup == {"role": "user", "content": [
        _AUDIO_LABEL, {"type": "input_audio", "input_audio": {"data": _WAV, "format": "wav"}},
    ]}


def test_a_tool_audio_whose_note_was_changed_since_isnt_sent():
    messages = _audio_turn(_voice())
    messages[-1].content = "Read aloud (shortened by a context processor)."

    assert _input("openrouter", messages)[1:] == [
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "Read aloud (shortened by a context processor).",
        },
    ]


@pytest.mark.parametrize(
    ("media", "text"),
    [
        ({"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}, "Report fetched."),
        ({"type": "input_video", "video_url": _VIDEO_URL}, "File loaded from disk before recording."),
    ],
)
def test_layout_retry_keeps_tool_text_without_a_matching_media_label(media, text):
    parts = [{"type": "input_text", "text": text}, media]
    item = {"type": "function_call_output", "call_id": "call_1", "output": parts}

    retry = RequestParameterFallback._with_tool_images_separate({"input": [item]})

    assert retry["input"] == [{**item, "output": text}, {"role": "user", "content": [media]}]


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["invoke", "stream"])
async def test_tool_files_reach_the_model_but_stay_out_of_llm_input(fake_model_server, call):
    config = ModelClientConfig(api_key="sk-test", api_mode="responses", verify_ssl=False, **_ROWS["openai"])
    model = Model(config, ModelRequestConfig(model="gpt-test"))
    history = _tool_turn()
    history[-1].metadata["context_message_id"] = "report"
    inputs = []

    async def capture(session=None, **kwargs):
        inputs.append(kwargs["messages"])

    framework = Runner.callback_framework
    framework.register_sync(LLMCallEvents.LLM_INPUT, capture, namespace="test-responses-tool-files")
    try:
        if call == "invoke":
            await model.invoke(history)
        else:
            async for _ in model.stream(history):
                pass
    finally:
        framework.unregister_sync(LLMCallEvents.LLM_INPUT, capture)

    [messages] = inputs
    assert messages[-1].content == history[-1].content
    assert messages[-1].metadata == {"context_message_id": "report"}
    assert history[-1].metadata[OPENJIUWEN_TOOL_ATTACHMENTS_METADATA][0]["data_url"] == _PDF_URL
    assert _call_output(fake_model_server.requests[0].body["input"])[-1]["file_data"] == _PDF_URL


@pytest.mark.asyncio
async def test_a_refused_file_layout_is_retried_with_the_pdf_in_a_user_message(fake_model_server):
    """The tool-image layout retry also moves a PDF, with its label, out of the call output."""
    fake_model_server.add_error(400, "Invalid type for 'input[2].output': expected a string, but got an array instead.")
    fake_model_server.add_reply(text="K7-QX2.")
    config = ModelClientConfig(api_key="sk-test", api_mode="responses", verify_ssl=False, **_ROWS["openai"])

    await Model(config, ModelRequestConfig(model="gpt-test")).invoke(_tool_turn())

    retried = fake_model_server.requests[1].body["input"]
    assert retried[-2:] == [
        {"type": "function_call_output", "call_id": "call_1", "output": f"Report fetched.\n\n{_AUDIO_NOTE}"},
        {"role": "user", "content": [
            {"type": "input_text", "text": "File loaded from reports: /data/q3.pdf"},
            {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL},
        ]},
    ]


@pytest.mark.asyncio
async def test_a_refused_video_layout_is_retried_with_the_video_in_a_user_message(fake_model_server):
    """The same retry moves a MiniMax tool video, with its label, out of the call output."""
    fake_model_server.add_error(400, "Invalid type for 'input[2].output': expected a string, but got an array instead.")
    fake_model_server.add_reply(text="A cat.")
    config = ModelClientConfig(api_key="sk-test", api_mode="responses", verify_ssl=False, **_ROWS["minimax"])
    clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path="clip.mp4")

    await Model(config, ModelRequestConfig(model="MiniMax-M4")).invoke(_video_turn(clip))

    retried = fake_model_server.requests[1].body["input"]
    assert retried[-2:] == [
        {"type": "function_call_output", "call_id": "call_1", "output": "Recorded."},
        {"role": "user", "content": [
            {"type": "input_text", "text": "Video loaded from camera: clip.mp4"},
            {"type": "input_video", "video_url": _VIDEO_URL},
        ]},
    ]


@pytest.mark.asyncio
async def test_a_refused_file_layout_is_retried_with_the_audio_message_still_after_the_tool_results(fake_model_server):
    fake_model_server.add_error(400, "Invalid type for 'input[2].output': expected a string, but got an array instead.")
    fake_model_server.add_reply(text="K7-QX2")
    config = ModelClientConfig(api_key="sk-test", api_mode="responses", verify_ssl=False, **_ROWS["openrouter"])

    await Model(config, ModelRequestConfig(model="gpt-test")).invoke(_tool_turn())

    retried = fake_model_server.requests[1].body["input"]
    assert [item.get("type") or item["role"] for item in retried[-3:]] == ["function_call_output", "user", "user"]
    assert retried[-2]["content"][-1]["type"] == "input_file"
    assert retried[-1]["content"][0] == _AUDIO_LABEL


# OpenRouter, live on 15 Dec, for text-only models such as deepseek/deepseek-v4.1-flash and z-ai/glm-5.3.
_NO_AUDIO_ENDPOINTS = "No endpoints found that support input audio"
_NO_VIDEO_ENDPOINTS = "No endpoints found that support input video"
_VIDEO_NOTE = "[Video clip.mp4 (video/mp4) not attached: this model can't take video here.]"


def _openrouter(model: str = "deepseek/deepseek-v4.1-flash") -> Model:
    config = ModelClientConfig(api_key="sk-test", api_mode="responses", verify_ssl=False, **_ROWS["openrouter"])
    return Model(config, ModelRequestConfig(model=model))


def _openrouter_video_turn() -> list:
    clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path="clip.mp4")
    return _video_turn(clip, keep=_plan("openrouter").rules)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "turn", "note"),
    [
        pytest.param(_NO_AUDIO_ENDPOINTS, lambda: _audio_turn(_voice()), f"Read aloud.\n\n{_AUDIO_NOTE}", id="audio"),
        pytest.param(_NO_VIDEO_ENDPOINTS, _openrouter_video_turn, f"Recorded.\n\n{_VIDEO_NOTE}", id="video"),
    ],
)
async def test_a_tool_clip_refused_after_the_tool_results_is_retried_as_its_note_and_remembered(
    fake_model_server, refusal, turn, note
):
    fake_model_server.add_error(404, refusal)
    fake_model_server.add_reply(text="NONE")
    fake_model_server.add_reply(text="NONE")
    fake_model_server.add_reply(text="NONE")
    model = _openrouter()

    await model.invoke(turn())
    await model.invoke(turn())
    await model.invoke(turn(), model="openai/gpt-6.3-astra")

    first, retried, later, other_model = [request.body["input"] for request in fake_model_server.requests]
    assert first[-1]["role"] == "user"
    # The retry, and later requests to that model, send the stored note; another model still gets the clip.
    assert retried[-1] == later[-1] == {"type": "function_call_output", "call_id": "call_1", "output": note}
    assert other_model[-2:] == first[-2:]


@pytest.mark.asyncio
async def test_only_the_kind_refused_goes_back_to_its_note(fake_model_server):
    fake_model_server.add_error(404, _NO_VIDEO_ENDPOINTS)
    fake_model_server.add_reply(text="NONE")
    clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path="clip.mp4")
    message = ToolMessage(content="Read aloud.", tool_call_id="call_1")
    add_tool_attachments(message, tool_output_with_attachments("Read aloud.", [_voice(), clip]),
                         keep=_plan("openrouter").rules)

    await _openrouter().invoke([UserMessage(content="Read it."), AssistantMessage(content="", tool_calls=[_CALL]),
                                message])

    retried = fake_model_server.requests[1].body["input"]
    part = {"type": "input_audio", "input_audio": {"data": _WAV, "format": "wav"}}
    assert retried[-2:] == [
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": f"Read aloud.\n\n{_AUDIO_POINTER}\n\n{_VIDEO_NOTE}",
        },
        {"role": "user", "content": [_AUDIO_LABEL, part]},
    ]


@pytest.mark.asyncio
async def test_a_tool_audio_refused_again_as_its_note_raises_the_refusal(fake_model_server):
    fake_model_server.add_error(404, _NO_AUDIO_ENDPOINTS)
    fake_model_server.add_error(404, _NO_AUDIO_ENDPOINTS)

    with pytest.raises(BaseError, match=_NO_AUDIO_ENDPOINTS):
        await _openrouter().invoke([UserMessage(content=[_USER_AUDIO]), *_audio_turn(_voice())[1:]])

    # One retry, with the tool's audio as its note; a user's own audio is left as it is.
    first, retried = [request.body["input"] for request in fake_model_server.requests]
    assert retried[0] == first[0]
    assert retried[0]["content"][-1]["type"] == "input_audio"
    assert retried[-1]["output"] == f"Read aloud.\n\n{_AUDIO_NOTE}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "model", "status", "refusal", "reason"),
    [
        pytest.param("openrouter", "deepseek/deepseek-v4.1-flash", 404, _NO_AUDIO_ENDPOINTS,
                     "this model can't take audio here", id="refused_by_openrouter"),
        pytest.param("openai", "gpt-6.3-astra", 400, "audio_too_large",
                     "the request's audio is over this model's limit", id="audio_too_large"),
    ],
)
async def test_a_tool_audio_refused_goes_back_to_a_note_when_its_name_held_a_lone_surrogate(
    fake_model_server, row, model, status, refusal, reason
):
    fake_model_server.add_error(status, refusal, code=refusal if status == 400 else "")
    fake_model_server.add_reply(text="NONE")
    config = ModelClientConfig(api_key="sk-test", api_mode="responses", verify_ssl=False, **_ROWS[row])

    clip = make_tool_attachment(_WAV, source="mcp", source_path="read\ud800aloud", mime_type="audio/wav")
    await Model(config, ModelRequestConfig(model=model)).invoke(_audio_turn(clip, row=row, model=model))

    # The request's text is cleaned of lone surrogates, and so is what the retry looks for in it and puts back.
    assert fake_model_server.requests[1].body["input"][-1]["output"] == (
        f"Read aloud.\n\n[Audio read\ufffdaloud.wav (audio/wav) not attached: {reason}.]"
    )


class _FakeOpenAIAccountAuthManager:
    """Stands in for the ChatGPT-login token store."""

    def resolve_access_token(self, *, force_refresh: bool = False) -> str:
        return "fake-access-token"


def _astra(row: str) -> Model:
    login = {"openai_account_auth_manager": _FakeOpenAIAccountAuthManager()} if row == "chatgpt" else {}
    config = ModelClientConfig(api_key="sk-test", api_mode="responses", verify_ssl=False, **_ROWS[row], **login)
    return Model(config, ModelRequestConfig(model="gpt-6.3-astra"))


def _read_aloud(index: int, row: str) -> list:
    """Model step ``index``: a call to read_aloud, and the recording it returned, stored for ``row``."""
    clip = make_tool_attachment(_WAV, source="mcp", source_path=f"read_aloud_{index}", mime_type="audio/wav")
    message = ToolMessage(content="Read aloud.", tool_call_id=f"call_{index}")
    add_tool_attachments(message, tool_output_with_attachments("Read aloud.", [clip]),
                         keep=_plan(row, "gpt-6.3-astra").rules)
    call = ToolCall(id=f"call_{index}", type="function", name="read_aloud", arguments="{}")
    return [AssistantMessage(content="", tool_calls=[call]), message]


def _kinds(items: list[dict]) -> list[str]:
    return [item.get("type") or item["role"] for item in items]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row", [pytest.param("openai", id="openai"), pytest.param("chatgpt", id="chatgpt_refusing_as_it_opens")]
)
async def test_audio_refused_as_too_large_is_retried_with_the_tools_audio_as_notes_and_newer_audio_goes(
    fake_model_server, row
):
    # OpenAI: "Each request can include up to 64 MiB of decoded audio across all recordings, including audio from
    # earlier turns and tool results." Its guide names the error code audio_too_large. The ChatGPT login reports
    # size errors in the response stream, where nothing is retried; its case pins only a refusal as it opens.
    fake_model_server.add_error(400, "The audio in this request is too large.", code="audio_too_large")
    fake_model_server.add_reply(text="Done.")
    fake_model_server.add_reply(text="Done.")
    model = _astra(row)
    messages = [UserMessage(content=[_USER_AUDIO]), *_read_aloud(1, row), *_read_aloud(2, row)]

    await model.invoke(messages)
    await model.invoke([*messages, *_read_aloud(3, row)])

    first, retried, later = [request.body["input"] for request in fake_model_server.requests]
    note = (
        "Read aloud.\n\n[Audio read_aloud_{}.wav (audio/wav) not attached: the request's audio is over this model's "
        "limit.]"
    )
    pointer = "Read aloud.\n\n[Audio read_aloud_3.wav (audio/wav) attached in the message after the tool results.]"
    # The retry sends every tool audio with a note saying why; the user's own audio stays.
    assert _kinds(first) == [
        "user", "function_call", "function_call_output", "user", "function_call", "function_call_output", "user",
    ]
    assert retried[0] == first[0]
    assert _kinds(retried) == ["user", "function_call", "function_call_output", "function_call", "function_call_output"]
    assert [retried[2]["output"], retried[4]["output"]] == [note.format(1), note.format(2)]
    # Later requests send those as notes straight away, and newer audio goes.
    assert [later[2]["output"], later[4]["output"], later[6]["output"]] == [note.format(1), note.format(2), pointer]
    assert _kinds(later)[-1] == "user"


@pytest.mark.asyncio
async def test_audio_still_too_large_with_the_tools_audio_as_notes_raises_the_refusal(fake_model_server):
    fake_model_server.add_error(400, "The audio in this request is too large.", code="audio_too_large")
    fake_model_server.add_error(400, "The audio in this request is too large.", code="audio_too_large")

    with pytest.raises(BaseError, match="The audio in this request is too large."):
        await _astra("openai").invoke([UserMessage(content=[_USER_AUDIO]), *_read_aloud(1, "openai")])

    assert len(fake_model_server.requests) == 2


@pytest.mark.asyncio
async def test_a_tool_audio_refused_with_a_pdf_inside_the_tool_result_goes_back_to_its_note(fake_model_server):
    fake_model_server.add_error(404, _NO_AUDIO_ENDPOINTS)
    fake_model_server.add_reply(text="K7-QX2")

    await _openrouter().invoke(_tool_turn())

    retried = fake_model_server.requests[1].body["input"]
    assert retried[-1]["output"][0] == {"type": "input_text", "text": f"Report fetched.\n\n{_AUDIO_NOTE}"}
    assert retried[-1]["output"][-1]["type"] == "input_file"


def test_a_pdf_whose_text_was_changed_since_stays_text():
    messages = _tool_turn()
    messages[-1].content = "Report fetched (shortened by a context processor)."

    assert _input("openai", messages)[-1]["output"] == "Report fetched (shortened by a context processor)."


_USER_FILE = {"type": "file", "file": {"filename": "q3.pdf", "file_data": _PDF_URL}}


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ("openai", {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}),
        ("chatgpt", {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}),
        ("openrouter", {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}),
        ("zhipu", {"type": "input_file", "file_data": _PDF_URL}),
        ("deepseek", {"type": "input_text", "text": _PDF_TEXT}),
        ("default", {"type": "input_text", "text": _PDF_TEXT}),
    ],
)
def test_user_files_go_natively_where_accepted_and_as_text_elsewhere(row, expected):
    content = [{"type": "text", "text": "Summarise this."}, _USER_FILE]

    assert _input(row, [UserMessage(content=content)])[0]["content"] == [
        {"type": "input_text", "text": "Summarise this."},
        expected,
    ]


def test_glm_files_go_as_a_data_url_without_their_name():
    # GLM's input_file has no field for the name; its Chat page asks for a data URL (not checked live).
    part = {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}

    assert _input("zhipu", [UserMessage(content=[part])])[0]["content"] == [
        {"type": "input_file", "file_data": _PDF_URL},
    ]


@pytest.mark.parametrize(
    ("row", "part"),
    [
        pytest.param("dashscope", {"type": "input_file", "file_url": "https://example.com/q3.pdf"}, id="dashscope_url"),
        pytest.param("deepseek", {"type": "input_file", "file_id": "file-q3"}, id="deepseek_id"),
        pytest.param("default", {"type": "input_file", "file_id": "file-q3"}, id="default_id"),
        pytest.param("default", {"type": "input_file", "file_url": "https://example.com/q3.pdf"}, id="default_url"),
    ],
)
def test_user_files_given_by_url_or_id_go_unchanged(row, part):
    # They have no bytes to read as text, and these rows document them (the default row as OpenAI does).
    assert _input(row, [UserMessage(content=[part])])[0]["content"] == [part]


@pytest.mark.parametrize(
    ("row", "reference"),
    [
        pytest.param("openai", {"file_id": "file-q3"}, id="openai_id"),
        pytest.param("dashscope", {"file_url": "https://example.com/q3.pdf"}, id="dashscope_url"),
        pytest.param("deepseek", {"file_id": "file-q3"}, id="deepseek_id"),
    ],
)
def test_a_chat_file_part_given_by_url_or_id_becomes_an_input_file(row, reference):
    # Responses mode used to drop a Chat "file" part; one with only a reference has no bytes to read.
    part = {"type": "file", "file": reference}

    assert _input(row, [UserMessage(content=[part])])[0]["content"] == [{"type": "input_file", **reference}]


@pytest.mark.parametrize("row", ["openai", "chatgpt", "openrouter", "zhipu", "default"])
@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({}, id="missing"),
        pytest.param({"file_data": ""}, id="empty"),
        pytest.param({"file_data": " \r\n\t"}, id="blank"),
        pytest.param({"file_id": " ", "file_url": ""}, id="blank_reference"),
    ],
)
def test_a_user_file_without_bytes_or_a_reference_gets_an_empty_note(row, fields):
    file = {"filename": "q3.pdf", **fields}
    parts = [{"type": "file", "file": file}, {"type": "input_file", **file}]
    note = {"type": "input_text", "text": "[File q3.pdf (unknown type) not attached: it's empty.]"}

    assert _input(row, [UserMessage(content=parts)])[0]["content"] == [note, note]


def test_a_user_file_with_an_empty_data_url_gets_a_note():
    part = {"type": "input_file", "filename": "notes.txt", "file_data": "data:text/plain;base64, \n"}

    assert _input("openai", [UserMessage(content=[part])])[0]["content"] == [
        {"type": "input_text", "text": "[File notes.txt (text/plain) not attached: it's empty.]"},
    ]


def test_blank_file_data_leaves_a_valid_reference_in_place():
    parts = [
        {"type": "file", "file": {"file_data": " \n", "file_id": "file-q3"}},
        {"type": "input_file", "file_data": " \t", "file_url": "https://example.com/q3.pdf"},
    ]

    assert _input("openai", [UserMessage(content=parts)])[0]["content"] == [
        {"type": "input_file", "file_id": "file-q3"},
        {"type": "input_file", "file_url": "https://example.com/q3.pdf"},
    ]


def test_a_glm_file_given_by_url_goes_without_its_name():
    part = {"type": "input_file", "filename": "q3.pdf", "file_url": "https://example.com/q3.pdf"}

    assert _input("zhipu", [UserMessage(content=[part])])[0]["content"] == [
        {"type": "input_file", "file_url": "https://example.com/q3.pdf"},
    ]


_BARE_PDF = base64.b64encode(_PDF).decode()


def test_glm_files_in_bare_base64_get_the_type_their_first_bytes_show():
    # GLM's Chat page asks for a data URL; a PDF's bytes start "%PDF-". Unknown bytes stay untyped.
    pdf = {"type": "input_file", "filename": "q3.pdf", "file_data": _BARE_PDF}
    chat_pdf = {"type": "file", "file": {"filename": "q3.pdf", "file_data": _BARE_PDF}}
    other = {"type": "input_file", "filename": "notes.bin", "file_data": "AAECAwQFBgcICQoLDA0ODw=="}

    assert _input("zhipu", [UserMessage(content=[pdf, chat_pdf, other])])[0]["content"] == [
        {"type": "input_file", "file_data": _PDF_URL},
        {"type": "input_file", "file_data": _PDF_URL},
        {"type": "input_file", "file_data": "data:application/octet-stream;base64,AAECAwQFBgcICQoLDA0ODw=="},
    ]


_LINE_BREAKS = pytest.mark.parametrize("line_break", ["\n", "\r\n", "\t"], ids=["lf", "crlf", "tab"])


def _in_lines(b64: str, line_break: str) -> str:
    """``b64`` with ``line_break`` after every 16 characters: base64.encodebytes writes LF lines, MIME CRLF lines."""
    return "".join(b64[start:start + 16] + line_break for start in range(0, len(b64), 16))


@_LINE_BREAKS
@pytest.mark.parametrize("row", ["openai", "chatgpt", "openrouter", "zhipu"])
def test_bare_base64_in_lines_goes_as_a_data_url_without_its_line_breaks(row, line_break):
    # Both OpenAI hosts refused base64 in lines in a data URL (HTTP 400).
    part = {"type": "input_file", "filename": "q3.pdf", "file_data": _in_lines(_BARE_PDF, line_break)}

    sent = _input(row, [UserMessage(content=[part])])[0]["content"]

    assert [item["file_data"] for item in sent] == [_PDF_URL]


@_LINE_BREAKS
@pytest.mark.parametrize("row", ["openai", "chatgpt", "openrouter", "zhipu"])
def test_a_file_data_url_in_lines_goes_without_its_line_breaks(row, line_break):
    # Both OpenAI hosts refused a PDF data URL in lines (HTTP 400, "got an invalid base64-encoded value").
    data_url = "data:application/pdf;base64," + _in_lines(_BARE_PDF, line_break)
    responses_part = {"type": "input_file", "filename": "q3.pdf", "file_data": data_url}
    chat_part = {"type": "file", "file": {"filename": "q3.pdf", "file_data": data_url}}

    sent = _input(row, [UserMessage(content=[responses_part, chat_part])])[0]["content"]

    assert [item["file_data"] for item in sent] == [_PDF_URL, _PDF_URL]


def test_a_responses_file_part_in_bare_base64_goes_as_a_data_url():
    part = {"type": "input_file", "filename": "q3.pdf", "file_data": _BARE_PDF}

    assert _input("openai", [UserMessage(content=[part])])[0]["content"] == [
        {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL},
    ]


_OCTET = "data:application/octet-stream;base64,"
_UNTYPED = [pytest.param(lambda b64: b64, id="bare"), pytest.param(lambda b64: _OCTET + b64, id="octet_stream")]


@pytest.mark.parametrize("row", ["openai", "chatgpt", "openrouter", "zhipu", "default"])
@pytest.mark.parametrize("untyped", _UNTYPED)
def test_an_untyped_user_pdf_that_cant_be_read_goes_as_a_note(row, untyped):
    # Its first bytes say it's a PDF, so it's opened as a typed one is.
    message_attachments._PDF_TEXTS.clear()
    cut_data = untyped(base64.b64encode(cut_pdf("The code is K7")).decode())
    cut = {"type": "file", "file": {"filename": "q3.pdf", "file_data": cut_data}}

    assert _input(row, [UserMessage(content=[cut])])[0]["content"] == [
        {"type": "input_text", "text": _UNREADABLE_NOTE},
    ]


@pytest.mark.parametrize("untyped", _UNTYPED)
def test_an_untyped_user_pdf_goes_as_its_text_where_files_arent_taken(untyped):
    part = {"type": "file", "file": {"filename": "q3.pdf", "file_data": untyped(_BARE_PDF)}}

    assert _input("default", [UserMessage(content=[part])])[0]["content"] == [{"type": "input_text", "text": _PDF_TEXT}]


def test_a_file_data_url_with_a_real_type_isnt_typed_by_its_bytes():
    # Only an untyped file is typed by its first bytes: this one says it's text, so it isn't opened as a PDF.
    text_url = "data:text/plain;base64," + base64.b64encode(cut_pdf("The code is K7")).decode()
    part = {"type": "file", "file": {"filename": "notes.txt", "file_data": text_url}}

    assert _input("openai", [UserMessage(content=[part])])[0]["content"] == [
        {"type": "input_file", "filename": "notes.txt", "file_data": text_url},
    ]


def test_a_file_data_url_is_sent_with_the_type_it_gives():
    part = {"type": "file", "file": {"filename": "q3.pdf", "file_data": _OCTET + _BARE_PDF}}

    assert _input("openai", [UserMessage(content=[part])])[0]["content"] == [
        {"type": "input_file", "filename": "q3.pdf", "file_data": _OCTET + _BARE_PDF},
    ]


def test_a_user_pdf_is_read_once_and_only_its_text_is_kept(monkeypatch):
    message_attachments._PDF_TEXTS.clear()
    reads = []
    monkeypatch.setattr(
        message_attachments, "extract_pdf_text", lambda content: reads.append(content) or extract_pdf_text(content)
    )
    # base64 in lines, as base64.encodebytes gives it: the line breaks go, as in make_tool_image.
    in_lines = {"type": "file", "file": {"filename": "q3.pdf", "file_data": _PDF_URL[:40] + "\n" + _PDF_URL[40:]}}

    for _ in range(2):
        content = _input("default", [UserMessage(content=[in_lines])])[0]["content"]
        assert content == [{"type": "input_text", "text": _PDF_TEXT}]
    assert reads == [_PDF], "read once: every request resends the history"
    assert message_attachments._PDF_TEXTS.values() == ["## Page 1\nThe code is K7-QX2"], "no copy of the PDF"


def test_a_user_pdf_sent_natively_is_read_once(monkeypatch):
    message_attachments._PDF_TEXTS.clear()
    reads = []
    monkeypatch.setattr(
        message_attachments, "extract_pdf_text", lambda content: reads.append(content) or extract_pdf_text(content)
    )

    for _ in range(2):
        content = _input("openai", [UserMessage(content=[_USER_FILE])])[0]["content"]
        assert content == [{"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}]
    assert reads == [_PDF], "opened once, to see that it can be read: every request resends the history"


_UNREADABLE_NOTE = "[File q3.pdf (application/pdf) not attached: it can't be read and may be damaged.]"


@pytest.mark.parametrize(("row", "second"), [("default", _PDF_TEXT), ("openai", None)])
def test_a_user_pdf_read_that_runs_out_of_memory_is_read_again_next_time(monkeypatch, row, second):
    message_attachments._PDF_TEXTS.clear()
    real_open, calls = pdf_text.pdfplumber.open, []

    def out_of_memory_once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise MemoryError
        return real_open(*args, **kwargs)

    monkeypatch.setattr(pdf_text.pdfplumber, "open", out_of_memory_once)
    native = {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}

    first, then = (_input(row, [UserMessage(content=[_USER_FILE])])[0]["content"] for _ in range(2))

    assert first == [{"type": "input_text", "text": _UNREADABLE_NOTE}]
    assert then == [{"type": "input_text", "text": second} if second else native], "the failed read wasn't cached"


def test_a_damaged_user_pdf_becomes_a_note_on_every_request():
    message_attachments._PDF_TEXTS.clear()
    data_url = "data:application/pdf;base64," + base64.b64encode(damaged_pdf("The code is K7")).decode()
    damaged = {"type": "file", "file": {"filename": "q3.pdf", "file_data": data_url}}

    for _ in range(2):  # the history resends it with every request
        assert _input("default", [UserMessage(content=[damaged])])[0]["content"] == [
            {"type": "input_text", "text": _UNREADABLE_NOTE},
        ]


@pytest.mark.parametrize("row", ["openai", "chatgpt", "openrouter", "default"])
@pytest.mark.parametrize(
    "pdf",
    [pytest.param(cut_pdf("The code is K7"), id="cut_off"), pytest.param(fuzzed_pdf("The code is K7"), id="fuzzed")],
)
def test_a_user_pdf_that_cant_be_read_goes_as_a_note_on_every_row(monkeypatch, row, pdf):
    # Providers refuse it as they do a tool's ("badly formatted or corrupted"), and the history resends it.
    message_attachments._PDF_TEXTS.clear()
    reads = []
    monkeypatch.setattr(
        message_attachments, "extract_pdf_text", lambda content: reads.append(content) or extract_pdf_text(content)
    )
    data_url = "data:application/pdf;base64," + base64.b64encode(pdf).decode()
    chat_part = {"type": "file", "file": {"filename": "q3.pdf", "file_data": data_url}}
    responses_part = {"type": "input_file", "filename": "q3.pdf", "file_data": data_url}

    for part in (chat_part, responses_part, chat_part):
        assert _input(row, [UserMessage(content=[part])])[0]["content"] == [
            {"type": "input_text", "text": _UNREADABLE_NOTE},
        ]
    assert reads == [pdf], "opened once"


def test_a_user_pdf_that_isnt_base64_goes_as_a_note():
    part = {"type": "input_file", "filename": "q3.pdf", "file_data": "data:application/pdf;base64,@@@@"}

    assert _input("openai", [UserMessage(content=[part])])[0]["content"] == [
        {"type": "input_text", "text": _UNREADABLE_NOTE},
    ]


def test_a_scanned_user_pdf_still_goes_natively():
    scan_url = "data:application/pdf;base64," + base64.b64encode(tiny_pdf("")).decode()
    scan = {"type": "file", "file": {"filename": "scan.pdf", "file_data": scan_url}}

    assert _input("openai", [UserMessage(content=[scan])])[0]["content"] == [
        {"type": "input_file", "filename": "scan.pdf", "file_data": scan_url},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "sent"),
    [
        ("default", {"type": "input_text", "text": _PDF_TEXT}),
        ("openrouter", {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}),
    ],
)
@pytest.mark.parametrize("call", ["invoke", "stream"])
async def test_a_user_pdf_is_read_off_the_event_loop(fake_model_server, monkeypatch, row, sent, call):
    message_attachments._PDF_TEXTS.clear()
    threads = []
    monkeypatch.setattr(
        message_attachments,
        "extract_pdf_text",
        lambda content: threads.append(threading.get_ident()) or extract_pdf_text(content),
    )
    fake_model_server.add_reply(text="K7-QX2.")
    config = ModelClientConfig(api_key="sk-test", api_mode="responses", verify_ssl=False, **_ROWS[row])
    model = Model(config, ModelRequestConfig(model="gpt-test"))
    messages = [UserMessage(content=[{"type": "text", "text": "Read the code."}, _USER_FILE])]

    if call == "invoke":
        await model.invoke(messages)
    else:
        [chunk async for chunk in model.stream(messages)]

    assert threads, "the PDF was read"
    assert threading.get_ident() not in threads, "the PDF was read on the event loop"
    assert fake_model_server.requests[0].body["input"][0]["content"][1] == sent


_USER_AUDIO = {"type": "input_audio", "input_audio": {"data": _WAV, "format": "wav"}}
_USER_VIDEO = {"type": "video_url", "video_url": {"url": _VIDEO_URL}}
_AUDIO_TAKEN_NOTE = "[Audio attachment (audio/wav) not attached: this model can't take audio here.]"
_VIDEO_TAKEN_NOTE = "[Video attachment (video/mp4) not attached: this model can't take video here.]"
_VIDEO_LINKS_NOTE = "[Video attachment (video/mp4) not attached: only video links can be sent here, not base64.]"


@pytest.mark.parametrize(
    ("row", "model", "audio", "video"),
    [
        pytest.param(
            "openrouter", "google/gemini-3-flash",
            {"type": "input_audio", "input_audio": {"data": _WAV, "format": "wav"}},
            {"type": "input_video", "video_url": _VIDEO_URL},
            id="openrouter",
        ),
        pytest.param(
            "dashscope", "qwen3.8-omni-flash",
            {"type": "input_audio", "format": "wav", "data": f"data:audio/wav;base64,{_WAV}"},
            {"type": "input_text", "text": _VIDEO_LINKS_NOTE},
            id="qwen_omni",
        ),
        pytest.param(
            "dashscope", "qwen3.8-flash",
            {"type": "input_text", "text": _AUDIO_TAKEN_NOTE},
            {"type": "input_text", "text": _VIDEO_TAKEN_NOTE},
            id="qwen_without_omni",
        ),
        pytest.param(
            "dashscope", "qwen3.8-omni-plus",
            {"type": "input_text", "text": _AUDIO_TAKEN_NOTE},
            {"type": "input_text", "text": _VIDEO_TAKEN_NOTE},
            id="qwen_omni_not_listed",
        ),
        pytest.param(
            "minimax", "MiniMax-M4",
            {"type": "input_text", "text": _AUDIO_TAKEN_NOTE},
            {"type": "input_video", "video_url": _VIDEO_URL},
            id="minimax",
        ),
        pytest.param(
            "openai", "gpt-6.3-astra",
            {"type": "input_audio", "audio_url": f"data:audio/wav;base64,{_WAV}"},
            {"type": "input_text", "text": _VIDEO_TAKEN_NOTE},
            id="openai_astra",
        ),
        pytest.param(
            "openai", "gpt-test",
            {"type": "input_text", "text": _AUDIO_TAKEN_NOTE},
            {"type": "input_text", "text": _VIDEO_TAKEN_NOTE},
            id="openai",
        ),
        pytest.param(
            "chatgpt", "gpt-6.3-astra",
            {"type": "input_audio", "audio_url": f"data:audio/wav;base64,{_WAV}"},
            {"type": "input_text", "text": _VIDEO_TAKEN_NOTE},
            id="chatgpt_astra",
        ),
        pytest.param(
            "chatgpt", "gpt-5.6-luna",
            {"type": "input_text", "text": _AUDIO_TAKEN_NOTE},
            {"type": "input_text", "text": _VIDEO_TAKEN_NOTE},
            id="chatgpt",
        ),
    ],
)
def test_user_audio_and_video_go_natively_where_accepted_and_as_a_note_elsewhere(row, model, audio, video):
    content = [{"type": "text", "text": "What is said and shown?"}, _USER_AUDIO, _USER_VIDEO]

    assert _input(row, [UserMessage(content=content)], model=model)[0]["content"] == [
        {"type": "input_text", "text": "What is said and shown?"},
        audio,
        video,
    ]


def test_a_video_link_goes_as_it_is_to_qwen_omni():
    # DashScope's Responses page describes video_url only as "The URL of the video".
    link = {"type": "video_url", "video_url": {"url": "https://example.com/clip.mp4"}}

    assert _input("dashscope", [UserMessage(content=[link])], model="qwen3.8-omni-flash")[0]["content"] == [
        {"type": "input_video", "video_url": "https://example.com/clip.mp4"},
    ]


@pytest.mark.parametrize(
    ("row", "model"),
    [("openai", "gpt-6.3-astra"), ("chatgpt", "gpt-6.3-astra"), ("openrouter", "google/gemini-3-flash")],
)
def test_audio_links_get_a_note_where_only_base64_audio_is_taken(row, model):
    # OpenAI's audio_url takes only a data URL: "Remote URLs are not supported."
    link = {"type": "input_audio", "input_audio": {"audio_url": "https://example.com/memo.wav", "format": "wav"}}
    note = "[Audio attachment (audio/wav) not attached: only base64 audio can be sent here, not links.]"

    assert _input(row, [UserMessage(content=[link])], model=model)[0]["content"] == [
        {"type": "input_text", "text": note},
    ]


def test_user_audio_other_than_wav_or_mp3_gets_a_note():
    ogg = {"type": "input_audio", "input_audio": {"data": "T2dnUw==", "format": "ogg"}}
    note = "[Audio attachment (audio/ogg) not attached: only WAV and MP3 audio can be sent here.]"

    assert _input("openrouter", [UserMessage(content=[ogg])], model="google/gemini-3-flash")[0]["content"] == [
        {"type": "input_text", "text": note},
    ]


_ASTRA_ROWS = pytest.mark.parametrize("row", ["openai", "chatgpt"])


@_ASTRA_ROWS
@pytest.mark.parametrize(
    ("audio_format", "mime_type"),
    [("m4a", "audio/mp4"), ("webm", "audio/webm"), ("ogg", "audio/ogg"), ("mp3", "audio/mpeg")],
)
def test_gpt_astra_takes_the_audio_formats_openai_lists(row, audio_format, mime_type):
    # OpenAI's audio guide lists WAV, MP3, M4A, WebM, OGG and PCM, each sent with its media type.
    chat_part = {"type": "input_audio", "input_audio": {"data": "AAAA", "format": audio_format}}
    data_url = {"type": "input_audio", "input_audio": {"data": f"data:{mime_type};base64,AAAA"}}
    responses_part = {"type": "input_audio", "audio_url": f"data:{mime_type};base64,AAAA"}

    sent = _input(row, [UserMessage(content=[chat_part, data_url, responses_part])], model="gpt-6.3-astra")

    assert sent[0]["content"] == [{"type": "input_audio", "audio_url": f"data:{mime_type};base64,AAAA"}] * 3


_PCM_RATE_NOTE = (
    "[Audio attachment (audio/pcm) not attached: PCM audio needs its sample rate, from 8,000 to 48,000 Hz.]"
)


def _pcm(rate: Any) -> dict[str, Any]:
    pcm_format = {"type": "audio/pcm", "sample_rate": rate}
    return {"type": "input_audio", "audio_url": "data:audio/pcm;base64,AAAA", "format": pcm_format}


@_ASTRA_ROWS
def test_gpt_astra_takes_pcm_audio_with_its_sample_rate(row):
    # OpenAI's guide: "format.sample_rate to the recording's sample rate, an integer from 8,000 to 48,000 Hz".
    no_rate = {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "pcm"}}
    content = [_pcm(16000), _pcm(8000), _pcm(48000), no_rate]

    assert _input(row, [UserMessage(content=content)], model="gpt-6.3-astra")[0]["content"] == [
        _pcm(16000),
        _pcm(8000),
        _pcm(48000),
        {"type": "input_text", "text": _PCM_RATE_NOTE},
    ]


@pytest.mark.parametrize("rate", ["16000", True, 7999, 48001, 96000, 16000.0, None])
def test_pcm_audio_with_a_sample_rate_openai_doesnt_take_gets_a_note(rate):
    assert _input("chatgpt", [UserMessage(content=[_pcm(rate)])], model="gpt-6.3-astra")[0]["content"] == [
        {"type": "input_text", "text": _PCM_RATE_NOTE},
    ]


_WAV_URL = "data:audio/wav;base64,AAAA"


@_ASTRA_ROWS
@pytest.mark.parametrize(
    ("part", "sent"),
    [
        pytest.param(
            {"type": "input_audio", "audio_url": _WAV_URL, "format": {"type": "audio/x-wav"}},
            {"type": "input_audio", "audio_url": _WAV_URL, "format": {"type": "audio/wav"}},
            id="alias_type",
        ),
        pytest.param(
            {"type": "input_audio", "audio_url": _WAV_URL, "format": {"type": "audio/wav", "sample_rate": 22050}},
            {"type": "input_audio", "audio_url": _WAV_URL, "format": {"type": "audio/wav"}},
            id="rate_on_wav",
        ),
        pytest.param(
            {"type": "input_audio", "audio_url": _WAV_URL, "format": {"type": "audio/mpeg"}},
            {"type": "input_audio", "audio_url": _WAV_URL, "format": {"type": "audio/wav"}},
            id="object_disagrees_with_the_url",
        ),
        pytest.param(
            {"type": "input_audio", "audio_url": "data:audio/x-wav;base64,AAAA"},
            {"type": "input_audio", "audio_url": _WAV_URL},
            id="alias_url",
        ),
        pytest.param(
            {"type": "input_audio", "input_audio": {"data": "data:audio/mpeg;base64,AAAA", "format": "wav"}},
            {"type": "input_audio", "audio_url": "data:audio/mpeg;base64,AAAA"},
            id="name_disagrees_with_the_url",
        ),
        pytest.param(
            {"type": "input_audio", "file_id": "file-a1", "format": {"type": "audio/x-wav", "sample_rate": 22050}},
            {"type": "input_audio", "file_id": "file-a1", "format": {"type": "audio/wav"}},
            id="file_id",
        ),
    ],
)
def test_gpt_astra_gets_audio_typed_as_openai_names_it(row, part, sent):
    # The ChatGPT login refused each part as given (HTTP 400, 14 Dec): "Unsupported audio format", "Encoded
    # audio must not specify a sample rate", "The declared audio format does not match the source MIME type".
    # A data URL's own known type wins over the declared one, and only PCM keeps a sample rate.
    assert _input(row, [UserMessage(content=[part])], model="gpt-6.3-astra")[0]["content"] == [sent]


@_ASTRA_ROWS
def test_a_format_object_names_the_format_by_its_media_type(row):
    # OpenAI's objects for MP3 and M4A are audio/mpeg and audio/mp4, whose subtypes aren't the format names.
    mp3_by_id = {"type": "input_audio", "file_id": "file-a1", "format": {"type": "audio/mpeg"}}
    m4a = {"type": "input_audio", "input_audio": {"data": "AAAA", "format": {"type": "audio/mp4"}}}

    assert _input(row, [UserMessage(content=[mp3_by_id, m4a])], model="gpt-6.3-astra")[0]["content"] == [
        mp3_by_id,
        {"type": "input_audio", "audio_url": "data:audio/mp4;base64,AAAA", "format": {"type": "audio/mp4"}},
    ]


@pytest.mark.parametrize(
    ("part", "sent"),
    [
        pytest.param({"type": "input_audio", "audio_url": _WAV_URL}, {"data": "AAAA", "format": "wav"}, id="wav"),
        pytest.param(
            {"type": "input_audio", "audio_url": "data:audio/mpeg;base64,AAAA", "format": {"type": "audio/mpeg"}},
            {"data": "AAAA", "format": "mp3"},
            id="mp3_with_its_format",
        ),
        pytest.param(
            {"type": "input_audio", "audio_url": _WAV_URL, "format": {"type": "audio/mpeg"}},
            {"data": "AAAA", "format": "wav"},
            id="format_disagrees_with_the_url",
        ),
        pytest.param(
            {"type": "input_audio", "input_audio": {"audio_url": "data:audio/x-wav;base64,AAAA", "format": "wav"}},
            {"data": "AAAA", "format": "wav"},
            id="chat_shape_alias",
        ),
    ],
)
def test_openai_audio_data_urls_go_to_openrouter_in_its_own_shape(part, sent):
    # OpenRouter takes base64 audio as input_audio's data and format; OpenAI's audio_url holds the same base64.
    assert _input("openrouter", [UserMessage(content=[part])], model="google/gemini-3-flash")[0]["content"] == [
        {"type": "input_audio", "input_audio": sent},
    ]


def test_an_openai_audio_link_still_gets_a_note_on_openrouter():
    # Only a data URL's base64 goes as input_audio's data, not what follows a comma in a link.
    wav = {"type": "audio/wav"}
    link = {"type": "input_audio", "audio_url": "https://example.com/memo.wav?part=1,2", "format": wav}
    note = "[Audio attachment (audio/wav) not attached: only base64 audio can be sent here, not links.]"

    assert _input("openrouter", [UserMessage(content=[link])], model="google/gemini-3-flash")[0]["content"] == [
        {"type": "input_text", "text": note},
    ]


def test_a_data_url_type_wins_over_the_format_name_on_other_rows():
    part = {"type": "input_audio", "input_audio": {"data": "data:audio/mpeg;base64,AAAA", "format": "wav"}}

    assert _input("openrouter", [UserMessage(content=[part])], model="google/gemini-3-flash")[0]["content"] == [
        {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "mp3"}},
    ]


@pytest.mark.parametrize(
    ("row", "model", "part", "sent"),
    [
        pytest.param(
            "openai", "gpt-6.3-astra",
            {"type": "input_audio", "input_audio": {"data": f"{_OCTET}AAAA", "format": "wav"}},
            {"type": "input_audio", "audio_url": _WAV_URL},
            id="octet_stream_data",
        ),
        pytest.param(
            "chatgpt", "gpt-6.3-astra",
            {"type": "input_audio", "audio_url": f"{_OCTET}AAAA", "format": {"type": "audio/mpeg"}},
            {"type": "input_audio", "audio_url": "data:audio/mpeg;base64,AAAA", "format": {"type": "audio/mpeg"}},
            id="octet_stream_audio_url",
        ),
        pytest.param(
            "chatgpt", "gpt-6.3-astra",
            {"type": "input_audio", "input_audio": {"data": "data:audio/x-unknown;base64,AAAA", "format": "mp3"}},
            {"type": "input_audio", "audio_url": "data:audio/mpeg;base64,AAAA"},
            id="unknown_type",
        ),
        pytest.param(
            "openrouter", "google/gemini-3-flash",
            {"type": "input_audio", "audio_url": f"{_OCTET}AAAA", "format": {"type": "audio/wav"}},
            {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}},
            id="octet_stream_on_openrouter",
        ),
    ],
)
def test_an_untyped_audio_data_url_keeps_the_declared_format(row, model, part, sent):
    # Only a known audio type in the data URL wins; application/octet-stream or an unknown one says nothing.
    assert _input(row, [UserMessage(content=[part])], model=model)[0]["content"] == [sent]


@_ASTRA_ROWS
def test_gpt_astra_takes_audio_given_by_a_file_id(row):
    # OpenAI documents {"type": "input_audio", "file_id": "file-abc123"}; the file has its own type.
    by_id = {"type": "input_audio", "file_id": "file-a1"}
    chat_by_id = {"type": "input_audio", "input_audio": {"file_id": "file-a1", "format": "wav"}}
    pcm_by_id = {"type": "input_audio", "file_id": "file-a1", "format": {"type": "audio/pcm", "sample_rate": 8000}}

    assert _input(row, [UserMessage(content=[by_id, chat_by_id, pcm_by_id])], model="gpt-6.3-astra")[0]["content"] == [
        by_id,
        by_id,
        pcm_by_id,
    ]


_FLAC = {"type": "input_audio", "audio_url": "data:audio/flac;base64,AAAA", "format": {"type": "audio/flac"}}
_M4A = {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "m4a"}}
_OGG = {"type": "input_audio", "input_audio": {"data": "data:audio/ogg;base64,AAAA"}}


_OPENAI_FORMATS_ONLY = "only WAV, MP3, M4A, WebM, OGG and PCM audio can be sent here."


@pytest.mark.parametrize(
    ("row", "model", "part", "note"),
    [
        ("openai", "gpt-6.3-astra", _FLAC, f"[Audio attachment (audio/flac) not attached: {_OPENAI_FORMATS_ONLY}]"),
        ("openai", "gpt-test", _M4A, "[Audio attachment (audio/mp4) not attached: this model can't take audio here.]"),
        ("openrouter", "google/gemini-3-flash", _M4A,
         "[Audio attachment (audio/mp4) not attached: only WAV and MP3 audio can be sent here.]"),
        ("dashscope", "qwen3.8-omni-flash", _OGG,
         "[Audio attachment (audio/ogg) not attached: only WAV and MP3 audio can be sent here.]"),
    ],
)
def test_audio_in_other_formats_still_gets_a_note(row, model, part, note):
    # Only OpenAI's audio_url takes OpenAI's other formats; other models still can't take audio.
    assert _input(row, [UserMessage(content=[part])], model=model)[0]["content"] == [
        {"type": "input_text", "text": note},
    ]


@pytest.mark.parametrize(
    ("row", "model"), [("openrouter", "google/gemini-3-flash"), ("dashscope", "qwen3.8-omni-flash")]
)
def test_audio_given_by_a_file_id_gets_a_note_where_only_openai_takes_it(row, model):
    by_id = {"type": "input_audio", "input_audio": {"file_id": "file-a1", "format": "wav"}}
    note = "[Audio attachment (audio/wav) not attached: audio given by a file ID can't be sent here.]"

    assert _input(row, [UserMessage(content=[by_id])], model=model)[0]["content"] == [
        {"type": "input_text", "text": note},
    ]


def test_user_audio_without_data_or_link_gets_a_note():
    empty = {"type": "input_audio", "input_audio": {"format": "wav"}}
    note = "[Audio attachment (audio/wav) not attached: it holds no audio data or link.]"

    assert _input("dashscope", [UserMessage(content=[empty])], model="qwen3.8-omni-flash")[0]["content"] == [
        {"type": "input_text", "text": note},
    ]


_CAT = "https://example.com/cat.png"


@pytest.mark.parametrize(
    "part",
    [
        pytest.param({"type": "image_url", "image_url": {"url": _CAT}}, id="image_url"),
        pytest.param({"type": "input_image", "image_url": _CAT}, id="input_image"),
        pytest.param({"type": "image", "source": {"type": "url", "url": _CAT}}, id="image_source"),
        pytest.param({"type": "image", "data_url": _CAT}, id="image_data_url"),
    ],
)
def test_image_links_become_a_note_where_only_base64_images_are_taken(part):
    assert _input("moonshot", [UserMessage(content=[part])])[0]["content"] == [
        {"type": "input_text", "text": "[Image not attached: this model takes only base64 images, not links.]"},
    ]
    assert _input("openai", [UserMessage(content=[part])])[0]["content"] == [{"type": "input_image", "image_url": _CAT}]


@pytest.mark.parametrize(
    ("row", "file_bytes", "request_file_bytes", "media_chars"),
    [
        ("openai", 50_000_000, 50_000_000, 50 * 1_048_576),
        ("chatgpt", 50_000_000, 50_000_000, 50 * 1_048_576),
        ("zhipu", 50_000_000, None, None),
        ("dashscope", None, None, 10_000_000),
        ("minimax", None, None, 66_666_666),
    ],
)
def test_rows_carry_their_documented_attachment_limits(row, file_bytes, request_file_bytes, media_chars):
    limits = _plan(row).rules.attachment_limits

    assert (limits.max_file_bytes, limits.max_request_file_bytes, limits.max_media_data_url_chars) == (
        file_bytes, request_file_bytes, media_chars,
    )
    assert _plan("openrouter").rules.attachment_limits is None, "OpenRouter documents none"


_OVER_LIMIT = "it's over this model's size limit for files"


@pytest.mark.parametrize(("limit", "native"), [(len(_PDF), True), (len(_PDF) - 1, False)])
def test_a_tool_pdf_over_the_row_limit_stays_text_saying_why(limit, native):
    output = _input("openai", _tool_turn(), limits=AttachmentLimits(max_file_bytes=limit))[-1]["output"]

    if native:
        assert output[-1] == {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}
    else:
        over = _PDF_TEXT.replace("this model can't take files here", _OVER_LIMIT)
        assert output == f"Report fetched.\n\n{over}\n\n{_AUDIO_NOTE}"


@pytest.mark.parametrize("row", ["openai", "zhipu"])
def test_a_user_pdf_over_the_row_limit_goes_as_its_text(row):
    content = _input(row, [UserMessage(content=[_USER_FILE])], limits=AttachmentLimits(max_file_bytes=len(_PDF) - 1))

    assert content[0]["content"] == [
        {"type": "input_text", "text": _PDF_TEXT.replace("this model can't take files here", _OVER_LIMIT)},
    ]


def _pdf_turn(call_id: str, pdf: bytes = _PDF, path: str = "/data/q3.pdf") -> list:
    """A model step that read a report, with the PDF stored as ReActAgent stores it."""
    report = make_tool_attachment(pdf, source="reports", source_path=path)
    message = ToolMessage(content="Report fetched.", tool_call_id=call_id)
    add_tool_attachments(message, tool_output_with_attachments("Report fetched.", [report]))
    call = ToolCall(id=call_id, type="function", name="fetch_report", arguments="{}")
    return [AssistantMessage(content="", tool_calls=[call]), message]


_NATIVE_PDF = {"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}


@pytest.mark.parametrize(("request_limit", "as_text"), [(3 * len(_PDF), 0), (3 * len(_PDF) - 1, 1)])
def test_files_over_the_request_limit_go_as_their_text_oldest_first(request_limit, as_text):
    # OpenAI: "The combined limit across all files in the request is 50 MB." Three PDFs, each at
    # the limit for one file: the newest go natively while they fit, the older ones as their text.
    messages = [UserMessage(content="Fetch the report three times."), *_pdf_turn("call_1"), *_pdf_turn("call_2"),
                *_pdf_turn("call_3")]
    limits = AttachmentLimits(max_file_bytes=len(_PDF), max_request_file_bytes=request_limit)
    over = _PDF_TEXT.replace("this model can't take files here", _OVER_LIMIT)

    outputs = [item["output"] for item in _input("openai", messages, limits=limits)[1:]]

    assert outputs[:as_text] == [f"Report fetched.\n\n{over}"] * as_text
    assert [output[-1] for output in outputs[as_text:]] == [_NATIVE_PDF] * (3 - as_text)


def test_the_newest_files_are_kept_first_whatever_their_size():
    older = tiny_pdf("An older and longer report. " * 40)
    messages = [UserMessage(content="Compare the reports."), *_pdf_turn("call_1", older, "/data/q2.pdf"),
                *_pdf_turn("call_2"), *_pdf_turn("call_3")]

    limits = AttachmentLimits(max_request_file_bytes=len(older))

    outputs = [item["output"] for item in _input("openai", messages, limits=limits)[1:]]

    assert outputs[0].startswith(f"Report fetched.\n\n[File q2.pdf (application/pdf) shown as its text: {_OVER_LIMIT}")
    assert [output[-1] for output in outputs[1:]] == [_NATIVE_PDF] * 2


def test_a_user_pdf_counts_in_the_request_limit():
    messages = [UserMessage(content=[_USER_FILE]), *_pdf_turn("call_1"), *_pdf_turn("call_2")]
    limits = AttachmentLimits(max_request_file_bytes=2 * len(_PDF))

    sent = _input("openai", messages, limits=limits)

    over = _PDF_TEXT.replace("this model can't take files here", _OVER_LIMIT)
    assert sent[0]["content"] == [{"type": "input_text", "text": over}]
    assert [item["output"][-1] for item in sent[1:]] == [_NATIVE_PDF] * 2
    # A row that takes no files sends its text anyway, without counting it against the limit.
    no_files = _input("default", [UserMessage(content=[_USER_FILE])], limits=AttachmentLimits(max_request_file_bytes=1))
    assert no_files[0]["content"] == [{"type": "input_text", "text": _PDF_TEXT}]


def test_a_user_pdf_that_cant_be_read_doesnt_count_in_the_request_limit():
    cut_url = "data:application/pdf;base64," + base64.b64encode(cut_pdf("The code is K7")).decode()
    cut = {"type": "file", "file": {"filename": "q3.pdf", "file_data": cut_url}}
    messages = [UserMessage(content=[_USER_FILE]), UserMessage(content=[cut])]

    sent = _input("openai", messages, limits=AttachmentLimits(max_request_file_bytes=len(_PDF)))

    assert [message["content"] for message in sent] == [
        [{"type": "input_file", "filename": "q3.pdf", "file_data": _PDF_URL}],
        [{"type": "input_text", "text": _UNREADABLE_NOTE}],
    ]


def _video_steps(count: int) -> list:
    """``count`` model steps on MiniMax, each a tool call that returned an MP4, stored as ReActAgent stores it."""
    steps = []
    for index in range(1, count + 1):
        clip = make_tool_attachment(_VIDEO_URL, source="camera", source_path=f"clip{index}.mp4")
        message = ToolMessage(content="Recorded.", tool_call_id=f"call_{index}")
        add_tool_attachments(
            message, tool_output_with_attachments("Recorded.", [clip]), keep=_plan("minimax", "MiniMax-M4").rules
        )
        call = ToolCall(id=f"call_{index}", type="function", name="record", arguments="{}")
        steps += [AssistantMessage(content="", tool_calls=[call]), message]
    return steps


_NEWER_VIDEOS = "newer videos use up this model's limit for one request"
_NATIVE_VIDEO = {"type": "input_video", "video_url": _VIDEO_URL}


def test_minimax_carries_its_documented_video_limits_for_one_request():
    limits = _plan("minimax").rules.attachment_limits

    assert (limits.max_request_videos, limits.max_request_video_chars) == (20, 96_000_000)
    assert _plan("openai").rules.attachment_limits.max_request_videos is None


def test_minimax_gets_its_newest_20_videos_and_an_older_tool_video_gets_a_note():
    # MiniMax: "Up to 200 images and 20 videos across all `input` in one request, including previous turns".
    messages = [UserMessage(content="Record it 21 times."), *_video_steps(21)]

    outputs = [item["output"] for item in _input("minimax", messages, "MiniMax-M4")[1:]]

    assert outputs[0] == f"Recorded.\n\n[Video clip1.mp4 (video/mp4) not attached: {_NEWER_VIDEOS}.]"
    assert [output[-1] for output in outputs[1:]] == [_NATIVE_VIDEO] * 20


@pytest.mark.parametrize(
    ("share", "notes"),
    [
        pytest.param(2 * len(_VIDEO_URL), 0, id="at_the_share"),
        pytest.param(2 * len(_VIDEO_URL) - 1, 1, id="one_char_over"),
    ],
)
def test_minimaxs_videos_keep_to_their_share_of_the_request_body(share, notes):
    # MiniMax's request body is at most 128 MB, and its videos' data URLs get three quarters of it.
    messages = [UserMessage(content="Record it twice."), *_video_steps(2)]
    limits = AttachmentLimits(max_request_video_chars=share)

    outputs = [item["output"] for item in _input("minimax", messages, "MiniMax-M4", limits)[1:]]

    assert outputs[:notes] == [f"Recorded.\n\n[Video clip1.mp4 (video/mp4) not attached: {_NEWER_VIDEOS}.]"] * notes
    assert [output[-1] for output in outputs[notes:]] == [_NATIVE_VIDEO] * (2 - notes)


def test_a_tool_video_over_its_own_size_limit_doesnt_count_in_minimaxs_limits_for_one_request():
    big_url = "data:video/mp4;base64," + base64.b64encode(b"\x00\x00\x00\x18ftypmp42" + bytes(40)).decode()
    messages = [UserMessage(content="Record it twice."), *_video_steps(1)]
    clip = make_tool_attachment(big_url, source="camera", source_path="big.mp4")
    big = ToolMessage(content="Recorded.", tool_call_id="call_2")
    rules = _plan("minimax", "MiniMax-M4").rules
    add_tool_attachments(big, tool_output_with_attachments("Recorded.", [clip]), keep=rules)
    call = ToolCall(id="call_2", type="function", name="record", arguments="{}")
    messages += [AssistantMessage(content="", tool_calls=[call]), big]
    limits = AttachmentLimits(max_media_data_url_chars=len(_VIDEO_URL), max_request_video_chars=len(_VIDEO_URL))

    outputs = [item["output"] for item in _input("minimax", messages, "MiniMax-M4", limits)[1:]]

    # The newer video gets its own note, and the older one still goes: the newer one used none of the share.
    assert outputs[0][-1] == _NATIVE_VIDEO
    assert outputs[1] == (
        "Recorded.\n\n[Video big.mp4 (video/mp4) not attached: it's over this model's size limit for video.]"
    )


def test_a_users_video_over_its_own_size_limit_doesnt_count_in_minimaxs_limits_for_one_request():
    big_url = "data:video/mp4;base64," + base64.b64encode(b"\x00\x00\x00\x18ftypmp42" + bytes(40)).decode()
    messages = [UserMessage(content="Record it."), *_video_steps(1)]
    messages.append(UserMessage(content=[{"type": "video_url", "video_url": {"url": big_url}}]))
    limits = AttachmentLimits(max_media_data_url_chars=len(_VIDEO_URL), max_request_video_chars=len(_VIDEO_URL))

    sent = _input("minimax", messages, "MiniMax-M4", limits)

    # The user's newer video gets its own note, and the tool's older one still goes: the newer used none of the share.
    assert sent[1]["output"][-1] == _NATIVE_VIDEO
    note = "[Video attachment (video/mp4) not attached: it's over this model's size limit for video.]"
    assert sent[2]["content"] == [{"type": "input_text", "text": note}]


def test_a_users_videos_count_in_minimaxs_limits_for_one_request():
    link = {"type": "input_video", "video_url": "https://example.test/cat.mp4"}
    messages = [UserMessage(content=[link]), *_video_steps(1), UserMessage(content=[_USER_VIDEO])]

    sent = _input("minimax", messages, "MiniMax-M4", AttachmentLimits(max_request_videos=2))

    assert sent[0]["content"] == [
        {"type": "input_text", "text": f"[Video attachment (unknown type) not attached: {_NEWER_VIDEOS}.]"},
    ]
    assert sent[1]["output"][-1] == _NATIVE_VIDEO
    assert sent[2]["content"] == [_NATIVE_VIDEO]


_AUDIO_URL = f"data:audio/wav;base64,{_WAV}"
_USER_AUDIO_URL = {"type": "input_audio", "input_audio": {"audio_url": _AUDIO_URL, "format": "wav"}}


def test_user_audio_and_video_over_the_row_limit_get_a_note():
    limits = AttachmentLimits(max_media_data_url_chars=len(_VIDEO_URL) - 1)
    audio = _input("dashscope", [UserMessage(content=[_USER_AUDIO, _USER_AUDIO_URL])], "qwen3.8-omni-flash", limits)
    openai_audio = _input("openai", [UserMessage(content=[_USER_AUDIO])], "gpt-6.3-astra", limits)
    video = _input("openrouter", [UserMessage(content=[_USER_VIDEO])], "google/gemini-3-flash", limits)
    audio_note = "[Audio attachment (audio/wav) not attached: it's over this model's size limit for audio.]"

    assert audio[0]["content"] == [{"type": "input_text", "text": audio_note}] * 2
    assert openai_audio[0]["content"] == [{"type": "input_text", "text": audio_note}]
    assert video[0]["content"] == [
        {"type": "input_text", "text": "[Video attachment (video/mp4) not attached: "
                                       "it's over this model's size limit for video.]"},
    ]


@pytest.mark.parametrize(
    ("row", "model", "part", "size", "sent"),
    [
        pytest.param("dashscope", "qwen3.8-omni-flash", _USER_AUDIO, len(_AUDIO_URL),
                     {"type": "input_audio", "format": "wav", "data": _AUDIO_URL}, id="audio"),
        pytest.param("dashscope", "qwen3.8-omni-flash", _USER_AUDIO_URL, len(_AUDIO_URL),
                     {"type": "input_audio", "format": "wav", "audio_url": _AUDIO_URL}, id="audio_url"),
        pytest.param("openai", "gpt-6.3-astra", _USER_AUDIO_URL, len(_AUDIO_URL),
                     {"type": "input_audio", "audio_url": _AUDIO_URL}, id="openai_audio_url"),
        pytest.param("openrouter", "google/gemini-3-flash", _USER_VIDEO, len(_VIDEO_URL),
                     {"type": "input_video", "video_url": _VIDEO_URL}, id="video"),
    ],
)
def test_user_audio_and_video_at_the_row_limit_go_natively(row, model, part, size, sent):
    limits = AttachmentLimits(max_media_data_url_chars=size)

    assert _input(row, [UserMessage(content=[part])], model, limits)[0]["content"] == [sent]


@_LINE_BREAKS
@pytest.mark.parametrize(
    ("row", "model", "sent"),
    [
        ("openai", "gpt-6.3-astra", {"type": "input_audio", "audio_url": _AUDIO_URL}),
        ("chatgpt", "gpt-6.3-astra", {"type": "input_audio", "audio_url": _AUDIO_URL}),
        ("openrouter", "google/gemini-3-flash", _USER_AUDIO),  # OpenRouter's own shape
        ("dashscope", "qwen3.8-omni-flash", {"type": "input_audio", "format": "wav", "data": _AUDIO_URL}),
    ],
)
def test_audio_base64_in_lines_goes_without_its_line_breaks(row, model, sent, line_break):
    # A WAV in base64.encodebytes lines was refused by the ChatGPT login and by OpenRouter (HTTP 400,
    # "Invalid audio URL. Expected a raw base64 data URL…").
    bare = {"type": "input_audio", "input_audio": {"data": _in_lines(_WAV, line_break), "format": "wav"}}
    data_url = {"type": "input_audio", "input_audio": {"data": "data:audio/wav;base64," + _in_lines(_WAV, line_break)}}

    assert _input(row, [UserMessage(content=[bare, data_url])], model=model)[0]["content"] == [sent, sent]


@_LINE_BREAKS
@pytest.mark.parametrize(
    ("row", "model", "sent"),
    [
        ("openai", "gpt-6.3-astra", {"type": "input_audio", "audio_url": _AUDIO_URL}),
        ("chatgpt", "gpt-6.3-astra", {"type": "input_audio", "audio_url": _AUDIO_URL}),
        ("openrouter", "google/gemini-3-flash", _USER_AUDIO),
        ("dashscope", "qwen3.8-omni-flash", {"type": "input_audio", "format": "wav", "audio_url": _AUDIO_URL}),
    ],
)
def test_an_audio_data_url_in_lines_goes_without_its_line_breaks(row, model, sent, line_break):
    part = {"type": "input_audio", "audio_url": "data:audio/wav;base64," + _in_lines(_WAV, line_break)}

    assert _input(row, [UserMessage(content=[part])], model=model)[0]["content"] == [sent]


@_LINE_BREAKS
@pytest.mark.parametrize(("row", "model"), [("openrouter", "google/gemini-3-flash"), ("minimax", "MiniMax-M4")])
def test_a_video_data_url_in_lines_goes_without_its_line_breaks(row, model, line_break):
    # Sent as audio and files are, which OpenAI refuses in lines; its size is measured without them too.
    in_lines = "data:video/mp4;base64," + _in_lines(_VIDEO_URL.partition(",")[2], line_break)
    parts = [{"type": "video_url", "video_url": {"url": in_lines}}, {"type": "input_video", "video_url": in_lines}]
    limits = AttachmentLimits(max_media_data_url_chars=len(_VIDEO_URL))

    sent = _input(row, [UserMessage(content=parts)], model, limits)[0]["content"]

    assert sent == [{"type": "input_video", "video_url": _VIDEO_URL}] * 2


def test_a_request_is_built_off_the_loop_only_when_a_user_message_has_a_file():
    assert reads_user_files([UserMessage(content=[_USER_FILE])]), "its PDF is opened on every row"
    assert reads_user_files([{"role": "user", "content": [{"type": "input_file", "file_id": "file-q3"}]}])
    assert not reads_user_files([UserMessage(content=[_USER_AUDIO]), AssistantMessage(content="Heard it.")])
