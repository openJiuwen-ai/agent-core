# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Restore selected pages from an accepted PPT checkpoint."""

import json
import shutil
import tempfile
from pathlib import Path

from pptx import Presentation

from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import export_deck, page_files, pages_directory
from openjiuwen.rsi.artifact_rsi.ppt_opt.versions import ArtifactRecord, assign_artifact, commit_run, resolve_artifact


def _slide_ids(pptx: Path) -> list[int]:
    return list(range(1, len(Presentation(pptx).slides) + 1))


async def restore_html_pages(
    workspace: Path, candidate: Path, baseline: Path, numbers: list[int], request_id: str,
) -> dict:
    """Restore selected HTML from the checkpoint without invoking an Agent."""
    index_path = workspace / "artifact_index.json"
    if index_path.is_file():
        for entry in reversed(json.loads(index_path.read_text(encoding="utf-8")).get("runs", [])):
            if entry.get("request_id") == request_id and entry.get("status") == "success":
                recovered = resolve_artifact(workspace, entry["file_uri"])
                if recovered.is_file() and pages_directory(recovered).is_dir():
                    return ArtifactRecord(
                        **{key: entry[key] for key in ("artifact_id", "version", "file_uri")}
                    ).model_dump()
                raise ValueError("已登记的逐页回退产物不可用")

    old_root, candidate_root = pages_directory(baseline), pages_directory(candidate)
    old_pages, candidate_pages = page_files(old_root), page_files(candidate_root)
    invalid_scope = not numbers or set(old_pages) != set(candidate_pages) or not set(numbers) <= old_pages.keys()
    if (
        invalid_scope
        or set(_slide_ids(candidate)) != set(candidate_pages) or set(_slide_ids(baseline)) != set(old_pages)
    ):
        raise ValueError("逐页回退需要两个版本具有对应的 HTML 页")
    for original in old_root.rglob("*"):
        if original.is_file() and original not in old_pages.values():
            current = candidate_root / original.relative_to(old_root)
            if not current.is_file() or current.read_bytes() != original.read_bytes():
                raise ValueError("原版本的 HTML 资源无法安全复用")

    assigned = assign_artifact(workspace, operation="restore")
    output = resolve_artifact(workspace, assigned.file_uri)
    output.parent.mkdir(parents=True, exist_ok=True)
    destination = pages_directory(output)
    if output.exists() or destination.parent.exists():
        raise ValueError("逐页回退目标已有文件，无法确认是否已完成")
    with tempfile.TemporaryDirectory(prefix="ppt-restore-", dir=output.parent) as temporary:
        staged = Path(temporary) / "pages"
        converted = Path(temporary) / "restored.pptx"
        shutil.copytree(candidate_root, staged)
        for number in numbers:
            shutil.copyfile(old_pages[number], staged / old_pages[number].name)
        count = await export_deck(staged, converted)
        if _slide_ids(converted) != list(range(1, count + 1)):
            raise ValueError("逐页回退产物的页数与 HTML 不匹配")
        destination.parent.mkdir(exist_ok=False)
        staged.rename(destination)
        converted.replace(output)
        commit_run(
            workspace,
            request_id=request_id,
            operation="restore",
            status="success",
            artifact_id=assigned.artifact_id,
            version=assigned.version,
            file_uri=assigned.file_uri,
        )
    return ArtifactRecord(
        artifact_id=assigned.artifact_id, version=assigned.version, file_uri=assigned.file_uri
    ).model_dump()
