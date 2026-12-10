from __future__ import annotations

import io
import zipfile
import pytest

from openjiuwen.harness.personal_context.fetch import local_files, local_markdown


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




