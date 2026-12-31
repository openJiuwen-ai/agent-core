# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the helpers tools use to hand images, files, audio and video to the model."""

from __future__ import annotations

import base64
import codecs
import sys

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.tool import make_tool_attachment, make_tool_image, tool_output_with_attachments
from openjiuwen.core.foundation.tool import file_text, pdf_text
from openjiuwen.core.foundation.tool.attachments import attachment_fallback, tool_result_attachments
from openjiuwen.core.foundation.tool.file_text import DOCX_TYPE, XLSX_TYPE, extract_file_text, is_text_type
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent
from tests.unit_tests.fixtures.tiny_office import tiny_docx, tiny_xlsx
from tests.unit_tests.fixtures.tiny_pdf import PDF_DAMAGE, cut_pdf, damaged_pdf, fuzzed_pdf, tiny_pdf

# A 1x1 PNG.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGD4DwABBAEAwS2OUAAAAABJRU5ErkJggg=="
)
_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(_PNG).decode()


@pytest.mark.parametrize(
    "image",
    [_PNG, base64.b64encode(_PNG).decode(), _PNG_DATA_URL],
    ids=["bytes", "base64", "data_url"],
)
def test_make_tool_image_builds_the_item_the_agent_reads(image):
    item = make_tool_image(image, source="chart", source_path="sales.png", keep_in_context=False)
    output = tool_output_with_attachments("Chart drawn.", [item], rows=12)

    assert item == {
        "type": "image",
        "source": "chart",
        "source_path": "sales.png",
        "mime_type": "image/png",
        "data_url": _PNG_DATA_URL,
        "keep_in_context": False,
    }
    assert output.success is True
    assert output.data == {"content": "Chart drawn.", "rows": 12, "multimodal": [item]}
    assert ReActAgent._iter_multimodal_image_items(output) == [item]


@pytest.mark.parametrize(
    "image",
    [base64.encodebytes(_PNG).decode(), _PNG_DATA_URL[:40] + "\n" + _PNG_DATA_URL[40:] + "\n"],
    ids=["base64_lines", "data_url_lines"],
)
def test_make_tool_image_removes_line_breaks(image):
    assert "\n" in image.strip(), "a line break inside the text"
    assert make_tool_image(image)["data_url"] == _PNG_DATA_URL


def test_images_given_as_a_multimodal_field_are_refused():
    item = {"type": "image", "data_url": "not checked"}

    with pytest.raises(BaseError, match="attachments"):
        tool_output_with_attachments("Chart drawn.", [], multimodal=[item])


# The start of a WAV file and of an MP4 file: enough to recognise each.
_WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(20)
_MP4 = b"\x00\x00\x00\x18ftypmp42" + bytes(20)


def test_make_tool_attachment_builds_file_audio_and_video_items():
    pdf = tiny_pdf("The code is K7-QX2")
    # base64 in lines, as base64.encodebytes gives it: the line breaks go, as for images.
    report = make_tool_attachment(base64.encodebytes(pdf).decode(), source="reports", source_path="/data/q3.pdf")
    clip = make_tool_attachment(base64.b64encode(_WAV).decode(), source="mcp", source_path="say")
    video = make_tool_attachment("data:video/mp4;base64," + base64.b64encode(_MP4).decode(), filename="demo.mp4")
    picture = make_tool_attachment(_PNG, source="chart", source_path="sales.png")
    output = tool_output_with_attachments("Done.", [report, clip, video, picture])

    assert report == {
        "type": "file",
        "source": "reports",
        "source_path": "/data/q3.pdf",
        "mime_type": "application/pdf",
        "filename": "q3.pdf",
        "data_url": "data:application/pdf;base64," + base64.b64encode(pdf).decode(),
        "text": "## Page 1\nThe code is K7-QX2",
    }
    assert (clip["type"], clip["mime_type"], clip["filename"]) == ("audio", "audio/wav", "say.wav")
    assert (video["type"], video["mime_type"], video["filename"]) == ("video", "video/mp4", "demo.mp4")
    assert picture == make_tool_image(_PNG, source="chart", source_path="sales.png")
    assert output.data["multimodal"] == [report, clip, video, picture]
    assert tool_result_attachments(output) == [report, clip, video]
    assert ReActAgent._iter_multimodal_image_items(output) == [picture]


@pytest.mark.parametrize(
    ("item", "fallback"),
    [
        pytest.param(
            {"type": "file", "filename": "q3.pdf", "mime_type": "application/pdf", "text": "## Page 1\nK7"},
            "[File q3.pdf (application/pdf) shown as its text: this model can't take files here.]\n## Page 1\nK7",
            id="pdf_with_text",
        ),
        pytest.param(
            {"type": "file", "filename": "scan.pdf", "mime_type": "application/pdf"},
            "[File scan.pdf (application/pdf) not attached: this model can't take files here, "
            "and it has no text to show.]",
            id="file_without_text",
        ),
        pytest.param(
            {"type": "audio", "filename": "say.wav", "mime_type": "audio/wav"},
            "[Audio say.wav (audio/wav) not attached: this model can't take audio here.]",
            id="audio",
        ),
        pytest.param(
            {"type": "video", "filename": "demo.mp4", "mime_type": "video/mp4"},
            "[Video demo.mp4 (video/mp4) not attached: this model can't take video here.]",
            id="video",
        ),
    ],
)
def test_attachments_the_model_cant_take_become_their_text_or_a_note(item, fallback):
    assert attachment_fallback(item) == fallback


def test_a_pdf_without_text_such_as_a_scan_gets_the_note():
    report = make_tool_attachment(tiny_pdf(""), source_path="/data/scan.pdf")

    assert "text" not in report and "unreadable" not in report, "it opens, so it can go natively"
    assert attachment_fallback(report) == (
        "[File scan.pdf (application/pdf) not attached: this model can't take files here, and it has no text to show.]"
    )


_UNREADABLE_PDFS = {
    **{damage: damaged_pdf("The code is K7", damage) for damage in PDF_DAMAGE},
    "cut_off": cut_pdf("The code is K7"),
    "fuzzed": fuzzed_pdf("The code is K7"),
    "no_pages": fuzzed_pdf("The code is K7", seed=1),
}


@pytest.mark.parametrize("damage", sorted(_UNREADABLE_PDFS))
def test_a_pdf_that_cant_be_read_is_marked_and_gets_its_own_note(damage):
    report = make_tool_attachment(_UNREADABLE_PDFS[damage], source_path="/data/q3.pdf")

    assert report["unreadable"] is True and "text" not in report
    assert attachment_fallback(report) == (
        "[File q3.pdf (application/pdf) not attached: it can't be read and may be damaged.]"
    )


class _Log:
    def __init__(self):
        self.warnings = []

    def warning(self, message, *args):
        self.warnings.append(message % args)


@pytest.mark.parametrize(
    ("damage", "why"),
    [("cut_off", "can't be read (PdfminerException)"), ("no_pages", "has no pages")],
)
def test_a_pdf_that_cant_be_read_is_logged_once_as_a_warning_without_its_content(monkeypatch, damage, why):
    log = _Log()
    monkeypatch.setattr(pdf_text, "logger", log)
    pdf = _UNREADABLE_PDFS[damage]

    make_tool_attachment(pdf, source_path="/data/q3.pdf")

    assert log.warnings == [f"A PDF of {len(pdf)} bytes {why}; a note goes in its place"]


def test_a_pdf_read_that_runs_out_of_memory_gets_the_note(monkeypatch):
    def out_of_memory(*_args, **_kwargs):
        raise MemoryError

    log = _Log()
    monkeypatch.setattr(pdf_text, "logger", log)
    monkeypatch.setattr(pdf_text.pdfplumber, "open", out_of_memory)
    pdf = tiny_pdf("The code is K7")

    report = make_tool_attachment(pdf, source_path="/data/q3.pdf")

    assert report["unreadable"] is True
    assert log.warnings == [f"A PDF of {len(pdf)} bytes can't be read (MemoryError); a note goes in its place"]


@pytest.mark.parametrize(
    ("data", "mime_type", "text"),
    [
        pytest.param("\ufeffThe code is 7589".encode(), "text/plain", "The code is 7589", id="text_with_a_bom"),
        pytest.param("The code is 7589".encode("utf-16"), "text/plain", "The code is 7589", id="utf16_with_a_bom"),
        pytest.param(
            codecs.BOM_UTF16_BE + "The code is 7589".encode("utf-16-be"), "text/plain", "The code is 7589",
            id="utf16_big_endian_with_a_bom",
        ),
        pytest.param(b"name,code\nmain,7589", "text/csv", "name,code\nmain,7589", id="csv"),
        pytest.param(
            b"name,code\r\nmain,7589\r\n", "text/csv", "name,code\r\nmain,7589", id="csv_ending_in_a_line_break"
        ),
        pytest.param(b'{"code": 7589}', "application/json", '{"code": 7589}', id="json"),
        pytest.param(b"code: 7589", "application/x-yaml", "code: 7589", id="yaml"),
        pytest.param(
            tiny_docx("7589"),
            DOCX_TYPE,
            "## Codes\n\nThe code is 7589\n\n| name | code |\n| --- | --- |\n| main | 7589 |",
            id="docx",
        ),
        pytest.param(
            tiny_xlsx("7589"), XLSX_TYPE, "## Codes\n| name | code |\n| --- | --- |\n| main | 7589 |", id="xlsx"
        ),
    ],
)
def test_text_word_and_excel_files_carry_their_text(data, mime_type, text):
    item = make_tool_attachment(data, mime_type=mime_type, source_path="/data/codes")

    assert item["text"] == text
    assert attachment_fallback(item).endswith(f"shown as its text: this model can't take files here.]\n{text}")


@pytest.mark.parametrize(
    ("data", "mime_type"),
    [
        pytest.param(b"PK\x03\x04", "application/zip", id="no_reader_for_the_type"),
        pytest.param(b"PK\x03\x04", "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                     id="pptx"),
    ],
)
def test_other_files_have_no_text_and_get_the_note(data, mime_type):
    item = make_tool_attachment(data, mime_type=mime_type, source_path="/data/codes")

    assert "text" not in item and "unreadable" not in item, "it still goes natively where its type is taken"
    assert attachment_fallback(item).endswith("this model can't take files here, and it has no text to show.]")


def test_text_given_by_the_tool_is_kept_over_the_files_own():
    item = make_tool_attachment(b"name,code\nmain,7589", mime_type="text/csv", text="One row: main, 7589.")

    assert item["text"] == "One row: main, 7589."


def test_text_given_by_the_tool_is_ignored_when_there_are_no_bytes():
    item = make_tool_attachment(b"", mime_type="text/csv", filename="codes", text="One row: main, 7589.")

    assert "text" not in item
    assert attachment_fallback(item) == "[File codes (text/csv) not attached: it's empty.]"


@pytest.mark.parametrize(
    ("data", "mime_type", "error"),
    [
        pytest.param(b"name,code\ncaf\xe9,7589", "text/csv", "UnicodeDecodeError", id="latin1_csv"),
        pytest.param(b"PK\x03\x04 cut off", DOCX_TYPE, "BadZipFile", id="cut_off_docx"),
        pytest.param(b"PK\x03\x04 cut off", XLSX_TYPE, "BadZipFile", id="cut_off_xlsx"),
    ],
)
def test_a_file_that_cant_be_read_is_marked_and_logged_once_without_its_content(monkeypatch, data, mime_type, error):
    # OpenAI refuses such a file ("badly formatted or corrupted"), and the history would resend it.
    log = _Log()
    monkeypatch.setattr(file_text, "logger", log)

    item = make_tool_attachment(data, mime_type=mime_type, filename="codes", source_path="/data/codes")

    assert item["unreadable"] is True and "text" not in item
    assert attachment_fallback(item) == f"[File codes ({mime_type}) not attached: it can't be read and may be damaged.]"
    assert log.warnings == [
        f"A file of {len(data)} bytes ({mime_type}) can't be read ({error}); a note goes in its place"
    ]


@pytest.mark.parametrize(
    ("data", "mime_type", "note"),
    [
        pytest.param(b"", "text/plain", "[File codes (text/plain) not attached: it's empty.]", id="text"),
        pytest.param("", "application/pdf", "[File codes (application/pdf) not attached: it's empty.]", id="pdf"),
        pytest.param(
            b"", "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "[File codes (application/vnd.openxmlformats-officedocument.presentationml.presentation) not attached: "
            "it's empty.]",
            id="pptx_with_no_reader",
        ),
        pytest.param("data:audio/wav;base64,", None, "[Audio codes (audio/wav) not attached: it's empty.]", id="audio"),
        pytest.param(b"", "video/mp4", "[Video codes (video/mp4) not attached: it's empty.]", id="video"),
    ],
)
def test_an_attachment_with_no_bytes_is_marked_empty_and_its_note_names_it(data, mime_type, note):
    # Live, the ChatGPT login refused an empty text file ("got empty base64-encoded bytes"), and OpenRouter's
    # Gemini an empty MP4 ("missing mime type or base64 content"); the history would resend them.
    item = make_tool_attachment(data, mime_type=mime_type, filename="codes", source_path="/data/codes")

    assert item["empty"] is True and "text" not in item and "unreadable" not in item
    assert attachment_fallback(item) == note


def test_a_word_file_whose_library_isnt_installed_has_no_text_but_isnt_marked(monkeypatch):
    log = _Log()
    monkeypatch.setattr(file_text, "logger", log)
    monkeypatch.setitem(sys.modules, "docx", None)
    docx = tiny_docx("7589")

    item = make_tool_attachment(docx, mime_type=DOCX_TYPE, source_path="/data/codes.docx")

    assert "text" not in item and "unreadable" not in item, "it still goes natively where its type is taken"
    assert log.warnings == [f"A file of {len(docx)} bytes ({DOCX_TYPE}) has no text here: docx isn't installed"]


@pytest.mark.parametrize(
    ("size", "text"),
    [
        pytest.param(43, "a" * 43, id="within_the_budget"),
        pytest.param(44, "a" * 40 + "\n… (truncated — 10-token budget reached)", id="over_the_budget"),
    ],
)
def test_a_files_text_is_cut_to_the_budget_with_a_line_saying_so(size, text):
    assert extract_file_text(b"a" * size, "text/plain", max_tokens=10) == text


@pytest.mark.parametrize(
    ("mime_type", "is_text"),
    [
        ("text/markdown", True),
        ("application/json", True),
        ("application/TOML", True),
        ("application/vnd.api+json", True),
        ("application/atom+xml", True),
        ("application/zip", False),
        ("application/pdf", False),
        ("audio/wav", False),
        (DOCX_TYPE, False),
    ],
)
def test_text_types_are_text_data_markup_and_code(mime_type, is_text):
    assert is_text_type(mime_type) is is_text


@pytest.mark.parametrize(
    ("item", "fallback"),
    [
        pytest.param(
            {"type": "file", "filename": "q3.pdf", "mime_type": "application/pdf", "text": "## Page 1\nK7"},
            "[File q3.pdf (application/pdf) shown as its text: it's over this model's size limit for files.]\n"
            "## Page 1\nK7",
            id="pdf_with_text",
        ),
        pytest.param(
            {"type": "file", "filename": "scan.pdf", "mime_type": "application/pdf"},
            "[File scan.pdf (application/pdf) not attached: it's over this model's size limit for files, "
            "and it has no text to show.]",
            id="file_without_text",
        ),
        pytest.param(
            {"type": "video", "filename": "demo.mp4", "mime_type": "video/mp4"},
            "[Video demo.mp4 (video/mp4) not attached: it's over this model's size limit for video.]",
            id="video",
        ),
    ],
)
def test_attachments_over_the_size_limit_say_so(item, fallback):
    assert attachment_fallback(item, too_large=True) == fallback


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        pytest.param(b"plain bytes", "type is not recognised", id="unknown_type"),
        pytest.param("https://example.com/a.pdf", "URL is not downloaded", id="url"),
        pytest.param("@@not base64@@", "attachment is not valid base64", id="bad_base64"),
        # Only MP4 brands that mean video are recognised: M4A is audio, HEIC a picture.
        pytest.param(b"\x00\x00\x00\x18ftypM4A " + bytes(20), "type is not recognised", id="m4a"),
        pytest.param(b"\x00\x00\x00\x18ftypheic" + bytes(20), "type is not recognised", id="heic"),
    ],
)
def test_unusable_attachments_are_refused(data, reason):
    with pytest.raises(BaseError, match=reason):
        make_tool_attachment(data)


@pytest.mark.parametrize(
    ("brand", "mime_type"),
    [
        (b"mp42", "video/mp4"),
        (b"iso5", "video/mp4"),
        (b"dash", "video/mp4"),
        (b"3gp5", "video/3gpp"),
    ],
)
def test_mp4_and_3gp_video_is_recognised_by_its_brand(brand, mime_type):
    # Fragmented MP4 (iso4 to iso6, dash) and 3GP are video too; M4A and HEIC aren't (above).
    video = make_tool_attachment(b"\x00\x00\x00\x18ftyp" + brand + bytes(20), source_path="clip")

    assert (video["type"], video["mime_type"]) == ("video", mime_type)


@pytest.mark.parametrize(
    ("data", "mime_type"),
    [
        pytest.param("data:audio/wav;base64,!!!!", None, id="data_url"),
        pytest.param("@@@@", "text/csv", id="type_given"),
    ],
)
def test_bad_base64_is_refused_even_when_its_type_is_known(data, mime_type):
    with pytest.raises(BaseError, match="attachment is not valid base64"):
        make_tool_attachment(data, mime_type=mime_type)


def test_types_are_read_in_any_case():
    report = make_tool_attachment(tiny_pdf("The code is K7"), mime_type="application/PDF", source_path="/data/q3.pdf")

    assert (report["mime_type"], report["text"]) == ("application/pdf", "## Page 1\nThe code is K7")
    assert make_tool_attachment(_PNG, mime_type="IMAGE/PNG") == make_tool_image(_PNG)
