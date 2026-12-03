"""Snapshot cache and source-freezing integrity checks."""

import json
from pathlib import Path

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import capture_page, file_hash, load_snapshot
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.source_context import FrozenInputs


def test_corrupt_cache_is_rendered_again(deck, tmp_path, browser_available):
    html = deck / "slide_code/slide_01.html"
    png = tmp_path / "page.png"
    capture_page(html, png)
    png.with_suffix(".state.json").write_text("broken")
    result = load_snapshot(html, png, tmp_path / "fresh.png")
    assert Path(result["png"]) == tmp_path / "fresh.png"
    assert result["png_sha256"] == file_hash(result["png"])


def test_cache_with_changed_html_is_not_reused(deck, tmp_path, browser_available):
    html = deck / "slide_code/slide_01.html"
    png = tmp_path / "page.png"
    capture_page(html, png)
    html.write_text(html.read_text().replace("Architecture", "Changed"))
    result = load_snapshot(html, png, tmp_path / "fresh.png")
    assert result["html_sha256"] == file_hash(html)
    assert Path(result["png"]) != png


def test_local_css_and_asset_graph_is_frozen(tmp_path):
    original = tmp_path / "input"
    original.mkdir()
    (original / "page.html").write_text('<html><link href="theme.css"><img src="asset.svg"></html>')
    (original / "theme.css").write_text('body {background:url("asset.svg")}')
    (original / "asset.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    frozen = FrozenInputs(tmp_path / "frozen")
    page = frozen.copy_page(original / "page.html")
    assert "file:///" in page.read_text()
    assert len(frozen.copied) == 3
    frozen.verify()
    (original / "asset.svg").write_text("changed")
    with pytest.raises(BaseError, match="changed"):
        frozen.verify()


def test_source_context_changes_are_detected(deck, tmp_path):
    frozen = FrozenInputs(tmp_path / "frozen")
    run = frozen.freeze_source(deck)
    assert json.loads((run / "run_manifest.json").read_text())["case"] == "test"
    (deck / "source_pack/paper_full.md").write_text("changed")
    with pytest.raises(BaseError):
        frozen.verify()
