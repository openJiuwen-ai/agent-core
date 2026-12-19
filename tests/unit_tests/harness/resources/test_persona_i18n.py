# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Persona markdown layouts: language dirs, suffixes, and monolingual single-slot."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from openjiuwen.harness.resources.extension_loader import (
    load_agent_template_package,
    localized_markdown_content,
)

pytestmark = pytest.mark.level0

_CJK = re.compile(r"[\u4e00-\u9fff]")


def _write_template(package_dir: Path, *, persona: dict, files: dict[str, str]) -> Path:
    package_dir.mkdir(parents=True, exist_ok=True)
    for relative, text in files.items():
        path = package_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    manifest = package_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "package_type": "agent_template",
                "name": package_dir.name,
                "description": "persona i18n fixture",
                "persona": persona,
            }
        ),
        encoding="utf-8",
    )
    return manifest


def test_persona_language_dirs_fill_distinct_slots(tmp_path: Path) -> None:
    manifest = _write_template(
        tmp_path / "bilingual",
        persona={"dir": "./persona"},
        files={
            "persona/zh/identity.md": "# 中文身份\n",
            "persona/en/identity.md": "# English identity\n",
        },
    )

    identity = load_agent_template_package(manifest).prompt_sections[0].content

    assert identity["cn"].strip() == "# 中文身份"
    assert identity["en"].strip() == "# English identity"
    assert _CJK.search(identity["cn"])
    assert not _CJK.search(identity["en"])


def test_persona_legacy_cn_dir_still_maps_to_cn_slot(tmp_path: Path) -> None:
    (tmp_path / "persona" / "cn").mkdir(parents=True)
    (tmp_path / "persona" / "cn" / "role.md").write_text("你好", encoding="utf-8")
    (tmp_path / "persona" / "en").mkdir(parents=True)
    (tmp_path / "persona" / "en" / "role.md").write_text("hello", encoding="utf-8")

    content = localized_markdown_content(tmp_path / "persona", label="fixture")

    assert content == {"cn": "你好", "en": "hello"}


def test_persona_zh_dir_preferred_over_legacy_cn(tmp_path: Path) -> None:
    (tmp_path / "persona" / "zh").mkdir(parents=True)
    (tmp_path / "persona" / "cn").mkdir(parents=True)
    (tmp_path / "persona" / "zh" / "role.md").write_text("规范中文", encoding="utf-8")
    (tmp_path / "persona" / "cn" / "role.md").write_text("旧中文", encoding="utf-8")

    content = localized_markdown_content(tmp_path / "persona", label="fixture")

    assert content == {"cn": "规范中文"}


def test_persona_suffix_files_bucket_by_language(tmp_path: Path) -> None:
    manifest = _write_template(
        tmp_path / "suffixed",
        persona={"dir": "./persona"},
        files={
            "persona/role.zh.md": "中文角色",
            "persona/role.en.md": "English role",
            "persona/notes.md": "should not mix into bilingual buckets",
        },
    )

    identity = load_agent_template_package(manifest).prompt_sections[0].content

    assert identity == {"cn": "中文角色", "en": "English role"}
    assert "should not mix" not in identity["cn"]
    assert "should not mix" not in identity["en"]


def test_persona_flat_markdown_fills_single_cn_slot(tmp_path: Path) -> None:
    manifest = _write_template(
        tmp_path / "flat",
        persona={"dir": "./persona"},
        files={"persona/role.md": "只有中文"},
    )

    identity = load_agent_template_package(manifest).prompt_sections[0].content

    assert identity == {"cn": "只有中文"}
    assert "en" not in identity


def test_empty_language_dir_falls_back_to_flat_markdown(tmp_path: Path) -> None:
    """Empty persona/en/ must not block flat *.md (lang dirs only win when non-empty)."""
    manifest = _write_template(
        tmp_path / "empty-en",
        persona={"dir": "./persona"},
        files={"persona/role.md": "平铺正文"},
    )
    (manifest.parent / "persona" / "en").mkdir(parents=True, exist_ok=True)

    identity = load_agent_template_package(manifest).prompt_sections[0].content

    assert identity == {"cn": "平铺正文"}
    assert "en" not in identity


def test_persona_language_declaration_selects_en_slot(tmp_path: Path) -> None:
    manifest = _write_template(
        tmp_path / "en-only",
        persona={"dir": "./persona", "language": "en"},
        files={"persona/role.md": "English only persona"},
    )

    identity = load_agent_template_package(manifest).prompt_sections[0].content

    assert identity == {"en": "English only persona"}
