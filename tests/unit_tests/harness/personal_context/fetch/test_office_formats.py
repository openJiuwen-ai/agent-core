from __future__ import annotations

import io
import zipfile
import pytest

from openjiuwen.harness.personal_context.fetch import local_files, local_markdown


def test_office_formats_have_document_size_limits():
    assert len(local_files._SUPPORTED_EXTENSIONS) == 70
    assert local_files._IMAGE_EXTENSIONS <= local_files._SUPPORTED_EXTENSIONS
    assert local_files._AUDIO_EXTENSIONS <= local_files._SUPPORTED_EXTENSIONS
    assert local_files._AUDIO_EXTENSIONS == {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".amr"}
    for extension in local_files._AUDIO_EXTENSIONS:
        assert local_files._max_size(extension) == 200 * 1024 * 1024
    assert local_files._VIDEO_EXTENSIONS <= local_files._SUPPORTED_EXTENSIONS
    assert local_files._VIDEO_EXTENSIONS == {
        ".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".flv", ".wmv", ".mpeg", ".mpg", ".ts",
    }
    for extension in local_files._VIDEO_EXTENSIONS:
        assert local_files._max_size(extension) == 2 * 1024 * 1024 * 1024
        assert local_files._max_size(extension.upper()) == 2 * 1024 * 1024 * 1024
    assert local_markdown._SUBTITLE_EXTENSIONS <= local_files._SUPPORTED_EXTENSIONS
    for extension in local_files._IMAGE_EXTENSIONS:
        assert local_files._max_size(extension) == 8 * 1024 * 1024
    for extension in local_markdown._SUBTITLE_EXTENSIONS:
        assert local_files._max_size(extension) == 1024 * 1024
    for extension in local_markdown.OFFICE_EXTENSIONS:
        assert local_files._max_size(extension) == 20 * 1024 * 1024


def test_repeated_opendocument_rows_and_columns_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(local_markdown, "MAX_ROWS", 2)
    monkeypatch.setattr(local_markdown, "MAX_COLUMNS", 2)
    xml = ('<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
           'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0">'
           '<office:body><office:spreadsheet><table:table table:name="repeated">'
           '<table:table-row table:number-rows-repeated="1000000000">'
           '<table:table-cell table:number-columns-repeated="1000000000" '
           'office:value-type="float" office:value="739251"/>'
           '</table:table-row></table:table></office:spreadsheet></office:body></office:document-content>')
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("content.xml", xml)

    result = local_markdown.render_document(data.getvalue(), ".ods", "", 2000)

    assert "| 1 | 739251 | 739251 |" in result["content"]
    assert "| 2 | 739251 | 739251 |" in result["content"]
    assert "| 3 |" not in result["content"]
    assert result["content_truncated"] is True


@pytest.mark.parametrize("kind", ["paragraphs", "cells", "slide"])
def test_opendocument_expansion_stops_after_shared_character_budget(monkeypatch, kind):
    paragraph = '<text:p>x<text:s text:c="1000000000"/></text:p>'
    if kind == "slide":
        extension = ".odp"
        body = '<draw:page>' + paragraph * 100 + '</draw:page>'
    else:
        extension = ".ods"
        cells = ('<table:table-cell>' + paragraph * 100 + '</table:table-cell>' if kind == "paragraphs" else
                 ('<table:table-cell>' + paragraph + '</table:table-cell>') * 100)
        body = '<table:table><table:table-row>' + cells + '</table:table-row></table:table>'
    xml = ('<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
           'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
           'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
           'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0">'
           '<office:body>' + body + '</office:body></office:document-content>')
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("content.xml", xml)
    original = local_markdown._odf_text
    parsed = []

    def record(node, budget):
        parsed.append(budget)
        return original(node, budget)

    monkeypatch.setattr(local_markdown, "_odf_text", record)

    result = local_markdown.render_document(data.getvalue(), extension, "", 1000)

    assert len(parsed) <= 2
    assert len(result["content"]) <= 1000
    assert result["content_truncated"] is True
