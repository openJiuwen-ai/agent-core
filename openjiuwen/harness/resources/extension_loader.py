# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Load Plugin / AgentTemplate packages into Specs (paths absolutized here)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Literal

import yaml

from openjiuwen.core.common.logging import logger
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.schema.deep_agent_spec import BuiltinToolSpec, ModelSpec, RailSpec
from openjiuwen.harness.schema.extension_spec import (
    AgentRuntimeSpec,
    AgentTemplateSpec,
    McpServerSpec,
    MemorySpec,
    PluginSpec,
    PromptSectionSpec,
    RubricSpec,
    SkillSpec,
)

# Allowed top-level keys when converting legacy plugin YAML before
# ``_load_plugin_legacy_yaml`` cherry-picks the ``PluginSpec`` fields it needs.
_CANONICAL_PLUGIN_YAML_FIELDS = frozenset(
    {
        "schema_version",
        "id",
        "source",
        "name",
        "description",
        "tools",
        "mcps",
        "rails",
        "prompt_sections",
        "skills",
        "metadata",
    }
)

_MANIFEST_NAMES = ("harness_config.yaml", "expert_harness.yaml", "harness.yaml")
_PACKAGE_MANIFEST_NAME = "manifest.json"
_SUBAGENT_MANIFEST_NAME = ".subagent.json"
# Legacy YAML package manifests that need sidecar aggregation + normalization
# before they validate as ``PluginSpec``. Precedence: harness_config.yaml over
# harness.yaml.
_LEGACY_PACKAGE_MANIFEST_NAMES = ("harness_config.yaml", "harness.yaml")
_MCP_DIR_MANIFEST_NAMES = ("mcp.json", "mcps.json", "mcps.yaml")
_MCP_TRANSPORT_ALIASES = {
    "stdio": "stdio",
    "sse": "sse",
    "http": "streamable_http",
    "streamable-http": "streamable_http",
    "streamable_http": "streamable_http",
}
_LEGACY_AGENT_CONTROL_KEYS = {
    "add_general_purpose_agent",
    "completion_timeout",
    "context",
    "default_mode",
    "enable_async_subagent",
    "enable_subagent_runtime",
    "enable_task_loop",
    "enable_task_planning",
    "language",
    "max_iterations",
    "meta",
    "permissions",
    "progressive_tool_enabled",
    "prompt_mode",
    "restrict_to_work_dir",
    "stop_eval_conditions",
    "workspace",
}
# Legacy YAML often listed rail-owned capabilities under ``tools``. Those names
# are RAIL providers, not TOOL providers — remap before PluginSpec build.
_LEGACY_TOOL_TO_RAIL = {
    "todo": "core.task_planning",
    "core.todo": "core.task_planning",
    "lsp": "core.lsp",
    "core.lsp": "core.lsp",
    "ask_user": "core.ask_user",
    "core.ask_user": "core.ask_user",
    "ask_user_tool": "core.ask_user",
    "core.ask_user_tool": "core.ask_user",
    "filesystem": "core.sys_operation",
    "core.filesystem": "core.sys_operation",
    "shell": "core.sys_operation",
    "core.shell": "core.sys_operation",
    "bash": "core.sys_operation",
    "core.bash": "core.sys_operation",
    "powershell": "core.sys_operation",
    "core.powershell": "core.sys_operation",
    "code": "core.sys_operation",
    "core.code": "core.sys_operation",
}


def _find_legacy_yaml_manifest(path: str | Path) -> Path:
    """Locate a legacy ``harness_config.yaml`` / ``expert_harness.yaml`` / ``harness.yaml``.

    Internal helper for ``find_plugin_manifest``'s YAML fallback; not part of
    the public loader surface (there is no standalone legacy-only entry point).
    """
    requested_path = Path(path).expanduser()
    if requested_path.is_dir():
        for manifest_name in _MANIFEST_NAMES:
            manifest = requested_path / manifest_name
            if manifest.is_file():
                return manifest.resolve()
        expected = " or ".join(_MANIFEST_NAMES)
        raise FileNotFoundError(f"{expected} not found: {requested_path}")

    manifest = requested_path
    if manifest.name not in _MANIFEST_NAMES or not manifest.is_file():
        expected = " or ".join(_MANIFEST_NAMES)
        raise FileNotFoundError(f"{expected} not found: {requested_path}")
    return manifest.resolve()


def normalize_package_mcps(mcps: Any, package_dir: str | Path) -> list[dict[str, Any]]:
    """Expand ``{file: .../mcp.json}`` / ``{dir: ...}`` refs and normalize MCP entries.

    Used by Plugin package loading and by AgentTemplate packages whose
    ``manifest.json`` points at an MCP file or directory.
    """
    return _normalize_mcps(mcps, Path(package_dir).expanduser().resolve())


# ---------------------------------------------------------------------------
# Plugin / AgentTemplate package loaders
# ---------------------------------------------------------------------------


def find_plugin_manifest(path: str | Path) -> Path:
    """Locate the manifest for ``load_plugin(path)``.

    An explicit file is parsed as-is (no sibling search). A directory is
    checked for ``manifest.json`` first; once present it is used regardless of
    its ``package_type`` (``load_plugin_package`` rejects the wrong type — no
    legacy YAML fallback is attempted once ``manifest.json`` exists). Only
    when ``manifest.json`` is absent does the legacy
    ``harness_config.yaml`` / ``expert_harness.yaml`` / ``harness.yaml``
    search apply.
    """
    requested_path = Path(path).expanduser()
    if requested_path.is_dir():
        manifest_json = requested_path / _PACKAGE_MANIFEST_NAME
        if manifest_json.is_file():
            return manifest_json.resolve()
        return _find_legacy_yaml_manifest(requested_path)

    if requested_path.name == _PACKAGE_MANIFEST_NAME:
        if not requested_path.is_file():
            raise FileNotFoundError(f"Plugin manifest not found: {requested_path}")
        return requested_path.resolve()
    return _find_legacy_yaml_manifest(requested_path)


def find_agent_template_manifest(path: str | Path) -> Path:
    """Locate the ``manifest.json`` for ``load_agent_template(path)``.

    Only ``manifest.json`` is accepted — no legacy YAML fallback. The caller
    passes either that file directly or a directory containing it.
    """
    requested_path = Path(path).expanduser()
    if requested_path.is_dir():
        manifest_json = requested_path / _PACKAGE_MANIFEST_NAME
        if not manifest_json.is_file():
            raise FileNotFoundError(f"{_PACKAGE_MANIFEST_NAME} not found: {requested_path}")
        return manifest_json.resolve()

    if requested_path.name != _PACKAGE_MANIFEST_NAME or not requested_path.is_file():
        raise FileNotFoundError(f"{_PACKAGE_MANIFEST_NAME} not found: {requested_path}")
    return requested_path.resolve()


def load_plugin_package(manifest_path: str | Path) -> PluginSpec:
    """Parse a Plugin ``manifest.json`` or legacy YAML manifest into a ``PluginSpec``.

    ``manifest_path`` must already be an absolute manifest path (as returned
    by ``find_plugin_manifest``). All resource paths written onto the
    returned ``PluginSpec`` are normalized absolute paths.
    """
    manifest = Path(manifest_path).expanduser().resolve(strict=True)
    if manifest.name == _PACKAGE_MANIFEST_NAME:
        return _load_plugin_manifest_json(manifest)
    return _load_plugin_legacy_yaml(manifest)


def load_agent_template_package(manifest_path: str | Path) -> AgentTemplateSpec:
    """Parse a root ``package_type=agent_template`` ``manifest.json`` into an ``AgentTemplateSpec``.
    """
    manifest = Path(manifest_path).expanduser().resolve(strict=True)
    if manifest.name != _PACKAGE_MANIFEST_NAME:
        raise ValueError(f"AgentTemplate manifest must be named {_PACKAGE_MANIFEST_NAME!r}: {manifest}")
    package_root = manifest.parent.resolve(strict=True)
    payload = _read_json_mapping(manifest)
    if payload.get("package_type") != "agent_template":
        raise ValueError(
            f"{manifest} declares package_type={payload.get('package_type')!r}, expected 'agent_template'"
        )

    template_name = payload.get("name")
    if not isinstance(template_name, str) or not template_name.strip():
        raise ValueError(f"AgentTemplate manifest {manifest} is missing required non-empty 'name'")
    description = payload.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(f"AgentTemplate manifest {manifest} is missing required non-empty 'description'")

    base_dir = manifest.parent
    subagents = [
        _load_agent_subtemplate(
            _resolve_new_manifest_path(
                str(item["dir"]), base_dir=base_dir, package_root=package_root, must_be_dir=True
            ),
            package_root=package_root,
        )
        for item in _as_list(payload.get("subagents"))
    ]
    return AgentTemplateSpec(
        agent_card=AgentCard(
            id=template_name.strip(),
            name=template_name.strip(),
            description=description.strip(),
        ),
        model=_build_model_spec(payload.get("model"), base_dir=base_dir, package_root=package_root),
        runtime=_build_runtime_spec(payload.get("runtime"), base_dir=base_dir, package_root=package_root),
        prompt_sections=_build_persona_prompt_sections(
            payload.get("persona"), base_dir=base_dir, package_root=package_root
        ),
        tools=_build_tool_specs(payload.get("tools"), base_dir=base_dir, package_root=package_root),
        mcps=_build_mcp_specs(payload.get("mcps"), base_dir=base_dir, package_root=package_root),
        connectors=_build_connector_names(payload.get("mcps")),
        rails=_build_rail_specs(payload.get("rails"), base_dir=base_dir, package_root=package_root),
        skills=_build_skill_specs(payload.get("skills"), base_dir=base_dir, package_root=package_root),
        memories=[MemorySpec.model_validate(item) for item in _as_list(payload.get("memories"))],
        rubrics=[RubricSpec.model_validate(item) for item in _as_list(payload.get("rubrics"))],
        subagents=subagents,
        metadata=dict(payload.get("metadata") or {}),
    )


async def aload_agent_template_package(manifest_path: str | Path) -> AgentTemplateSpec:
    """Async ``load_agent_template_package``, run in a worker thread."""
    return await asyncio.to_thread(load_agent_template_package, manifest_path)


def _load_plugin_manifest_json(manifest: Path) -> PluginSpec:
    payload = _read_json_mapping(manifest)
    package_type = payload.get("package_type")
    if package_type != "plugin":
        raise ValueError(f"{manifest} declares package_type={package_type!r}, expected 'plugin'")
    for forbidden_key in ("persona", "agent_card", "model", "subagents", "memories", "rubrics"):
        if forbidden_key in payload:
            raise ValueError(f"Plugin manifest {manifest} must not declare {forbidden_key!r}")

    plugin_id = payload.get("id")
    if not plugin_id:
        raise ValueError(f"Plugin manifest {manifest} is missing required 'id'")

    base_dir = manifest.parent
    package_root = base_dir.resolve(strict=True)
    return PluginSpec(
        id=str(plugin_id),
        name=payload.get("name"),
        description=payload.get("description"),
        prompt_sections=_build_prompt_section_specs(
            payload.get("prompt_sections"), base_dir=base_dir, package_root=package_root
        ),
        tools=_build_tool_specs(payload.get("tools"), base_dir=base_dir, package_root=package_root),
        mcps=_build_mcp_specs(payload.get("mcps"), base_dir=base_dir, package_root=package_root),
        rails=_build_rail_specs(payload.get("rails"), base_dir=base_dir, package_root=package_root),
        skills=_build_skill_specs(payload.get("skills"), base_dir=base_dir, package_root=package_root),
        metadata=dict(payload.get("metadata") or {}),
    )


def _load_plugin_legacy_yaml(manifest: Path) -> PluginSpec:
    payload = _normalize_legacy_plugin_yaml(manifest)
    _remap_legacy_tools_to_rails(payload)
    package_dir = manifest.parent
    plugin_id = str(payload.get("id") or package_dir.name)
    return PluginSpec(
        id=plugin_id,
        name=payload.get("name"),
        description=payload.get("description"),
        prompt_sections=[PromptSectionSpec.model_validate(item) for item in payload.get("prompt_sections", [])],
        tools=[
            BuiltinToolSpec.model_validate(_absolutize_legacy_resource(item, package_dir=package_dir, kind="tool"))
            for item in payload.get("tools", [])
        ],
        mcps=[
            McpServerSpec.model_validate(_absolutize_legacy_mcp(item, package_dir=package_dir))
            for item in payload.get("mcps", [])
        ],
        rails=[
            RailSpec.model_validate(_absolutize_legacy_resource(item, package_dir=package_dir, kind="rail"))
            for item in payload.get("rails", [])
        ],
        skills=[
            SkillSpec.model_validate(_absolutize_legacy_skill(item, package_dir=package_dir))
            for item in payload.get("skills", [])
        ],
        metadata=dict(payload.get("metadata") or {}),
    )


def _load_agent_subtemplate(
    subagent_dir: Path,
    *,
    package_root: Path,
    allow_builtin_rails: bool = False,
) -> AgentTemplateSpec:
    manifest = subagent_dir / _SUBAGENT_MANIFEST_NAME
    if not manifest.is_file():
        raise FileNotFoundError(f"{_SUBAGENT_MANIFEST_NAME} not found for subagent template: {subagent_dir}")
    payload = _read_json_mapping(manifest)
    if "subagents" in payload:
        raise ValueError(
            f"Subagent template {manifest} must not declare 'subagents' "
            "(only the root agent_template may declare direct subagents)"
        )
    if "runtime" in payload:
        raise ValueError(
            f"Subagent template {manifest} must not declare 'runtime' "
            "(only the root agent_template may select an external runtime)"
        )
    agent_name = payload.get("agent_name")
    if not agent_name:
        raise ValueError(f"Subagent template {manifest} is missing required 'agent_name'")

    base_dir = manifest.parent
    agent_card = AgentCard(
        id=str(agent_name),
        name=str(agent_name),
        description=_first_display_description(payload.get("display_description")),
    )
    return AgentTemplateSpec(
        agent_card=agent_card,
        model=_build_model_spec(payload.get("model"), base_dir=base_dir, package_root=package_root),
        prompt_sections=_build_persona_prompt_sections(
            payload.get("persona"), base_dir=base_dir, package_root=package_root
        ),
        tools=_build_tool_specs(payload.get("tools"), base_dir=base_dir, package_root=package_root),
        mcps=_build_mcp_specs(payload.get("mcps"), base_dir=base_dir, package_root=package_root),
        rails=_build_rail_specs(
            payload.get("rails"),
            base_dir=base_dir,
            package_root=package_root,
            allow_builtin=allow_builtin_rails,
        ),
        skills=_build_skill_specs(payload.get("skills"), base_dir=base_dir, package_root=package_root),
    )


def _first_display_description(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    if value.get("en"):
        return str(value["en"])
    if value.get("zh"):
        return str(value["zh"])
    for text in value.values():
        if text:
            return str(text)
    return ""


def _read_json_mapping(path: Path) -> dict[str, Any]:
    # Package manifests are edited on Windows too; tolerate the UTF-8 BOM that
    # Notepad/PowerShell add instead of failing with JSONDecodeError.
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"Manifest must contain a mapping: {path}")
    return payload


def _resolve_new_manifest_path(
    raw_path: str,
    *,
    base_dir: Path,
    package_root: Path,
    must_be_dir: bool,
) -> Path:
    """Resolve a package-relative manifest path field per the new-manifest rules.

    Absolute inputs are rejected; the resolved candidate must stay within
    ``package_root`` and must exist as the expected file/directory kind.
    """
    if Path(raw_path).expanduser().is_absolute():
        raise ValueError(f"manifest path must be package-relative, got absolute path: {raw_path!r}")
    candidate = (base_dir / raw_path).resolve(strict=True)
    if not candidate.is_relative_to(package_root):
        raise ValueError(f"manifest path {raw_path!r} escapes package root {package_root}")
    if must_be_dir and not candidate.is_dir():
        raise ValueError(f"manifest path {raw_path!r} must be a directory: {candidate}")
    if not must_be_dir and not candidate.is_file():
        raise ValueError(f"manifest path {raw_path!r} must be a file: {candidate}")
    return candidate


# Package assets use ``zh`` / ``en`` (same as display_name). Runtime prompt slots stay
# ``cn`` / ``en``; ``zh`` maps into ``cn``. Legacy package-side ``cn`` is still accepted.
_LANGUAGE_SLOT_BY_TOKEN = {"cn": "cn", "zh": "cn", "en": "en"}
_PERSONA_SINGLE_LANGUAGE_TAG = "[persona-single-language]"


def language_slot(token: str | None) -> str | None:
    """Map a package language token to a prompt slot (``zh`` → ``cn``); unknown → ``None``."""
    if not isinstance(token, str):
        return None
    return _LANGUAGE_SLOT_BY_TOKEN.get(token.strip().lower())


def _slot_from_md_stem(path: Path) -> str | None:
    """``persona.zh.md`` / legacy ``AGENT.cn.md`` → slot; plain ``persona.md`` → ``None``."""
    stem = path.stem
    if "." not in stem:
        return None
    return language_slot(stem.rsplit(".", 1)[-1])


def _join_markdown_files(files: list[Path]) -> str:
    return "\n\n".join(path.read_text(encoding="utf-8") for path in files)


def _sorted_markdown_files(root: Path, *, recursive: bool) -> list[Path]:
    iterator = root.rglob("*.md") if recursive else root.glob("*.md")
    return sorted(
        (candidate for candidate in iterator if candidate.is_file()),
        key=lambda candidate: candidate.relative_to(root).as_posix(),
    )


def _warn_single_language(*, label: str, slots: list[str], path: Path) -> None:
    logger.warning(
        "%s %s filled slots %s only (missing bilingual pair): %s",
        _PERSONA_SINGLE_LANGUAGE_TAG,
        label,
        slots,
        path,
    )


def _content_from_slotted_files(files: list[Path]) -> dict[str, str]:
    buckets: dict[str, list[Path]] = {}
    for path in files:
        slot = _slot_from_md_stem(path)
        if slot is None:
            continue
        buckets.setdefault(slot, []).append(path)
    return {slot: _join_markdown_files(paths) for slot, paths in buckets.items()}


def localized_markdown_files(
    files: list[Path],
    *,
    declared_language: str | None = None,
    label: str = "markdown",
) -> dict[str, str]:
    """Build prompt-slot content from an explicit markdown file list.

    Priority: language-suffixed files (``*.zh.md`` / ``*.en.md``, legacy ``*.cn.md``)
    → monolingual bare ``*.md`` into one declared-or-``cn`` slot. Never mirrors one
    body into both ``cn`` and ``en``.
    """
    ordered = sorted(files, key=lambda path: path.as_posix())
    slotted = [path for path in ordered if _slot_from_md_stem(path) is not None]
    if slotted:
        content = _content_from_slotted_files(slotted)
        if content and ("cn" not in content or "en" not in content):
            _warn_single_language(label=label, slots=sorted(content), path=ordered[0].parent)
        return content

    bare = [path for path in ordered if path.suffix.lower() == ".md"]
    if not bare:
        return {}
    slot = language_slot(declared_language) or "cn"
    _warn_single_language(label=label, slots=[slot], path=bare[0].parent)
    return {slot: _join_markdown_files(bare)}


def localized_markdown_content(
    root: Path,
    *,
    declared_language: str | None = None,
    label: str = "persona",
) -> dict[str, str]:
    """Load markdown under ``root`` with layout priority: lang dirs → suffixes → mono.

    Packages should use ``zh`` / ``en``. Runtime slots are ``cn`` / ``en`` (``zh`` → ``cn``).

    1. ``root/{zh|en}/`` (legacy ``cn/`` still accepted; ``zh/`` preferred over ``cn/``)
    2. Else ``*.{zh|en}.md`` (legacy ``*.cn.md``) under ``root`` (bare ``*.md`` not mixed in)
    3. Else all ``*.md`` under ``root`` fill one slot (``persona.language`` or ``cn``)
    """
    lang_dirs: dict[str, Path] = {}
    # Prefer package-canonical ``zh/`` over legacy ``cn/`` when both exist.
    for token in ("zh", "cn", "en"):
        candidate = root / token
        slot = language_slot(token)
        if slot is not None and candidate.is_dir() and slot not in lang_dirs:
            lang_dirs[slot] = candidate

    if lang_dirs:
        content: dict[str, str] = {}
        for slot, directory in lang_dirs.items():
            files = _sorted_markdown_files(directory, recursive=True)
            if files:
                content[slot] = _join_markdown_files(files)
        if content:
            if "cn" not in content or "en" not in content:
                _warn_single_language(label=label, slots=sorted(content), path=root)
            return content
        # Empty zh/cn/en dirs are not authoritative; fall through to suffix / flat.

    all_files = _sorted_markdown_files(root, recursive=True)
    return localized_markdown_files(
        all_files,
        declared_language=declared_language,
        label=label,
    )


def localized_mapping_content(
    value: Any,
    *,
    declared_language: str | None = None,
    label: str = "content",
) -> dict[str, str]:
    """Normalize a string or ``{zh|en: text}`` map (legacy ``cn`` key OK) into slots."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        slot = language_slot(declared_language) or "cn"
        _warn_single_language(label=label, slots=[slot], path=Path(label))
        return {slot: text}
    if isinstance(value, dict):
        content: dict[str, str] = {}
        for key, raw in value.items():
            slot = language_slot(str(key))
            if slot is None or not isinstance(raw, str):
                continue
            text = raw.strip()
            if text and slot not in content:
                content[slot] = text
        if content and ("cn" not in content or "en" not in content):
            _warn_single_language(label=label, slots=sorted(content), path=Path(label))
        return content
    return {}


def _build_persona_prompt_sections(persona: Any, *, base_dir: Path, package_root: Path) -> list[PromptSectionSpec]:
    if not persona:
        return []
    if not isinstance(persona, dict) or "dir" not in persona:
        raise ValueError(f"persona must be a mapping with 'dir': {persona!r}")

    persona_dir = _resolve_new_manifest_path(
        str(persona["dir"]), base_dir=base_dir, package_root=package_root, must_be_dir=True
    )
    declared = persona.get("language") if isinstance(persona.get("language"), str) else None
    content = localized_markdown_content(
        persona_dir,
        declared_language=declared,
        label=f"persona {persona_dir}",
    )
    if not content:
        raise ValueError(f"persona dir {persona_dir} has no markdown files")
    return [PromptSectionSpec(name="identity", content=content, priority=10)]


def _build_model_spec(model_ref: Any, *, base_dir: Path, package_root: Path) -> ModelSpec | None:
    if not model_ref:
        return None
    if not isinstance(model_ref, dict) or "file" not in model_ref:
        raise ValueError(f"model must be a mapping with 'file': {model_ref!r}")

    model_path = _resolve_new_manifest_path(
        str(model_ref["file"]), base_dir=base_dir, package_root=package_root, must_be_dir=False
    )
    payload = _read_json_mapping(model_path)
    model_payload = payload.get("model")
    if model_payload is None:
        raise ValueError(f"model file {model_path} is missing the outer 'model' key")
    return ModelSpec.model_validate(model_payload)


def _build_runtime_spec(
    runtime: Any,
    *,
    base_dir: Path,
    package_root: Path,
) -> AgentRuntimeSpec | None:
    if runtime is None:
        return None
    spec = AgentRuntimeSpec.model_validate(runtime)
    sdk_paths = [
        str(
            _resolve_new_manifest_path(
                raw_path,
                base_dir=base_dir,
                package_root=package_root,
                must_be_dir=False,
            )
        )
        for raw_path in spec.sdk_paths
    ]
    return spec.model_copy(update={"sdk_paths": sdk_paths})


def _build_prompt_section_specs(
    items: Any, *, base_dir: Path, package_root: Path
) -> list[PromptSectionSpec]:
    """Load Plugin prompt sections from ``prompt_sections/*.md`` routed by ``file``.

    ``name`` is the markdown stem. Inline ``name`` + ``content`` entries stay valid.
    """
    specs: list[PromptSectionSpec] = []
    sections_root = (package_root / "prompt_sections").resolve()
    for item in _as_list(items):
        if not isinstance(item, dict):
            raise ValueError(f"prompt_sections entry must be a mapping: {item!r}")
        if "file" not in item:
            specs.append(PromptSectionSpec.model_validate(item))
            continue
        file_path = _resolve_new_manifest_path(
            str(item["file"]), base_dir=base_dir, package_root=package_root, must_be_dir=False
        )
        if not file_path.is_relative_to(sections_root) or file_path.suffix.lower() != ".md":
            raise ValueError(f"prompt_sections file must be a .md under prompt_sections/: {item['file']!r}")
        payload: dict[str, Any] = {
            "name": file_path.stem,
            "content": _section_content(file_path.read_text(encoding="utf-8")),
        }
        if "priority" in item:
            payload["priority"] = item["priority"]
        if "render_params" in item:
            payload["render_params"] = item["render_params"]
        specs.append(PromptSectionSpec.model_validate(payload))
    return specs


def _build_tool_specs(items: Any, *, base_dir: Path, package_root: Path) -> list[BuiltinToolSpec]:
    specs: list[BuiltinToolSpec] = []
    for item in _as_list(items):
        if not isinstance(item, dict) or "file" not in item:
            raise ValueError(f"tool entry must be a mapping with 'file': {item!r}")
        file_path = _resolve_new_manifest_path(
            str(item["file"]), base_dir=base_dir, package_root=package_root, must_be_dir=False
        )
        class_name = item.get("class") or item.get("class_name")
        specs.append(
            BuiltinToolSpec(
                type="harness.tool.file",
                params={"file_path": str(file_path), "class_name": class_name},
            )
        )
    return specs


def _build_rail_specs(
    items: Any,
    *,
    base_dir: Path,
    package_root: Path,
    allow_builtin: bool = False,
) -> list[RailSpec]:
    """Turn manifest ``rails`` into specs.

    An entry is ``{"file", "class"}`` for a rail in the package. With
    ``allow_builtin`` it may also be ``{"type", "params"}`` naming a registered
    rail such as ``core.sys_operation``.
    """
    specs: list[RailSpec] = []
    for item in _as_list(items):
        if not isinstance(item, dict) or "file" not in item:
            if allow_builtin and isinstance(item, dict) and "type" in item:
                specs.append(_builtin_rail_spec(item))
                continue
            expected = "'file' or 'type'" if allow_builtin else "'file'"
            raise ValueError(f"rail entry must be a mapping with {expected}: {item!r}")
        file_path = _resolve_new_manifest_path(
            str(item["file"]), base_dir=base_dir, package_root=package_root, must_be_dir=False
        )
        class_name = item.get("class") or item.get("class_name")
        specs.append(
            RailSpec(
                type="harness.rail.file",
                params={"file_path": str(file_path), "class_name": class_name},
            )
        )
    return specs


def _builtin_rail_spec(item: dict[str, Any]) -> RailSpec:
    """Build the spec for a ``{"type", "params"}`` rail entry; the type must be registered."""
    from openjiuwen.harness.manifest import ensure_builtin_elements_registered
    from openjiuwen.harness.schema.deep_agent_spec import _RAIL_PROVIDER_REGISTRY

    ensure_builtin_elements_registered()
    rail_type = item["type"]
    if not isinstance(rail_type, str) or rail_type not in _RAIL_PROVIDER_REGISTRY:
        raise ValueError(f"unknown rail type {rail_type!r}; registered types: {sorted(_RAIL_PROVIDER_REGISTRY)}")
    params = item.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError(f"rail params must be a mapping: {item!r}")
    return RailSpec(type=rail_type, params=dict(params))


def _build_skill_specs(items: Any, *, base_dir: Path, package_root: Path) -> list[SkillSpec]:
    specs: list[SkillSpec] = []
    seen: set[Path] = set()
    for raw_item in _as_list(items):
        item = {"dir": raw_item} if isinstance(raw_item, str) else raw_item
        if not isinstance(item, dict) or "dir" not in item:
            raise ValueError(f"skill entry must be a mapping with 'dir': {raw_item!r}")
        directory = _resolve_new_manifest_path(
            str(item["dir"]), base_dir=base_dir, package_root=package_root, must_be_dir=True
        )
        _resolve_new_manifest_path(
            "SKILL.md", base_dir=directory, package_root=directory, must_be_dir=False
        )
        if directory in seen:
            raise ValueError(f"duplicate skill directory: {directory}")
        seen.add(directory)
        specs.append(
            SkillSpec(
                dir=str(directory),
                mode=_skill_mode(item.get("mode", "all")),
                enabled_skills=_skill_enabled_list(item.get("enabled_skills")),
            )
        )
    return specs


def _skill_mode(value: Any) -> Literal["all", "auto_list"]:
    if value in ("all", "auto_list"):
        return value
    raise ValueError(f"skill mode must be 'all' or 'auto_list', got {value!r}")


def _skill_enabled_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, list):
        return [str(item) for item in value]
    raise ValueError(f"enabled_skills must be a list, got {value!r}")


def _build_mcp_specs(items: Any, *, base_dir: Path, package_root: Path) -> list[McpServerSpec]:
    specs: list[McpServerSpec] = []
    for item in _as_list(items):
        if not isinstance(item, dict):
            raise ValueError(f"mcp entry must be a mapping: {item!r}")
        if "file" in item and not _looks_like_mcp_server_entry(item):
            mcp_file = _resolve_new_manifest_path(
                str(item["file"]), base_dir=base_dir, package_root=package_root, must_be_dir=False
            )
            mcp_base = mcp_file.parent
            for raw_entry in _mcp_payload_entries(_load_data_file(mcp_file)):
                specs.append(_build_mcp_server_spec(raw_entry, base_dir=mcp_base, package_root=package_root))
            continue
        if "dir" in item and not _looks_like_mcp_server_entry(item):
            mcp_dir = _resolve_new_manifest_path(
                str(item["dir"]), base_dir=base_dir, package_root=package_root, must_be_dir=True
            )
            for raw_entry in _load_mcp_dir_entries(mcp_dir):
                specs.append(_build_mcp_server_spec(raw_entry, base_dir=mcp_dir, package_root=package_root))
            continue
        if "connector" in item:
            # Host-managed external MCP ref, Strict shape only — never expand into a local McpServerSpec;
            # the name is kept on AgentTemplateSpec.connectors by _build_connector_names.
            connector = item.get("connector")
            if set(item) != {"connector"} or not isinstance(connector, str) or not connector:
                raise ValueError(
                    f"mcp connector entry must be {{'connector': <non-empty str>}}: {item!r}"
                )
            continue
        specs.append(_build_mcp_server_spec(item, base_dir=base_dir, package_root=package_root))
    return specs


def _build_connector_names(items: Any) -> list[str]:
    """Host-managed connector names from manifest ``mcps``, in order, without duplicates.

    Shape validation stays in :func:`_build_mcp_specs`; non-connector entries are ignored.
    """
    names: list[str] = []
    for item in _as_list(items):
        connector = item.get("connector") if isinstance(item, dict) else None
        if not isinstance(connector, str):
            continue
        name = connector.strip()
        if not name:
            logger.warning("Skipping blank mcp connector name in agent template manifest: %r", connector)
            continue
        if name not in names:
            names.append(name)
    return names


def _mcp_payload_entries(payload: Any) -> list[dict[str, Any]]:
    """Parse marketplace ``mcpServers`` or legacy ``servers`` / ``mcps`` lists."""
    if isinstance(payload, dict) and isinstance(payload.get("mcpServers"), dict):
        entries: list[dict[str, Any]] = []
        for name, cfg in payload["mcpServers"].items():
            if not isinstance(cfg, dict):
                continue
            entry = dict(cfg)
            entry.setdefault("name", str(name))
            entries.append(entry)
        return entries
    if isinstance(payload, dict):
        servers = payload.get("servers", payload.get("mcps", []))
        return [item for item in _as_list(servers) if isinstance(item, dict)]
    return [item for item in _as_list(payload) if isinstance(item, dict)]


def _load_mcp_dir_entries(mcp_dir: Path) -> list[dict[str, Any]]:
    for filename in _MCP_DIR_MANIFEST_NAMES:
        path = mcp_dir / filename
        if not path.is_file():
            continue
        return _mcp_payload_entries(_load_data_file(path))
    raise FileNotFoundError(f"MCP dir {mcp_dir} must contain one of: {', '.join(_MCP_DIR_MANIFEST_NAMES)}")


def _build_mcp_server_spec(item: dict[str, Any], *, base_dir: Path, package_root: Path) -> McpServerSpec:
    entry = _normalize_mcp_server_entry(item)
    if entry is None:
        raise ValueError(f"mcp entry is disabled and cannot be used: {item!r}")
    # MCP cwd is the stdio child process working directory, not an executable
    # resource: keep containment + reject-absolute (per package path contract)
    # but do NOT strict-resolve or is_dir() it — the dir need only exist when
    # the child starts, not at load time.
    raw_cwd = entry.get("cwd")
    if raw_cwd:
        cwd_path = Path(raw_cwd).expanduser()
        if cwd_path.is_absolute():
            raise ValueError(f"mcp cwd must be package-relative, got absolute path: {raw_cwd!r}")
        candidate = (base_dir / cwd_path).resolve()
        if not candidate.is_relative_to(package_root):
            raise ValueError(f"mcp cwd {raw_cwd!r} escapes package root {package_root}")
        entry["cwd"] = str(candidate)
    else:
        entry["cwd"] = str(base_dir)
    return McpServerSpec.model_validate(entry)


def _absolutize_legacy_resource(item: dict[str, Any], *, package_dir: Path, kind: str) -> dict[str, Any]:
    if not isinstance(item, dict) or item.get("type") != f"harness.{kind}.file":
        return item
    params = dict(item.get("params") or {})
    file_path = params.get("file_path")
    if file_path:
        params["file_path"] = str(_resolve_legacy_path(str(file_path), package_dir))
    return {**item, "params": params}


def _absolutize_legacy_skill(item: dict[str, Any], *, package_dir: Path) -> dict[str, Any]:
    directory = item.get("dir") if isinstance(item, dict) else None
    if not directory:
        return item
    return {**item, "dir": str(_resolve_legacy_path(str(directory), package_dir))}


def _absolutize_legacy_mcp(item: dict[str, Any], *, package_dir: Path) -> dict[str, Any]:
    if not isinstance(item, dict):
        return item
    cwd = item.get("cwd")
    if not cwd:
        # absolute path so runtime never receives an unset cwd.
        return {**item, "cwd": str(package_dir.resolve())}
    return {**item, "cwd": str(_resolve_legacy_path(str(cwd), package_dir))}


def _resolve_legacy_path(raw_path: str, package_dir: Path) -> Path:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = package_dir / candidate
    return candidate.resolve(strict=True)


def _normalize_legacy_plugin_yaml(manifest: Path) -> dict[str, Any]:
    payload = _load_yaml_mapping(manifest)
    package_dir = manifest.parent
    if payload.get("schema_version") == "expert_harness.v1":
        normalized = dict(payload)
        normalized["mcps"] = _normalize_mcps(normalized.get("mcps"), package_dir)
        return normalized
    if manifest.name not in _LEGACY_PACKAGE_MANIFEST_NAMES:
        normalized = dict(payload)
        if "mcps" in normalized:
            normalized["mcps"] = _normalize_mcps(normalized.get("mcps"), package_dir)
        return normalized

    normalized = dict(payload)
    resources = normalized.pop("resources", None)
    if isinstance(resources, dict):
        for key in ("tools", "mcps", "rails", "prompt_sections", "skills"):
            _merge_items(normalized, key, resources.get(key))

    _merge_legacy_prompt_sections(normalized)
    _drop_legacy_agent_control_fields(normalized)
    normalized["schema_version"] = "expert_harness.v1"
    normalized.setdefault("id", str(normalized.get("name") or package_dir.name))
    normalized.setdefault("name", package_dir.name)
    _merge_sidecar_prompt_sections(normalized, package_dir)
    _merge_list_file(normalized, package_dir / "tools" / "tools.yaml", "tools")
    _merge_list_file(normalized, package_dir / "mcps" / "mcps.yaml", "mcps")
    _merge_list_file(normalized, package_dir / "mcps" / "mcps.json", "mcps")
    _merge_list_file(normalized, package_dir / "rails" / "rails.yaml", "rails")
    _merge_list_file(normalized, package_dir / "skills" / "skills.yaml", "skills")
    normalized["skills"] = _normalize_skills(normalized.get("skills", []))
    normalized["mcps"] = _normalize_mcps(normalized.get("mcps"), package_dir)
    normalized["tools"] = _normalize_resource_items(
        normalized.get("tools", []),
        kind="tool",
        package_dir=package_dir,
    )
    normalized["rails"] = _normalize_resource_items(
        normalized.get("rails", []),
        kind="rail",
        package_dir=package_dir,
    )
    # Drop stray legacy top-level keys (e.g. role/version in hand-written harness.yaml).
    # The old build_from_expert_harness_pkg read only known keys; mirror that so the
    # canonical spec's extra="forbid" does not reject legacy packages.
    return {key: value for key, value in normalized.items() if key in _CANONICAL_PLUGIN_YAML_FIELDS}


def _remap_legacy_tools_to_rails(payload: dict[str, Any]) -> None:
    """Move legacy tool-group aliases onto rails; drop them from tools."""
    tools = list(payload.get("tools") or [])
    rails = list(payload.get("rails") or [])
    rail_types: set[str] = set()
    for rail in rails:
        if isinstance(rail, dict) and rail.get("type") is not None:
            rail_types.add(str(rail["type"]))

    kept_tools: list[Any] = []
    for tool in tools:
        if isinstance(tool, str):
            raw_type = tool
        elif isinstance(tool, dict) and tool.get("type") is not None:
            raw_type = str(tool["type"])
        else:
            kept_tools.append(tool)
            continue

        rail_type = _LEGACY_TOOL_TO_RAIL.get(raw_type)
        if rail_type is None:
            kept_tools.append(tool)
            continue
        if rail_type not in rail_types:
            rails.append({"type": rail_type, "params": {}})
            rail_types.add(rail_type)

    payload["tools"] = kept_tools
    payload["rails"] = rails


def _drop_legacy_agent_control_fields(payload: dict[str, Any]) -> None:
    for key in _LEGACY_AGENT_CONTROL_KEYS:
        payload.pop(key, None)


def _merge_legacy_prompt_sections(payload: dict[str, Any]) -> None:
    prompts = payload.pop("prompts", None)
    if not isinstance(prompts, dict):
        return

    for section in _as_list(prompts.get("sections")):
        if not isinstance(section, dict):
            continue
        normalized = _normalize_legacy_prompt_section(section)
        if "filename" in normalized:
            _merge_items(payload, "file_sections", normalized)
            continue
        _merge_items(payload, "prompt_sections", normalized)


def _normalize_legacy_prompt_section(section: dict[str, Any]) -> dict[str, Any]:
    content = _normalize_legacy_section_content(section.get("content"))
    render_params = dict(section.get("render_params") or {})
    file_name = section.get("file")
    if file_name is not None:
        return {
            "filename": str(file_name),
            "content": content,
            "render_params": render_params,
        }

    name = str(section["name"])
    priority = section.get("priority")
    if priority is None:
        priority = 10 if name == "identity" else 30
    return {
        "name": name,
        "content": content,
        "priority": priority,
        "render_params": render_params,
    }


def _normalize_legacy_section_content(content: Any) -> dict[str, str]:
    if content is None:
        return {}
    if isinstance(content, str):
        return _section_content(content)
    if isinstance(content, dict):
        return {str(language): str(text) for language, text in content.items()}
    return {}


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    payload = _load_data_file(path)
    if not isinstance(payload, dict):
        raise ValueError(f"Harness manifest must contain a mapping: {path}")
    return payload


def _load_data_file(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    return yaml.safe_load(text) or {}


def _normalize_mcps(items: Any, package_dir: Path) -> list[dict[str, Any]]:
    """Expand ``{file: ...}`` / ``{dir: ...}`` refs and normalize MCP entries."""
    normalized: list[dict[str, Any]] = []
    for item in _as_list(items):
        if not isinstance(item, dict):
            continue
        if "file" in item and not _looks_like_mcp_server_entry(item):
            mcp_file = Path(str(item["file"]))
            if not mcp_file.is_absolute():
                mcp_file = (package_dir / mcp_file).resolve()
            else:
                mcp_file = mcp_file.resolve()
            for raw in _mcp_payload_entries(_load_data_file(mcp_file)):
                entry = _normalize_mcp_server_entry(raw)
                if entry is not None:
                    if not entry.get("cwd"):
                        entry["cwd"] = str(mcp_file.parent)
                    normalized.append(entry)
            continue
        if "dir" in item and not _looks_like_mcp_server_entry(item):
            normalized.extend(_load_mcps_from_dir(package_dir, str(item["dir"])))
            continue
        entry = _normalize_mcp_server_entry(item)
        if entry is not None:
            normalized.append(entry)
    return normalized


def _looks_like_mcp_server_entry(item: dict[str, Any]) -> bool:
    for key in (
        "type",
        "transport",
        "server_name",
        "name",
        "command",
        "url",
        "server_id",
    ):
        if key in item:
            return True
    return False


def _load_mcps_from_dir(package_dir: Path, relative_dir: str) -> list[dict[str, Any]]:
    mcp_dir = Path(relative_dir)
    if not mcp_dir.is_absolute():
        mcp_dir = (package_dir / mcp_dir).resolve()
    else:
        mcp_dir = mcp_dir.resolve()

    for filename in _MCP_DIR_MANIFEST_NAMES:
        path = mcp_dir / filename
        if not path.is_file():
            continue
        normalized: list[dict[str, Any]] = []
        for item in _mcp_payload_entries(_load_data_file(path)):
            entry = _normalize_mcp_server_entry(item)
            if entry is not None:
                if not entry.get("cwd"):
                    entry["cwd"] = str(mcp_dir)
                normalized.append(entry)
        return normalized

    raise FileNotFoundError(f"MCP dir {mcp_dir} must contain one of: {', '.join(_MCP_DIR_MANIFEST_NAMES)}")


def _normalize_mcp_server_entry(item: dict[str, Any]) -> dict[str, Any] | None:
    """Map jiuwenswarm ``mcp.servers`` fields onto ``McpServerSpec``."""
    raw = dict(item)
    if "enabled" in raw and not bool(raw.pop("enabled")):
        return None

    transport = str(raw.pop("transport", raw.pop("type", "stdio")) or "stdio").strip().lower()
    client_type = _MCP_TRANSPORT_ALIASES.get(transport)
    if client_type is None:
        raise ValueError(f"Unsupported MCP transport/type: {transport!r}")

    server_name = raw.pop("server_name", None) or raw.pop("name", None)
    server_id = raw.pop("server_id", None)
    url = raw.pop("url", None)
    command = str(raw.pop("command", "") or "")
    args = raw.pop("args", None) or []
    env = raw.pop("env", None) or {}
    cwd = raw.pop("cwd", None)
    params = dict(raw.pop("params", None) or {})
    auth_headers = dict(raw.pop("auth_headers", None) or raw.pop("headers", None) or {})
    auth_query_params = dict(raw.pop("auth_query_params", None) or {})
    timeout_s = raw.pop("timeout_s", None)
    if timeout_s is not None and "timeout_s" not in params:
        params["timeout_s"] = int(timeout_s)

    # Ignore unknown leftover keys from package metadata (e.g. description).
    raw.pop("description", None)
    raw.pop("dir", None)

    entry: dict[str, Any] = {
        "type": client_type,
        "server_name": str(server_name).strip() if server_name else None,
        "command": command,
        "args": [str(value) for value in args] if isinstance(args, list) else [],
        "env": {str(key): str(value) for key, value in dict(env).items()},
        "params": params,
        "auth_headers": {str(key): str(value) for key, value in auth_headers.items()},
        "auth_query_params": {str(key): str(value) for key, value in auth_query_params.items()},
    }
    if server_id is not None and str(server_id).strip():
        entry["server_id"] = str(server_id).strip()
    if url is not None and str(url).strip():
        entry["url"] = str(url).strip()
    if cwd is not None and str(cwd).strip():
        entry["cwd"] = str(cwd).strip()
    return entry


def _merge_sidecar_prompt_sections(payload: dict[str, Any], package_dir: Path) -> None:
    for filename, name, priority in (
        ("identity.md", "identity", 10),
        ("soul.md", "soul", 20),
    ):
        path = package_dir / filename
        if path.is_file():
            _merge_items(
                payload,
                "prompt_sections",
                {
                    "name": name,
                    "content": _section_content(path.read_text(encoding="utf-8")),
                    "priority": priority,
                },
            )

    sections_path = package_dir / "prompt_sections" / "sections.yaml"
    if not sections_path.is_file():
        return
    sections = _load_yaml_mapping(sections_path).get("sections", [])
    for section in _as_list(sections):
        if isinstance(section, dict):
            _merge_items(payload, "prompt_sections", _normalize_prompt_section(section, package_dir))


def _normalize_prompt_section(section: dict[str, Any], package_dir: Path) -> dict[str, Any]:
    normalized = dict(section)
    file_name = normalized.pop("file", None)
    if file_name is not None:
        section_path = _resolve_section_file(package_dir, str(file_name))
        normalized["content"] = _section_content(section_path.read_text(encoding="utf-8"))
    elif isinstance(normalized.get("content"), str):
        normalized["content"] = _section_content(str(normalized["content"]))
    return normalized


def _resolve_section_file(package_dir: Path, file_name: str) -> Path:
    path = Path(file_name)
    if path.is_absolute():
        return path
    direct = package_dir / path
    if direct.is_file():
        return direct
    return package_dir / "prompt_sections" / "files" / path


def _merge_list_file(payload: dict[str, Any], path: Path, key: str) -> None:
    if not path.is_file():
        return
    data = _load_data_file(path)
    if isinstance(data, dict):
        data = data.get(key, data.get("servers", []))
    _merge_items(payload, key, data)


def _merge_items(payload: dict[str, Any], key: str, value: Any) -> None:
    if value is None:
        return
    payload.setdefault(key, [])
    payload[key].extend(_as_list(value))


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _section_content(content: str) -> dict[str, str]:
    """Unknown monolingual text fills the ``cn`` slot only (never mirrored to ``en``)."""
    return {"cn": content}


def _normalize_skill(item: Any) -> Any:
    if isinstance(item, str):
        return {"dir": item}
    return item


def _normalize_skills(items: Any) -> list[Any]:
    normalized: list[Any] = []
    for item in _as_list(items):
        if isinstance(item, dict) and isinstance(item.get("dirs"), list):
            normalized.extend({"dir": value} for value in item["dirs"])
            continue
        normalized.append(_normalize_skill(item))
    return normalized


def _normalize_resource_items(items: Any, *, kind: str, package_dir: Path) -> list[Any]:
    normalized: list[Any] = []
    for item in _as_list(items):
        normalized.extend(_as_list(_normalize_resource_item(item, kind=kind, package_dir=package_dir)))
    return normalized


def _has_module_class_resource_spec(normalized: dict[str, Any], params: dict[str, Any]) -> bool:
    if not isinstance(normalized.get("module"), str):
        return False
    class_keys = ("class", "class_name")
    return any(key in normalized for key in class_keys) or params.get("class_name") is not None


def _normalize_resource_item(item: Any, *, kind: str, package_dir: Path) -> Any:
    if isinstance(item, str):
        return {"type": f"core.{item}", "params": {}}
    if not isinstance(item, dict):
        return item

    normalized = dict(item)
    if normalized.get("type") == "builtin":
        return _normalize_builtin_resource_item(normalized, kind=kind)
    if normalized.get("type") == "entry_point":
        return _normalize_entry_point_resource_item(normalized, kind=kind)
    if "type" in normalized and normalized["type"] != "package":
        return _normalize_params(normalized)

    params = _pop_legacy_params(normalized)
    file_name = normalized.pop("file", None)
    if file_name is not None:
        params.setdefault("file_path", file_name)
        if "class" in normalized:
            params.setdefault("class_name", normalized.pop("class"))
        if "class_name" in normalized:
            params.setdefault("class_name", normalized.pop("class_name"))
        return {"type": f"harness.{kind}.file", "params": params}

    if _has_module_class_resource_spec(normalized, params):
        module_name = str(normalized.pop("module"))
        class_name = normalized.pop("class_name", None)
        if class_name is None:
            class_name = normalized.pop("class", None)
        if class_name is None:
            class_name = params.pop("class_name", None)
        file_path = _module_to_package_file(module_name, package_dir)
        if file_path is None:
            params.setdefault("import_path", f"{module_name}.{class_name}")
            return {"type": f"harness.{kind}.import", "params": params}
        params.setdefault("file_path", file_path)
        params.setdefault("class_name", class_name)
        return {"type": f"harness.{kind}.file", "params": params}

    return item


def _normalize_builtin_resource_item(item: dict[str, Any], *, kind: str) -> list[dict[str, Any]]:
    params = _pop_legacy_params(item)
    names = item.pop("names", None)
    if names is None and item.get("name") is not None:
        names = [item.pop("name")]

    normalized: list[dict[str, Any]] = []
    for name in _as_list(names):
        normalized.append({"type": f"core.{name}", "params": dict(params)})
    return normalized


def _normalize_entry_point_resource_item(item: dict[str, Any], *, kind: str) -> dict[str, Any]:
    params = _pop_legacy_params(item)
    name = item.pop("name", None)
    if name is not None:
        params.setdefault("name", name)
    return {"type": f"harness.{kind}.entry_point", "params": params}


def _normalize_params(item: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(item)
    normalized["params"] = _pop_legacy_params(normalized)
    return normalized


def _pop_legacy_params(item: dict[str, Any]) -> dict[str, Any]:
    params = dict(item.pop("params", None) or {})
    params.update(dict(item.pop("kwargs", None) or {}))
    return params


def _module_to_package_file(module_name: str, package_dir: Path) -> str | None:
    prefix = f"openjiuwen.extensions.harness.{package_dir.name}."
    if not module_name.startswith(prefix):
        return None
    relative_module = module_name[len(prefix):]
    return f"{relative_module.replace('.', '/')}.py"


__all__ = [
    "aload_agent_template_package",
    "find_agent_template_manifest",
    "find_plugin_manifest",
    "language_slot",
    "load_agent_template_package",
    "load_plugin_package",
    "localized_mapping_content",
    "localized_markdown_content",
    "localized_markdown_files",
    "normalize_package_mcps",
]
