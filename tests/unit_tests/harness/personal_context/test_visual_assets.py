from __future__ import annotations

import hashlib
import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
from openjiuwen.harness.personal_context.config import PersonalContextConfig, PersonalContextFetchServiceConfig
from openjiuwen.harness.personal_context.fetch import local_files
from openjiuwen.harness.personal_context.fetch.local_files import LocalFilesFetchService
from openjiuwen.harness.personal_context.models import RawChangeItem, _validate_vision_processing
from openjiuwen.harness.personal_context import visual_assets as assets
from openjiuwen.harness.personal_context.visual_input import prepare_visual_batch


def png() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (24, 16), "red").save(output, format="PNG")
    return output.getvalue()


def encoded(fmt: str, mode: str = "RGB", size: tuple[int, int] = (24, 16), color: object = "red", **options) -> bytes:
    output = io.BytesIO()
    Image.new(mode, size, color).save(output, format=fmt, **options)
    return output.getvalue()


def store_image(tmp_path: Path, name: str, data: bytes) -> dict[str, object]:
    path = tmp_path / name
    path.write_bytes(data)
    return local_files._store_image(
        {"path": str(path), "extension": path.suffix.casefold(),
         "content_revision_id": hashlib.sha256(data).hexdigest()},
        home=tmp_path, service_id="notes", run_id="run-1",
    )


def stored_bytes(tmp_path: Path, image: dict[str, object]) -> bytes:
    return assets.read_visual_asset(image, home=tmp_path, service_id="notes", run_id="run-1")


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


@pytest.mark.parametrize("extension,fmt", [(".webp", "WEBP"), (".bmp", "BMP"), (".tiff", "TIFF"),
                                           (".tif", "TIFF"), (".gif", "GIF")])
def test_new_image_formats_are_normalized_and_readable(tmp_path, extension, fmt):
    image = store_image(tmp_path, f"shot{extension}", encoded(fmt))
    assert image["mime_type"] == "image/jpeg"
    with Image.open(io.BytesIO(stored_bytes(tmp_path, image))) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.mode == "RGB"
        assert decoded.size == (24, 16)


@pytest.mark.parametrize("extension,fmt", [(".gif", "GIF"), (".tiff", "TIFF")])
def test_animated_and_multipage_images_keep_only_the_first_frame(tmp_path, extension, fmt):
    output = io.BytesIO()
    first = Image.new("RGB", (24, 16), "red")
    second = Image.new("RGB", (24, 16), "blue")
    first.save(output, format=fmt, save_all=True, append_images=[second])
    with Image.open(io.BytesIO(output.getvalue())) as source:
        assert source.n_frames == 2
    image = store_image(tmp_path, f"moving{extension}", output.getvalue())
    with Image.open(io.BytesIO(stored_bytes(tmp_path, image))) as decoded:
        red, green, blue = decoded.getpixel((0, 0))
        assert red > 200 and green < 50 and blue < 50
        assert not getattr(decoded, "is_animated", False)


@pytest.mark.parametrize("extension,fmt", [(".gif", "GIF"), (".webp", "WEBP")])
def test_transparent_images_are_stored_as_png(tmp_path, extension, fmt):
    output = io.BytesIO()
    if fmt == "GIF":
        palette = Image.new("P", (24, 16), 0)
        palette.putpalette([255, 0, 0] * 256)
        palette.save(output, format=fmt, transparency=0)
    else:
        Image.new("RGBA", (24, 16), (255, 0, 0, 0)).save(output, format=fmt)
    image = store_image(tmp_path, f"clear{extension}", output.getvalue())
    assert image["mime_type"] == "image/png"
    with Image.open(io.BytesIO(stored_bytes(tmp_path, image))) as decoded:
        assert decoded.format == "PNG"
        assert decoded.mode == "RGBA"
        assert decoded.getpixel((0, 0))[-1] == 0


def test_exif_orientation_is_applied(tmp_path):
    source = Image.new("RGB", (16, 24), "red")
    exif = source.getexif()
    exif[274] = 6
    output = io.BytesIO()
    source.save(output, format="TIFF", exif=exif)
    image = store_image(tmp_path, "rotated.tiff", output.getvalue())
    with Image.open(io.BytesIO(stored_bytes(tmp_path, image))) as decoded:
        assert decoded.size == (24, 16)
        assert decoded.getexif().get(274) is None


def test_normalized_output_size_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "MAX_IMAGE_BYTES", 16)
    with pytest.raises(ValueError, match="size limit"):
        store_image(tmp_path, "shot.bmp", encoded("BMP"))


def _instrument_normalization(monkeypatch) -> tuple[list[str], dict[str, object]]:
    """Record every normalization stage and keep each handle the code owns."""
    from PIL import Image as image_module
    from PIL import ImageOps

    stages: list[str] = []
    handles: dict[str, object] = {}

    def wrap(image, name):
        original = getattr(image, name)

        def recording(*args, **kwargs):
            stages.append(name)
            result = original(*args, **kwargs)
            if name == "convert":
                handles["converted"] = result
                wrap(result, "save")
            return result

        setattr(image, name, recording)

    real_open = image_module.open
    real_transpose = ImageOps.exif_transpose

    def opening(*args, **kwargs):
        handles["source"] = real_open(*args, **kwargs)
        wrap(handles["source"], "load")
        return handles["source"]

    def transposing(source):
        stages.append("exif")
        handles["exif"] = real_transpose(source)
        wrap(handles["exif"], "convert")
        return handles["exif"]

    monkeypatch.setattr(image_module, "open", opening)
    monkeypatch.setattr(ImageOps, "exif_transpose", transposing)
    return stages, handles


def _released(image) -> bool:
    """A closed image defers pixel access to an error instead of decoding."""
    try:
        image.getpixel((0, 0))
    except (ValueError, OSError):
        return True
    return False


def _visited(stages: list[str]) -> list[str]:
    """First-visit order; Pillow re-enters earlier stages from inside its own calls."""
    return list(dict.fromkeys(stages))


@pytest.mark.asyncio
async def test_cancelled_normalization_frees_the_visual_slot(tmp_path, monkeypatch):
    from openjiuwen.harness.personal_context import visual_io

    data = encoded("WEBP")
    path = tmp_path / "shot.webp"
    path.write_bytes(data)
    candidate = {"path": str(path), "extension": ".webp",
                 "content_revision_id": hashlib.sha256(data).hexdigest()}
    reached, _handles = _instrument_normalization(monkeypatch)
    calls = {"count": 0}
    real_check = visual_io.check_visual_io

    def checking():
        calls["count"] += 1
        if calls["count"] == 5:
            visual_io._LOCAL.cancellation.set()
        real_check()

    monkeypatch.setattr(visual_io, "check_visual_io", checking)

    with pytest.raises(ValueError, match="cancelled"):
        await visual_io.run_visual_io(local_files._store_image, candidate,
                                      home=tmp_path, service_id="notes", run_id="run-1")

    assert _visited(reached) == ["load", "exif"]
    assert not (tmp_path / "state" / "vision-inputs").exists()
    held = [visual_io._SLOTS.acquire(blocking=False) for _ in range(4)]
    try:
        assert held == [True] * 4
    finally:
        for acquired in held:
            if acquired:
                visual_io._SLOTS.release()


@pytest.mark.asyncio
async def test_new_format_image_is_stored_for_vision_with_original_revision(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    original = encoded("WEBP")
    (source / "shot.webp").write_bytes(original)
    batches = await collect(source, tmp_path, enabled=True)
    item = batches[0].items[0]
    assert item.revision_id == hashlib.sha256(original).hexdigest()
    assert item.raw_snapshot == original
    image = item.images[0]
    assert image["mime_type"] == "image/jpeg"
    with Image.open(io.BytesIO(stored_bytes(tmp_path, image))) as decoded:
        assert decoded.size == (24, 16)


@pytest.mark.asyncio
async def test_unreadable_new_format_image_fails_alone_with_vision(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "broken.webp").write_bytes(b"not a webp")
    (source / "tail.txt").write_text("tail", encoding="utf-8")
    batch = (await collect(source, tmp_path, enabled=True))[0]
    names = [Path(item.original_ref).name for item in batch.items]
    assert set(names) == {"broken.webp", "tail.txt"}
    assert batch.items[names.index("broken.webp")].images[0]["error"] == "image_unavailable"
    assert batch.failures == ()

    config = PersonalContextConfig(
        strategy_profile="balanced", fetch_services=(), native_image_support=True,
        model_client=ModelClientConfig(client_provider="OpenAI", api_key="test",
                                        api_base="https://example.test/v1"),
        model_request=ModelRequestConfig(model="organizer"),
    )
    prepared, stats = await prepare_visual_batch(
        batch, config=config, home=tmp_path, service_id="notes", run_id="run-1")
    assert [Path(item.original_ref).name for item in prepared.items] == ["tail.txt"]
    assert [failure["offset"] for failure in prepared.failures] == [
        batch.success_offsets[names.index("broken.webp")]]
    # Rejected references do not enter vision processing or its image counts.
    assert stats["images_total"] == 0
    assert stats["images_failed"] == 0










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
