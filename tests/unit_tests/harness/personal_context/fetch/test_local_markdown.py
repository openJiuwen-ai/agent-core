from __future__ import annotations

import io
import zipfile
import pytest

from openjiuwen.harness.personal_context import visual_assets
from openjiuwen.harness.personal_context.fetch import local_files, local_markdown

_SRT = (
    "1\r\n00:00:01,000 --> 00:00:04,000\r\nHello\r\nworld\r\n\r\n"
    "2\r\n00:00:05,000 --> 00:00:08,000\r\nSecond\r\n"
)
_VTT = (
    "WEBVTT\n\nNOTE a comment\nspanning lines\n\nSTYLE\n::cue { color: red }\n\nREGION\nid:r1\n\n"
    "cue-1\n00:00:01.000 --> 00:00:04.000 line:0 position:50%\n<v Ann>Hello</v>\n\n"
    "00:01.000 --> 00:02.000\n<00:00:01.500><c.yellow>World</c>\n"
)
_ASS = (
    "[Script Info]\nTitle: Demo\n\n[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,{\\an8}Hello\\Nworld, again\n"
    "Comment: 0,0:00:01.00,0:00:04.00,Default,,0,0,0,,ignored\n"
)
_SSA = (
    "[Events]\nFormat: Marked, Start, End, Text\n"
    "Dialogue: Marked=0,0:00:02.00,0:00:03.00,{\\i1}Italic{\\i0} line\n"
)
_LRC = "[ti:Song]\n[ar:Singer]\n[00:12.50][00:20.00]Line one\n[00:30]Line two\n"


@pytest.mark.parametrize("extension,raw,expected", [
    (".srt", _SRT.encode(), "- [00:00:01,000 --> 00:00:04,000] Hello\n  world\n"
                           "- [00:00:05,000 --> 00:00:08,000] Second"),
    (".vtt", _VTT.encode(), "- [00:00:01.000 --> 00:00:04.000] Hello\n"
                            "- [00:01.000 --> 00:02.000] World"),
    (".ass", _ASS.encode(), "- [0:00:01.00 --> 0:00:04.00] Hello\n  world, again"),
    (".ssa", _SSA.encode(), "- [0:00:02.00 --> 0:00:03.00] Italic line"),
    (".lrc", _LRC.encode(), "- [00:12.50] Line one\n- [00:20.00] Line one\n- [00:30] Line two"),
])
def test_subtitles_render_timestamped_markdown(extension, raw, expected):
    rendered = local_markdown.render_document(raw, extension, "", 10_000)
    assert rendered["content"] == expected
    assert rendered["content_truncated"] is False
    assert rendered["conversion_metadata"] == {
        "content_format": "markdown", "converter_version": 1, "conversion_degraded": False,
    }


def test_subtitle_text_cannot_create_images_or_links():
    raw = b"1\n00:00:01,000 --> 00:00:02,000\n![shot](shot.png) [doc](http://example.com) <img src=x.png>\n"
    content = local_markdown.render_document(raw, ".srt", "", 10_000)["content"]
    assert content == (
        "- [00:00:01,000 --> 00:00:02,000] !\\[shot\\](shot.png) \\[doc\\](http://example.com) \\<img src=x.png>"
    )
    assert visual_assets.image_references(content) == []
    assert visual_assets.text_without_images(content) == content


@pytest.mark.parametrize("extension,raw", [
    (".srt", b"   \n\n"),
    (".vtt", b"WEBVTT\n\n"),
    (".vtt", b"WEBVTT\n\nNOTE only a comment\nSTYLE\n::cue { color: red }\n"),
    (".ass", b"[Script Info]\nTitle: Demo\n"),
    (".ass", b"[Events]\nFormat: Layer, Start, End, Text\n"),
    (".lrc", b"[ti:Song]\n[ar:Singer]\n"),
])
def test_empty_subtitles_render_nothing(extension, raw):
    rendered = local_markdown.render_document(raw, extension, "", 10_000)
    assert rendered["content"] == ""
    assert rendered["content_truncated"] is False
    assert rendered["conversion_metadata"]["conversion_degraded"] is False


@pytest.mark.parametrize("extension,raw", [
    (".vtt", b"NOT A VTT FILE\n"),
    (".srt", b"just some text without any timing\n"),
    (".ass", b"just some text without any section\n"),
    (".lrc", b"[00:01.00]binary\x00payload\n"),
])
def test_broken_subtitles_are_rejected(extension, raw):
    with pytest.raises(ValueError):
        local_markdown.render_document(raw, extension, "", 10_000)


@pytest.mark.parametrize("raw", [
    "[Events]\nFormat: Start, End\nDialogue: 0:00:01.00,0:00:02.00\n",
    "[Events]\nFormat: Start, Start, End, Text\n"
    "Dialogue: 0:00:01.00,0:00:01.00,0:00:02.00,duplicate start\n",
    "[Events]\nFormat: Start, End, Text, Text\n"
    "Dialogue: 0:00:01.00,0:00:02.00,first,second\n",
    "[Events]\nFormat: Start, End, Text,\nDialogue: 0:00:01.00,0:00:02.00,empty column\n",
])
def test_ass_rejects_format_lines_without_unique_start_end_text_columns(raw):
    with pytest.raises(ValueError):
        local_markdown.render_document(raw.encode(), ".ass", "", 10_000)


@pytest.mark.parametrize("extension,raw,expected", [
    (".srt", "1\n00:00:01,000 --> 00:00:02,000\ngood\n\n2\n00:99:99,000 --> 00:00:00,000\nbad\n",
     "- [00:00:01,000 --> 00:00:02,000] good"),
    (".vtt", "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\ngood\n\n00:00:05.000 --> 00:00:01.000\nbad\n",
     "- [00:00:01.000 --> 00:00:02.000] good"),
    (".ass", "[Events]\nFormat: Start, End, Text\n"
             "Dialogue: 0:00:01.00,0:00:02.00,good\nDialogue: 0:00:99.00,0:00:00.00,bad\n",
     "- [0:00:01.00 --> 0:00:02.00] good"),
    (".lrc", "[00:01.00]good\n[00:99.00]bad\n", "- [00:01.00] good"),
])
def test_mixed_subtitles_keep_readable_cues_and_report_degradation(extension, raw, expected):
    rendered = local_markdown.render_document(raw.encode(), extension, "", 10_000)
    assert rendered["content"] == expected
    assert rendered["conversion_metadata"]["conversion_degraded"] is True


@pytest.mark.parametrize("raw,expected", [
    ("[offset:+1000]\n[00:01.00]a\n", "- [00:02.000] a"),
    ("[offset:-1000]\n[00:01.00]a\n", "- [00:00.000] a"),
    ("[offset:-1500]\n[00:01.00]a\n", "- [00:00.000] a"),
    ("[offset:500]\n[00:01.90]a\n", "- [00:02.400] a"),
    ("[offset:60000]\n[00:59.00]a\n", "- [01:59.000] a"),
    ("[offset:0]\n[00:01.00]a\n", "- [00:01.00] a"),
    ("[00:01.00]a\n[offset:1000]\n", "- [00:02.000] a"),
    ("[offset:1000]\n[00:01.00]a\n[00:02.00]b\n", "- [00:02.000] a\n- [00:03.000] b"),
])
def test_lrc_offset_shifts_every_cue_and_clamps_at_zero(raw, expected):
    rendered = local_markdown.render_document(raw.encode(), ".lrc", "", 10_000)
    assert rendered["content"] == expected
    assert rendered["conversion_metadata"]["conversion_degraded"] is False


def test_subtitle_output_is_bounded_by_max_chars():
    raw = "".join(f"{index}\n00:00:{index:02},000 --> 00:00:{index:02},500\ncue {index}\n\n" for index in range(50))
    rendered = local_markdown.render_document(raw.encode(), ".srt", "", 100)
    assert len(rendered["content"]) <= 100
    assert rendered["content_truncated"] is True


def test_html_optional_markdown_failure_uses_extracted_text(monkeypatch):
    import markdownify

    def broken(*_args, **_kwargs):
        raise ValueError("formatting failed")

    monkeypatch.setattr(markdownify, "markdownify", broken)
    rendered = local_markdown.render_document(b"<style>noise</style><main>usable body</main>", ".html", "", 1000)
    assert rendered["content"] == "usable body"
    assert rendered["conversion_metadata"]["conversion_degraded"] is True


def test_new_formats_have_separate_binary_limits_and_do_not_scan_office_lock_files(tmp_path):
    (tmp_path / "~$book.xlsx").write_bytes(b"broken")
    (tmp_path / "book.XLSX").write_bytes(b"broken")
    (tmp_path / "legacy.ppt").write_bytes(b"broken")
    (tmp_path / "~$macro.docm").write_bytes(b"broken")
    (tmp_path / "unsupported.zip").write_bytes(b"broken")
    assert [entry["relative_path"] for entry in local_files._scan_files(tmp_path)] == ["book.XLSX"]
    for extension in (".xlsx", ".xls", ".pptx"):
        assert local_files._max_size(extension) == 20 * 1024 * 1024
    assert local_files._max_size(".html") == 1024 * 1024


@pytest.mark.parametrize("member", ["xl/worksheets/one.xml", "xl/_rels/workbook.xml.rels", "ppt/media/image.bin"])
def test_conversion_limit_and_archive_limit_are_explicit(monkeypatch, member):
    monkeypatch.setattr(local_markdown, "MAX_ROWS", 2)
    rendered = local_markdown.render_document(b"a,b\n1,2\n3,4\n", ".csv", "", 1000)
    assert rendered["content_truncated"] is True
    assert "| 2 | 1 | 2 |" in rendered["content"]
    assert "| 3 |" not in rendered["content"]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr(member, b"x" * 101)
    monkeypatch.setattr(local_markdown, "MAX_ARCHIVE_BYTES", 100)
    with pytest.raises(ValueError, match="archive"):
        local_markdown.render_document(archive.getvalue(), ".xlsx", "", 1000)


def test_markdown_cleanup_preserves_blank_lines_and_whitespace_inside_code():
    source = "# Title\r\n\r\n\r\n```css\n.a {  \n\n\n  color: red;\n}\n```\n\n\ntext\x00"
    cleaned = local_markdown._clean_markdown(source)
    assert "# Title\n\n```" in cleaned
    assert ".a {  \n\n\n  color: red;" in cleaned
    assert cleaned.endswith("```\n\ntext")
