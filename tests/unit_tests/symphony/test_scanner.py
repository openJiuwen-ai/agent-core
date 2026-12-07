# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for trusted local Skill folder discovery and manifest normalization."""

from __future__ import annotations

import json
import os
import stat
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import openjiuwen.symphony.shared.fingerprint.safe_filesystem as safe_filesystem_module
import openjiuwen.symphony.shared.fingerprint.scanner as scanner_module
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.symphony.shared.fingerprint import (
    DataTypeVocabulary,
    SkillFolderScanner,
    SkillManifestParser,
    build_source_snapshot,
    normalize_capability_type,
    normalize_io_specs,
)


def _write_skill(folder: Path, frontmatter: str, body: str = "Skill instructions.") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    entrypoint = folder / "SKILL.md"
    entrypoint.write_text(f"---\n{frontmatter.rstrip()}\n---\n{body}\n", encoding="utf-8")
    return entrypoint


def test_parser_populates_descriptor_fields_and_keeps_skill_md_as_semantic_input(tmp_path: Path) -> None:
    entrypoint = _write_skill(
        tmp_path / "media-tool",
        """
capability_id: media-transcode
capability_type: workflow-node-v2
name: Media Transcode
description: Convert structured media requests.
category: Media
tags: [video, conversion, video]
inputs:
  request:
    type: application/json
    description: Conversion request
  api_key:
    type: string
    default: should-not-be-retained
outputs:
  - name: rendered_video
    type: video/mp4
    description: Rendered result
""",
        body="# Procedure\nUse the request exactly as documented.",
    )

    parsed = SkillManifestParser().parse(entrypoint, root=tmp_path, display_path="media-tool/SKILL.md")

    assert parsed.ok
    assert parsed.descriptor is not None
    assert parsed.descriptor.capability_id == "media-transcode"
    assert parsed.descriptor.capability_type == "workflow-node-v2"
    assert parsed.descriptor.name == "Media Transcode"
    assert parsed.descriptor.description == "Convert structured media requests."
    assert parsed.descriptor.classification == "Media"
    assert parsed.descriptor.tags == ("video", "conversion")
    assert parsed.descriptor.inputs[0].name == "request"
    assert parsed.descriptor.inputs[0].type == "json"
    assert parsed.descriptor.inputs[1].default is None
    assert parsed.descriptor.inputs[1].metadata["default_redacted"] is True
    assert parsed.descriptor.outputs[0].type == "mp4"
    assert parsed.semantic_content == entrypoint.read_bytes().decode("utf-8")
    assert parsed.descriptor.semantic_content == parsed.semantic_content
    assert any(item.code == "sensitive_default_redacted" for item in parsed.diagnostics)


def test_serializable_parser_and_scan_views_exclude_semantic_source_content(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    entrypoint = _write_skill(
        root / "credentialed",
        """
name: credentialed
description: Uses a caller-provided credential.
inputs:
  api_key:
    type: string
    default: FRONTMATTER-CREDENTIAL
""",
        body="# Procedure\nUse BODY-ONLY-SECRET while executing the capability.",
    )

    parsed = SkillManifestParser().parse(entrypoint, root=root)
    scan = SkillFolderScanner(root).scan()

    assert parsed.descriptor is not None
    assert "FRONTMATTER-CREDENTIAL" in parsed.descriptor.semantic_content
    assert "BODY-ONLY-SECRET" in parsed.descriptor.semantic_content
    assert scan.capabilities[0].semantic_content == parsed.descriptor.semantic_content

    parser_payload = parsed.to_dict()
    descriptor_payload = parsed.to_descriptor_data()
    scan_payload = scan.to_dict()
    serialized_payloads = json.dumps(
        [parser_payload, descriptor_payload, scan_payload],
        ensure_ascii=False,
        sort_keys=True,
    )

    assert "semantic_content" not in parser_payload
    assert descriptor_payload is not None and "semantic_content" not in descriptor_payload
    assert "semantic_content" not in scan_payload["capabilities"][0]
    assert "FRONTMATTER-CREDENTIAL" not in serialized_payloads
    assert "BODY-ONLY-SECRET" not in serialized_payloads


def test_parser_normalizes_unquoted_yaml_dates_before_json_serialization(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    unquoted_entrypoint = _write_skill(
        root / "unquoted-date",
        """
released_on: 2026-08-08
metadata:
  history:
    - 2026-08-07
inputs:
  cutoff:
    type: date
    default: 2026-08-08
""",
    )
    quoted_entrypoint = _write_skill(
        root / "quoted-date",
        """
released_on: "2026-08-08"
metadata:
  history:
    - "2026-08-07"
inputs:
  cutoff:
    type: date
    default: "2026-08-08"
""",
    )

    unquoted = SkillManifestParser().parse(unquoted_entrypoint, root=root)
    quoted = SkillManifestParser().parse(quoted_entrypoint, root=root)
    scan = SkillFolderScanner(root).scan()

    assert unquoted.frontmatter["released_on"] == "2026-08-08"
    assert unquoted.frontmatter["metadata"]["history"] == ["2026-08-07"]
    assert unquoted.frontmatter["inputs"]["cutoff"]["default"] == "2026-08-08"
    assert unquoted.frontmatter == quoted.frontmatter
    json.dumps(unquoted.frontmatter)
    json.dumps(quoted.frontmatter)
    json.dumps(scan.to_dict())


def test_scanner_is_deterministic_and_hashes_only_safe_recursive_assets(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    alpha = skills_root / "alpha"
    _write_skill(
        alpha,
        "name: alpha\ndescription: Alpha skill\ninputs:\n  prompt:\n    type: text",
    )
    safe_asset = alpha / "assets" / "guide.md"
    safe_asset.parent.mkdir()
    safe_asset.write_text("safe-v1", encoding="utf-8")
    (alpha / ".env.production").write_text("TOKEN=first", encoding="utf-8")
    (alpha / "credentials.json").write_text('{"token": "first"}', encoding="utf-8")
    cache_asset = alpha / "cache" / "cached.txt"
    cache_asset.parent.mkdir()
    cache_asset.write_text("cache-v1", encoding="utf-8")
    git_asset = alpha / ".git" / "config"
    git_asset.parent.mkdir()
    git_asset.write_text("git-v1", encoding="utf-8")
    bytecode_asset = alpha / "__pycache__" / "module.pyc"
    bytecode_asset.parent.mkdir()
    bytecode_asset.write_bytes(b"cache-v1")
    key_asset = alpha / "keys" / "private.pem"
    key_asset.parent.mkdir()
    key_asset.write_text("private-v1", encoding="utf-8")

    _write_skill(
        skills_root / "zulu",
        "name: zulu\ndescription: Zulu skill\noutputs:\n  summary:\n    type: markdown",
    )
    external = tmp_path / "outside.txt"
    external.write_text("outside-v1", encoding="utf-8")
    try:
        (alpha / "external-link.txt").symlink_to(external)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege is unavailable")
        raise

    first = SkillFolderScanner(skills_root).scan()
    second = SkillFolderScanner(skills_root).scan()

    assert [item.capability_id for item in first] == ["alpha", "zulu"]
    assert first.to_dict() == second.to_dict()
    assert first.source_snapshot == second.source_snapshot
    assert build_source_snapshot(first) == first.source_snapshot
    assert first.source_snapshot.capability_count == 2
    different_source = SkillFolderScanner(skills_root, source="another-provider").scan()
    assert different_source.source_snapshot.snapshot_id != first.source_snapshot.snapshot_id
    assert different_source.source_snapshot.metadata["protocol"] == "symphony-source-snapshot-v1"
    assert first.io_name_vocabulary.observed_terms == ("prompt", "summary")
    assert first.io_name_vocabulary.resolve("Prompt").normalized_value == "prompt"
    assert first.io_name_vocabulary.resolve("not-observed").normalized_value is None
    assert first.io_name_vocabulary.to_dict() == second.io_name_vocabulary.to_dict()
    alpha_descriptor = first[0]
    assert alpha_descriptor.metadata["asset_paths"] == ["assets/guide.md", "SKILL.md"]
    assert "outside-v1" not in alpha_descriptor.semantic_content
    first_hash = alpha_descriptor.content_hash

    (alpha / ".env.production").write_text("TOKEN=second", encoding="utf-8")
    (alpha / "credentials.json").write_text('{"token": "second"}', encoding="utf-8")
    cache_asset.write_text("cache-v2", encoding="utf-8")
    git_asset.write_text("git-v2", encoding="utf-8")
    bytecode_asset.write_bytes(b"cache-v2")
    key_asset.write_text("private-v2", encoding="utf-8")
    external.write_text("outside-v2", encoding="utf-8")
    excluded_change = SkillFolderScanner(skills_root).scan()

    assert excluded_change[0].content_hash == first_hash
    assert excluded_change.source_snapshot == first.source_snapshot

    safe_asset.write_text("safe-v2", encoding="utf-8")
    safe_change = SkillFolderScanner(skills_root).scan()

    assert safe_change[0].content_hash != first_hash
    assert safe_change.source_snapshot != first.source_snapshot
    assert any(item.code == "symlink_skipped" for item in safe_change.diagnostics)


def test_scanner_never_traverses_symlinked_skill_directories(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    external_skill = tmp_path / "external" / "not-visible"
    _write_skill(external_skill, "name: hidden")
    try:
        (root / "linked-skill").symlink_to(external_skill, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege is unavailable")
        raise
    _write_skill(root / "visible", "name: visible")

    result = SkillFolderScanner(root).scan()

    assert [item.capability_id for item in result] == ["visible"]
    assert any(item.code == "symlink_skipped" and item.path == "linked-skill" for item in result.diagnostics)


def test_scanner_uses_path_io_without_anchored_open_support(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "visible", "name: visible")
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)

    result = SkillFolderScanner(root).scan()

    assert [item.capability_id for item in result] == ["visible"]


def test_regular_file_open_includes_binary_flag_when_available(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "asset.txt"
    target.write_bytes(b"line-one\r\nline-two\r\n")
    original_open = safe_filesystem_module.os.open
    binary_flag = 1 << 29
    observed_flags: list[int] = []

    def recording_open(path, flags, mode=0o777):
        observed_flags.append(flags)
        return original_open(path, flags & ~binary_flag, mode)

    monkeypatch.setattr(safe_filesystem_module.os, "O_BINARY", binary_flag, raising=False)
    monkeypatch.setattr(safe_filesystem_module, "supports_anchored_open", lambda: False)
    monkeypatch.setattr(safe_filesystem_module.os, "open", recording_open)

    descriptor = safe_filesystem_module.open_regular_file_no_follow(target, root=tmp_path)

    assert descriptor is not None
    os.close(descriptor)
    assert observed_flags and observed_flags[0] & binary_flag


def test_fallback_directory_rejected_before_enumeration(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(scanner_module, "supports_anchored_open", lambda: False)

    def reject_directory(root, path, *, directory=False):
        assert root == path == tmp_path
        assert directory is True
        return False

    monkeypatch.setattr(scanner_module, "is_checked_path_beneath", reject_directory)

    def unexpected_scandir(*args):
        pytest.fail("directory must be validated before enumeration")

    monkeypatch.setattr(scanner_module.os, "scandir", unexpected_scandir)
    with pytest.raises(OSError, match="configured root"):
        scanner_module._read_directory_entries(
            tmp_path, root=tmp_path, max_directories=2, max_entries=2, budget=scanner_module._ScanBudget(),
        )


def test_anchored_directory_rejects_outside_root_before_open(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(safe_filesystem_module, "supports_anchored_open", lambda: True)

    def unexpected_open(*args, **kwargs):
        pytest.fail("out-of-root paths must be rejected before opening any directory")

    monkeypatch.setattr(safe_filesystem_module, "_opened_directory_descriptor", unexpected_open)
    assert safe_filesystem_module.open_directory_no_follow(tmp_path / "other", root=tmp_path / "root") is None


@pytest.mark.parametrize("reparse_tag", [0xA0000003, 0xA000000C])
def test_link_stat_recognizes_windows_tags(reparse_tag: int) -> None:
    assert safe_filesystem_module.is_link_stat(SimpleNamespace(st_mode=stat.S_IFDIR, st_reparse_tag=reparse_tag))


@pytest.mark.parametrize("operation", ["directory_scan", "manifest_parse"])
def test_anchored_ancestor_open_failure_stops_io(tmp_path: Path, monkeypatch, operation: str) -> None:
    root = tmp_path.resolve()
    manifest = _write_skill(root / "skill", "name: Test skill\ndescription: Test description")
    original_open = os.open
    original_close = os.close
    root_fd = 501
    directory_flags = 0x200000
    opened = []
    closed = []

    def open_for_test(path, flags, mode=0o777, *, dir_fd=None):
        if flags == directory_flags:
            opened.append((path, dir_fd))
            if path == root and dir_fd is None:
                return root_fd
            if path == "skill" and dir_fd == root_fd:
                raise PermissionError("anchored directory open denied")
            pytest.fail("unexpected anchored open")
        if Path(path) == manifest or path == manifest.name:
            pytest.fail("manifest must not be opened after anchored traversal fails")
        return original_open(path, flags, mode, dir_fd=dir_fd)

    def close_for_test(fd):
        if fd == root_fd:
            closed.append(fd)
        else:
            original_close(fd)

    def unexpected_scandir(*args):
        pytest.fail("directory must not be enumerated after anchored traversal fails")

    with monkeypatch.context() as patch:
        patch.setattr(safe_filesystem_module, "supports_anchored_open", lambda: True)
        patch.setattr(safe_filesystem_module, "_directory_flags", lambda: directory_flags)
        patch.setattr(os, "open", open_for_test)
        patch.setattr(os, "close", close_for_test)
        if operation == "directory_scan":
            patch.setattr(scanner_module, "supports_anchored_open", lambda: True)
            patch.setattr(os, "scandir", unexpected_scandir)
            with pytest.raises(PermissionError, match="anchored directory open denied"):
                scanner_module._read_directory_entries(
                    manifest.parent, root=root, max_directories=2, max_entries=2,
                    budget=scanner_module._ScanBudget(),
                )
        else:
            parsed = SkillManifestParser().parse(manifest, root=root)
            assert not parsed.ok
            assert parsed.descriptor is None
            assert any(item.code == "manifest_read_failed" for item in parsed.diagnostics)

    assert opened == [(root, None), ("skill", root_fd)]
    assert closed == [root_fd]


def test_fallback_closes_descriptor_when_path_recheck_fails(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "asset.txt"
    target.write_text("asset", encoding="utf-8")
    validated = iter((True, False))
    monkeypatch.setattr(safe_filesystem_module, "supports_anchored_open", lambda: False)
    monkeypatch.setattr(safe_filesystem_module, "is_checked_path_beneath", lambda *args: next(validated))
    original_close = os.close
    closed = []

    def record_close(descriptor):
        original_close(descriptor)
        closed.append(descriptor)

    monkeypatch.setattr(safe_filesystem_module.os, "close", record_close)
    assert safe_filesystem_module.open_regular_file_no_follow(target, root=tmp_path) is None
    assert len(closed) == 1


def test_scanner_skips_reparse_point_directories(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "skills"
    hidden = root / "junction" / "hidden"
    _write_skill(hidden, "name: hidden")
    _write_skill(root / "visible", "name: visible")
    original_scandir = scanner_module.os.scandir
    junction_tag = 0xA0000003

    class FakeDirectoryEntry:
        def __init__(self, path: Path, *, is_reparse_point: bool = False) -> None:
            self.name = path.name
            self._path = path
            self._is_reparse_point = is_reparse_point

        def stat(self, *, follow_symlinks: bool = True):
            del follow_symlinks
            path_stat = self._path.lstat()
            return SimpleNamespace(
                st_mode=path_stat.st_mode,
                st_reparse_tag=junction_tag if self._is_reparse_point else None,
            )

    def fake_scandir(path):
        is_root = os.fstat(path).st_ino == root.stat().st_ino if isinstance(path, int) else Path(path) == root
        if is_root:
            entries = [
                FakeDirectoryEntry(root / "junction", is_reparse_point=True),
                FakeDirectoryEntry(root / "visible"),
            ]
            return nullcontext(iter(entries))
        return original_scandir(path)

    monkeypatch.setattr(scanner_module.stat, "IO_REPARSE_TAG_MOUNT_POINT", junction_tag, raising=False)
    monkeypatch.setattr(scanner_module.os, "scandir", fake_scandir)

    result = SkillFolderScanner(root).scan()

    assert [item.capability_id for item in result] == ["visible"]
    assert any(item.code == "symlink_skipped" and item.path == "junction" for item in result.diagnostics)


def test_scanner_allows_non_link_reparse_points() -> None:
    placeholder_tag = 0x9000001A
    path_stat = SimpleNamespace(st_mode=stat.S_IFREG, st_reparse_tag=placeholder_tag)

    assert not safe_filesystem_module.is_link_stat(path_stat)


def test_windows_fallback_rejects_symlinked_ancestor(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "skills"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "SKILL.md").write_text("secret", encoding="utf-8")
    try:
        (root / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Windows symlink privilege is unavailable")
    monkeypatch.setattr(safe_filesystem_module, "supports_anchored_open", lambda: False)

    assert safe_filesystem_module.open_regular_file_no_follow(root / "linked" / "SKILL.md", root=root) is None


def test_scanner_rejects_manifest_changed_between_parse_and_asset_hash(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "skills"
    skill = root / "mutable"
    _write_skill(skill, "name: before\ndescription: Original description", body="ORIGINAL")
    original_hash = scanner_module._hash_safe_assets

    def replace_then_hash(skill_root: Path, **kwargs: Any):
        _write_skill(skill_root, "name: after\ndescription: Replacement description", body="REPLACED")
        return original_hash(skill_root, **kwargs)

    monkeypatch.setattr(scanner_module, "_hash_safe_assets", replace_then_hash)

    result = SkillFolderScanner(root).scan()

    assert result.capabilities == ()
    assert any(
        item.code == "manifest_changed_during_scan" and item.path == "mutable/SKILL.md" for item in result.diagnostics
    )
    assert "ORIGINAL" not in result.to_dict().__repr__()
    assert "REPLACED" not in result.to_dict().__repr__()


def test_scanner_rejects_root_that_becomes_unreadable_after_validation(tmp_path: Path, monkeypatch) -> None:
    scan_root = tmp_path / "skills"
    _write_skill(scan_root / "visible", "name: visible")
    original_scandir = scanner_module.os.scandir

    def fail_root_scan(path):
        is_root = os.fstat(path).st_ino == scan_root.stat().st_ino if isinstance(path, int) else Path(path) == scan_root
        if is_root:
            raise PermissionError("unreadable")
        return original_scandir(path)

    monkeypatch.setattr(scanner_module.os, "scandir", fail_root_scan)

    with pytest.raises(BaseError) as caught:
        SkillFolderScanner(scan_root).scan()

    assert caught.value.status is StatusCode.COMPONENT_SYMPHONY_INVENTORY_INVALID


def test_scanner_reports_bad_items_and_continues(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "good", "name: good")
    bad = root / "bad"
    bad.mkdir(parents=True)
    (bad / "SKILL.md").write_text("---\nname: [unterminated\n---\nbody", encoding="utf-8")

    result = SkillFolderScanner(root).scan()

    assert [item.capability_id for item in result] == ["good"]
    assert any(item.code == "invalid_frontmatter" and item.path == "bad/SKILL.md" for item in result.diagnostics)


def test_scanner_isolates_unexpected_item_load_errors(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "good", "name: good")
    _write_skill(root / "broken", "name: broken")

    class FaultyParser(SkillManifestParser):
        def parse(self, entrypoint: Path, *args: Any, **kwargs: Any):
            if entrypoint.parent.name == "broken":
                raise TypeError("synthetic item failure with sensitive details")
            return super().parse(entrypoint, *args, **kwargs)

    result = SkillFolderScanner(root, parser=FaultyParser()).scan()

    assert [item.capability_id for item in result] == ["good"]
    diagnostic = next(item for item in result.diagnostics if item.code == "skill_load_failed")
    assert diagnostic.severity == "error"
    assert diagnostic.path == "broken/SKILL.md"
    assert diagnostic.capability_id == "broken"
    assert diagnostic.details == {"error_type": "TypeError"}
    serialized = json.dumps(result.to_dict(), ensure_ascii=False)
    assert "synthetic item failure" not in serialized
    assert "TypeError" in serialized


def test_scanner_isolates_unexpected_asset_hash_errors(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "good", "name: good")
    _write_skill(root / "broken", "name: broken")
    original_hash = scanner_module._hash_safe_assets

    def fail_broken(skill_root: Path, *args: Any, **kwargs: Any):
        if skill_root.name == "broken":
            raise OSError("synthetic asset failure with sensitive details")
        return original_hash(skill_root, *args, **kwargs)

    monkeypatch.setattr(scanner_module, "_hash_safe_assets", fail_broken)

    result = SkillFolderScanner(root).scan()

    assert [item.capability_id for item in result] == ["good"]
    diagnostic = next(item for item in result.diagnostics if item.code == "skill_asset_hash_failed")
    assert diagnostic.severity == "error"
    assert diagnostic.path == "broken/SKILL.md"
    assert diagnostic.capability_id == "broken"
    assert diagnostic.details == {"error_type": "OSError"}
    assert "synthetic asset failure" not in json.dumps(result.to_dict(), ensure_ascii=False)


def test_scanner_propagates_framework_item_load_errors(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "broken", "name: broken")
    expected = build_error(StatusCode.COMPONENT_SYMPHONY_CONFIG_ERROR, reason="synthetic config failure")

    class FaultyParser(SkillManifestParser):
        def parse(self, entrypoint: Path, *args: Any, **kwargs: Any):
            raise expected

    with pytest.raises(BaseError) as caught:
        SkillFolderScanner(root, parser=FaultyParser()).scan()

    assert caught.value is expected


def test_recursive_yaml_is_isolated_as_one_manifest_diagnostic(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "good", "name: good")
    bad = root / "recursive"
    bad.mkdir(parents=True)
    (bad / "SKILL.md").write_text(
        "---\nname: recursive\nmetadata: &loop\n  - *loop\n---\nbody\n",
        encoding="utf-8",
    )

    result = SkillFolderScanner(root).scan()

    assert [item.capability_id for item in result] == ["good"]
    assert any(
        item.code == "unsafe_frontmatter_structure" and item.path == "recursive/SKILL.md" for item in result.diagnostics
    )


def test_asset_hash_limits_reject_only_the_oversized_skill(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "good", "name: good")
    large = root / "large"
    _write_skill(large, "name: large")
    (large / "asset.bin").write_bytes(b"x" * 256)

    result = SkillFolderScanner(root, max_asset_file_bytes=128).scan()

    assert [item.capability_id for item in result] == ["good"]
    assert any(
        item.code == "asset_size_limit_exceeded" and item.capability_id == "large" for item in result.diagnostics
    )


def test_secret_named_directories_and_camel_case_files_are_excluded(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    skill = root / "safe"
    _write_skill(skill, "name: safe")
    safe_asset = skill / "assets" / "guide.md"
    safe_asset.parent.mkdir()
    safe_asset.write_text("safe", encoding="utf-8")
    for directory_name in ("tokens", "passwords", "clientSecrets"):
        hidden = skill / directory_name / "current.txt"
        hidden.parent.mkdir()
        hidden.write_text("must-not-hash", encoding="utf-8")
    for file_name in ("apiKey.json", "clientSecret.txt", "accessToken.txt"):
        (skill / file_name).write_text("must-not-hash", encoding="utf-8")

    result = SkillFolderScanner(root).scan()

    assert result[0].metadata["asset_paths"] == ["assets/guide.md", "SKILL.md"]


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("max_directory_entries", 1),
        ("max_entrypoints", 1),
        ("max_scan_directories", 1),
        ("max_scan_asset_files", 1),
        ("max_scan_asset_bytes", 1),
    ],
)
def test_whole_scan_limits_abort_instead_of_publishing_partial_inventory(
    tmp_path: Path,
    setting: str,
    value: int,
) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "alpha", "name: alpha")
    _write_skill(root / "beta", "name: beta")
    scanner = SkillFolderScanner(root, **cast(Any, {setting: value}))

    with pytest.raises(BaseError) as caught:
        scanner.scan()

    assert caught.value.status is StatusCode.COMPONENT_SYMPHONY_INVENTORY_INVALID


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("max_depth", True),
        ("max_asset_files", False),
    ],
)
def test_scanner_rejects_boolean_integer_settings(
    tmp_path: Path,
    setting: str,
    value: bool,
) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "visible", "name: visible")
    scanner = SkillFolderScanner(root, **cast(Any, {setting: value}))

    with pytest.raises(BaseError) as caught:
        scanner.scan()

    assert caught.value.status is StatusCode.COMPONENT_SYMPHONY_CONFIG_ERROR


def test_scanner_rejects_traversal_and_every_member_of_duplicate_id_group(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root / "first", "capability_id: Shared\nname: First")
    _write_skill(root / "second", "capability_id: shared\nname: Second")
    _write_skill(root / "unsafe", "capability_id: ../escape\nname: Unsafe")
    _write_skill(root / "unsafe-name", "name: ../../escape")
    _write_skill(root / "unique", "name: unique")

    result = SkillFolderScanner(root).scan()

    assert [item.capability_id for item in result] == ["unique"]
    duplicate_diagnostics = [item for item in result.diagnostics if item.code == "duplicate_capability_id"]
    assert len(duplicate_diagnostics) == 2
    assert {item.capability_id for item in duplicate_diagnostics} == {"Shared", "shared"}
    assert sum(item.code == "unsafe_capability_id" for item in result.diagnostics) == 2


def test_scanner_respects_max_depth(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "name: root-skill")
    _write_skill(root / "one", "name: one")
    _write_skill(root / "one" / "two", "name: two")

    result = SkillFolderScanner(root, max_depth=1).scan()

    assert [item.capability_id for item in result] == ["one", "root-skill"]


def test_invalid_root_uses_symphony_status_code(tmp_path: Path) -> None:
    with pytest.raises(BaseError) as caught:
        SkillFolderScanner(tmp_path / "missing").scan()

    assert caught.value.status == StatusCode.COMPONENT_SYMPHONY_INVENTORY_INVALID


def test_data_type_and_io_normalization_are_deterministic_and_extensible() -> None:
    vocabulary = DataTypeVocabulary.default()

    assert vocabulary.version == "data-type-v1"
    assert vocabulary.resolve("application/json").normalized_value == "json"
    assert vocabulary.resolve("new-vendor-format").normalized_value == "unknown"
    assert vocabulary.is_subtype("png", "file")
    assert normalize_capability_type("subagent") == "agent"
    assert normalize_capability_type("vendor-specific-kind") == "vendor-specific-kind"

    items = normalize_io_specs(
        {
            "User Prompt": "string",
            "document": {"type": "application/pdf", "required": False},
        },
        direction="input",
    )

    assert [(item.name, item.type, item.required) for item in items] == [
        ("user_prompt", "text", True),
        ("document", "pdf", False),
    ]
