# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from openjiuwen.harness.tools.web import image_search


def test_license_tiers_reject_noncommercial_and_unknown() -> None:
    assert image_search.classify_license("cc0") == "no-attribution"
    assert image_search.classify_license("Public Domain") == "no-attribution"
    assert image_search.classify_license("CC BY-SA 4.0") == "attribution-required"
    assert image_search.classify_license("CC BY-NC-SA 4.0") is None
    assert image_search.classify_license("CC BY-ND 4.0") is None
    assert image_search.classify_license("All Rights Reserved") is None
    assert image_search.classify_license("Pexels", provider="pexels") == "no-attribution"
    assert image_search.classify_license("", provider="pexels") is None


def test_required_terms_do_not_accept_a_different_place() -> None:
    wrong = image_search.ImageHit(
        provider="wikimedia",
        title="Yunlong station",
        download_url="https://example.com/station.jpg",
        license_name="CC BY 4.0",
        license_tier="attribution-required",
        author="Ada",
    )
    right = image_search.ImageHit(
        provider="wikimedia",
        title="Chongqing Jiefangbei",
        download_url="https://example.com/bei.jpg",
        license_name="CC BY-SA 4.0",
        license_tier="attribution-required",
        author="Ada",
        source_page_url="https://commons.wikimedia.org/wiki/File:Jiefangbei.jpg",
    )
    groups = ("Chongqing|重庆", "Jiefangbei|解放碑")
    assert image_search.missing_required_terms(wrong, groups)
    assert image_search.missing_required_terms(right, groups) == []


def test_openverse_parser_drops_noncommercial_results() -> None:
    hits = image_search._parse_openverse({
        "results": [
            {"title": "blocked", "license": "by-nc", "url": "https://cdn.example/a.jpg"},
            {
                "title": "kept",
                "license": "by-sa",
                "license_url": "https://creativecommons.org/licenses/by-sa/4.0/",
                "url": "https://cdn.example/b.jpg",
                "creator": "Ada",
                "width": 1600,
                "height": 1000,
            },
        ]
    })
    assert [hit.title for hit in hits] == ["kept"]
    assert hits[0].license_tier == "attribution-required"


@pytest.mark.asyncio
async def test_acquire_saves_one_licensed_image(tmp_path: Path, monkeypatch) -> None:
    image = Image.new("RGB", (1400, 900), "red")
    target = tmp_path / "source.png"
    image.save(target, "PNG")
    payload = target.read_bytes()
    hit = image_search.ImageHit(
        provider="wikimedia",
        title="Chongqing Jiefangbei monument",
        download_url="https://upload.wikimedia.org/jiefangbei.jpg",
        source_page_url="https://commons.wikimedia.org/wiki/File:Jiefangbei.jpg",
        license_name="CC BY-SA 4.0",
        license_url="https://creativecommons.org/licenses/by-sa/4.0/",
        license_tier="attribution-required",
        author="Ada",
        width=1400,
        height=900,
    )

    async def search(session, name, request, license_filter):
        assert name == "openverse"
        return [hit]

    async def download(session, url):
        assert url == hit.download_url
        return payload

    monkeypatch.setattr(image_search, "_provider_chain", lambda pinned: ["openverse"])
    monkeypatch.setattr(image_search, "_search_provider", search)
    monkeypatch.setattr(image_search, "_download_bytes", download)

    result = await image_search.acquire_image(
        query="Chongqing Jiefangbei monument",
        output_dir=str(tmp_path / "images"),
        filename="jiefangbei.jpg",
        required_terms=["Chongqing", "Jiefangbei|Liberation Monument"],
        slide="3",
    )

    assert result["status"] == "Sourced"
    assert result["license_tier"] == "attribution-required"
    assert "Ada" in result["attribution_text"]
    assert Path(result["path"]).is_file()
    saved = json.loads((tmp_path / "images" / "image_sources.json").read_text(encoding="utf-8"))
    assert saved["items"][0]["filename"] == "jiefangbei.png"
    assert saved["items"][0]["selection_method"] == "metadata-ranked"
    assert saved["items"][0]["attribution_required"] is True


@pytest.mark.asyncio
async def test_acquire_reports_needs_manual_when_nothing_matches(tmp_path: Path, monkeypatch) -> None:
    async def search(session, name, request, license_filter):
        return []

    monkeypatch.setattr(image_search, "_provider_chain", lambda pinned: ["openverse"])
    monkeypatch.setattr(image_search, "_search_provider", search)

    result = await image_search.acquire_image(query="unknown subject", output_dir=str(tmp_path))

    assert result["status"] == "Needs-Manual"
    assert not (tmp_path / "image_sources.json").exists()
