from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from openjiuwen.harness.personal_context.config import PersonalContextConfig, PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch.local_files import LocalFilesFetchService
from openjiuwen.harness.personal_context.models import RawChangeItem, _validate_vision_processing
from openjiuwen.harness.personal_context import visual_assets as assets


def png() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (24, 16), "red").save(output, format="PNG")
    return output.getvalue()


def test_asset_read_scope_and_cleanup(tmp_path):
    image = assets.store_visual_asset(png(), home=tmp_path, service_id="notes", run_id="run-1", image_id="a")
    assert assets.read_visual_asset(image, home=tmp_path, service_id="notes", run_id="run-1") == png()
    with pytest.raises(ValueError):
        assets.read_visual_asset(image, home=tmp_path, service_id="notes", run_id="other")
    assets.cleanup_visual_inputs(tmp_path, "notes", "run-1")
    assert not Path(image["path"]).exists()


def test_asset_parent_escape_rejected(tmp_path):
    root = assets.visual_run_root(tmp_path, "notes", "run-1")
    root.mkdir(parents=True)
    outside = root.parent / "outside.png"
    outside.write_bytes(png())
    image = {"id": "a", "path": str(root / ".." / "outside.png"), "mime_type": "image/png"}
    with pytest.raises(ValueError):
        assets.read_visual_asset(image, home=tmp_path, service_id="notes", run_id="run-1")
    assert outside.exists()


def test_run_file_limit_does_not_store_extra(tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "MAX_RUN_IMAGES", 1)
    assets.store_visual_asset(png(), home=tmp_path, service_id="notes", run_id="run-1", image_id="a")
    output = io.BytesIO()
    Image.new("RGB", (24, 16), "blue").save(output, format="PNG")
    with pytest.raises(ValueError):
        assets.store_visual_asset(output.getvalue(), home=tmp_path, service_id="notes", run_id="run-1", image_id="b")


def test_image_code_example_stays_text():
    code = '```markdown\n![](example.png)\n```'
    assert assets.image_references(code) == []
    assert assets.text_without_images(code) == code
    assert assets.text_without_images('![](example.png)') == ''


def test_raw_item_image_contract_and_input_copy():
    descriptor = {"id": "a", "path": "", "mime_type": "image/png", "error": "unavailable"}
    item = RawChangeItem(logical_id="a", revision_id="r", operation="upsert", original_ref="source",
                         content="![](a)", text_content="", images=(descriptor,))
    descriptor["path"] = "changed"
    assert item.images[0]["path"] == ""
    with pytest.raises(ValueError):
        RawChangeItem(logical_id="a", revision_id="r", operation="upsert", original_ref="source",
                      content="![](a)", images=({**descriptor, "mime_type": "image/svg+xml"},))


def test_vision_stats_requires_matching_counts():
    stats = {"images_total": 2, "images_succeeded": 1, "images_failed": 1, "images_skipped": 0,
             "usage": {"input_tokens": 20, "output_tokens": 10, "unknown_calls": 0}}
    _validate_vision_processing(stats)
    with pytest.raises(ValueError):
        _validate_vision_processing({**stats, "images_total": 3})


def test_config_default_preserves_text_path():
    config = PersonalContextConfig(strategy_profile="rules", fetch_services=())
    assert config.vision_mode == "auto"
    assert not config.native_image_support
    assert config.vision_model_config is None


async def collect(root: Path, home: Path, *, enabled: bool):
    provider = LocalFilesFetchService(PersonalContextFetchServiceConfig(
        service_id="notes", provider="local_files", enabled=True, interval_seconds=60,
        source={"root_dir": str(root)}, credentials={}, time_range={"mode": "all"},
    ), home=home)
    provider.set_vision_enabled(enabled)
    candidates = await provider.prepare_run(run_id="run-1", run_started_at=datetime.now(UTC), cursor=None)
    return [batch async for batch in provider.fetch(run_id="run-1", cursor=None, candidates=candidates)]


@pytest.mark.asyncio
async def test_three_images_without_vision_skip_without_assets(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for index in range(3):
        (source / f"{index}.png").write_bytes(png())
    batches = await collect(source, tmp_path, enabled=False)
    assert batches[0].attempted_count == 3
    assert batches[0].items == ()
    assert batches[0].skipped_offsets == (0, 1, 2)
    assert batches[0].failures == ()
    assert not (tmp_path / "state" / "vision-inputs").exists()


@pytest.mark.asyncio
async def test_markdown_image_is_copied_and_text_retained(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "chart.png").write_bytes(png())
    (source / "note.md").write_bytes(b"Numbers\n\n![chart](chart.png)\n\nSource text")
    batches = await collect(source, tmp_path, enabled=True)
    item = next(item for item in batches[0].items if item.title == "note.md")
    assert item.content == "Numbers\n\n![chart](chart.png)\n\nSource text"
    assert item.text_content == "Numbers\n\n\n\nSource text"
    assert len(item.images) == 1
    assert assets.read_visual_asset(item.images[0], home=tmp_path, service_id="notes", run_id="run-1") == png()


@pytest.mark.asyncio
async def test_missing_markdown_image_keeps_original_text(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.md").write_text("Useful facts\n\n![](missing.png)", encoding="utf-8")
    batches = await collect(source, tmp_path, enabled=True)
    assert batches[0].items[0].text_content == "Useful facts"
    assert batches[0].items[0].images[0]["error"] == "image_unavailable"


@pytest.mark.asyncio
async def test_docx_direct_image_keeps_document_text(tmp_path):
    import docx
    source = tmp_path / "source"
    source.mkdir()
    document = docx.Document()
    document.add_paragraph("Document words")
    document.add_picture(io.BytesIO(png()))
    document.save(source / "example.docx")
    batches = await collect(source, tmp_path, enabled=True)
    item = batches[0].items[0]
    assert item.text_content == "Document words"
    assert len(item.images) == 1
    assert assets.read_visual_asset(item.images[0], home=tmp_path, service_id="notes", run_id="run-1") == png()


@pytest.mark.asyncio
async def test_scan_pdf_uses_existing_worker_and_keeps_page(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    Image.new("RGB", (80, 60), "blue").save(source / "scan.pdf", format="PDF")
    batches = await collect(source, tmp_path, enabled=True)
    item = batches[0].items[0]
    assert item.text_content == ""
    assert item.images[0]["page"] == 1
    data = assets.read_visual_asset(item.images[0], home=tmp_path, service_id="notes", run_id="run-1")
    assert data.startswith(b"\x89PNG")


@pytest.mark.parametrize("graphical_pages,expected_pages,truncated", [
    ((), [], False),
    ((9,), [9], False),
    (tuple(range(1, 10)), list(range(1, 9)), True),
])
def test_pdf_image_limit_counts_graphical_pages(monkeypatch, graphical_pages, expected_pages, truncated):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import pdfplumber
    from openjiuwen.harness.personal_context.fetch.local_markdown import _pdf_images

    pages = [SimpleNamespace(
        images=[{}] if number in graphical_pages else [], curves=[], lines=[], rects=[], chars=[{}],
        width=80, height=60, to_image=lambda **_: SimpleNamespace(original=Image.new("RGB", (80, 60), "blue")),
    ) for number in range(1, 10)]
    monkeypatch.setattr(pdfplumber, "open", lambda _: nullcontext(SimpleNamespace(pages=pages)))
    result = _pdf_images(b"bounded PDF fixture")
    assert [entry["page"] for entry in result["images"]] == expected_pages
    assert result["conversion_metadata"]["visual_truncated"] is truncated


@pytest.mark.asyncio
async def test_pptx_image_keeps_slide_location(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches
    source = tmp_path / "source"
    source.mkdir()
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_picture(io.BytesIO(png()), Inches(0), Inches(0))
    presentation.save(source / "slides.pptx")
    batches = await collect(source, tmp_path, enabled=True)
    item = batches[0].items[0]
    assert item.images[0]["page"] == 1
    assert item.text_content == ""
    assert assets.read_visual_asset(item.images[0], home=tmp_path, service_id="notes", run_id="run-1") == png()


@pytest.mark.asyncio
async def test_image_filename_with_spaces_never_becomes_text(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "chart with spaces.png").write_bytes(png())
    item = (await collect(source, tmp_path, enabled=True))[0].items[0]
    assert item.text_content == ""
    assert len(item.images) == 1


@pytest.mark.asyncio
async def test_no_vision_preserves_source_markup_but_supplies_text_for_processing(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    original = "Useful text\n\n![chart](chart.png)\n"
    (source / "note.md").write_bytes(original.encode())
    item = (await collect(source, tmp_path, enabled=False))[0].items[0]
    assert item.content == original
    assert item.raw_snapshot == original.encode()
    assert item.text_content == "Useful text"
    assert item.visual_text == "Useful text"
    assert item.images == ()


@pytest.mark.asyncio
async def test_image_first_and_second_reads_use_owned_visual_workers(tmp_path, monkeypatch):
    import threading
    from openjiuwen.harness.personal_context.fetch import local_files
    source = tmp_path / "source"
    source.mkdir()
    (source / "chart.png").write_bytes(png())
    original = local_files._read_checked
    threads = []

    def observed_read(*args, **kwargs):
        threads.append(threading.current_thread().name)
        return original(*args, **kwargs)

    monkeypatch.setattr(local_files, "_read_checked", observed_read)
    item = (await collect(source, tmp_path, enabled=True))[0].items[0]
    assert len(item.images) == 1
    assert len(threads) == 2 and set(threads) == {"pcs-visual-io"}


@pytest.mark.parametrize("content", [
    'Write `![chart](chart.png)` in Markdown.',
    'Use ``![chart](chart.png)`` as code.',
    '    ![chart](chart.png)\n',
    '```md\n![chart](chart.png)\n```\n',
    r'Escaped \![chart](chart.png)',
])
def test_markdown_code_and_escaped_image_text_are_preserved(content):
    assert assets.image_references(content) == []
    assert assets.text_without_images(content) == content.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    '![chart][figure]\n\n[figure]: chart.png',
    '<img src="chart.png" alt="chart">',
    '[![chart](chart.png)](https://example.test/article)',
    '<picture><source srcset="chart.png"><img src="chart.png"></picture>',
])
async def test_reference_and_html_images_follow_visual_policy(tmp_path, content):
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.md").write_bytes(content.encode())
    skipped = (await collect(source, tmp_path, enabled=False))[0]
    assert skipped.items == () and skipped.skipped_offsets == (0,)
    (source / "chart.png").write_bytes(png())
    enabled = (await collect(source, tmp_path, enabled=True))[0]
    note = next(item for item in enabled.items if item.title == "note.md")
    assert note.text_content == "" and len(note.images) == 1
    assert note.content == content
    assert "error" not in note.images[0]


@pytest.mark.asyncio
async def test_visual_markers_do_not_displace_full_length_office_text(tmp_path):
    import docx
    source = tmp_path / "source"
    source.mkdir()
    document = docx.Document()
    document.add_paragraph("a" * 2_000_000)
    document.add_picture(io.BytesIO(png()))
    document.save(source / "full.docx")
    item = (await collect(source, tmp_path, enabled=True))[0].items[0]
    assert item.content == "a" * 2_000_000
    assert item.text_content == item.content
    assert len(item.images) == 1


def test_startup_cleanup_removes_only_managed_files(tmp_path):
    image = assets.store_visual_asset(png(), home=tmp_path, service_id="notes", run_id="old-run", image_id="a")
    original = tmp_path / "original.png"
    original.write_bytes(png())
    assets.cleanup_stale_visual_inputs(tmp_path)
    assert not Path(image["path"]).exists()
    assert original.read_bytes() == png()


def test_asset_symlink_rejected(tmp_path):
    root = assets.visual_run_root(tmp_path, "notes", "run-1")
    root.mkdir(parents=True)
    original = tmp_path / "original.png"
    original.write_bytes(png())
    linked = root / "linked.png"
    try:
        linked.symlink_to(original)
    except OSError:
        pytest.skip("symlinks unavailable for this account")
    with pytest.raises(ValueError):
        assets.read_visual_asset({"id": "a", "path": str(linked), "mime_type": "image/png"},
                                 home=tmp_path, service_id="notes", run_id="run-1")
    assets.cleanup_stale_visual_inputs(tmp_path)
    assert original.exists()
