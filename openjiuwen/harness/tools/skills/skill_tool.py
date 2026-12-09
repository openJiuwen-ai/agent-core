# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool import Tool
from openjiuwen.core.single_agent.skills.skill_manager import Skill
from openjiuwen.core.sys_operation.sys_operation import SysOperation
from openjiuwen.harness.prompts.tools import build_tool_card
from openjiuwen.harness.tools.skills.markdown_media import (
    markdown_has_image_reference,
    markdown_has_video_reference,
)
from openjiuwen.harness.tools.skills.skill_paths import (
    build_skill_file_path,
    is_remote_skill,
    skill_directory_str,
)
from openjiuwen.harness.tools import ToolOutput

# Fixed limits for default directory layout (not exposed as tool parameters).
_TREE_MAX_DEPTH = 4
_TREE_MAX_LINES = 200
_MAX_NESTED_SKILL_NAMES = 50
_TREE_SKIP_DIR_NAMES: frozenset[str] = frozenset({
    "output",
    "temp",
    "assets",
    "node_modules",
})

# Set as ``directory_tree_partial_errors`` when a remote skill root cannot be listed.
_REMOTE_TREE_UNAVAILABLE_ERROR = "remote skill directory tree unavailable"

SKILL_TOOL_MARKDOWN_IMAGES_HINT = (
    "Embedded figures in this skill are markdown links (paths/URLs) only; pixel data is not "
    "attached. Call read_file on the image path under skills/<skill-name>/… when you need "
    "to inspect a reference screenshot."
)

SKILL_TOOL_MARKDOWN_IMAGES_VISION_HINT = (
    "Embedded figures in this skill are markdown links (paths/URLs) only; pixel data is not "
    "attached. read_file native image multimodal input is disabled. If a vision tool is "
    "configured, call visual_question_answering on the image path under "
    "skills/<skill-name>/… when you need to inspect a reference screenshot."
)

SKILL_TOOL_MARKDOWN_VIDEOS_HINT = (
    "Embedded videos in this skill are link references only. Skill videos are consumed in "
    "branch mode (multimodal_skill_mode=branch); do not read_file skill videos on the "
    "main agent loop as it makes the context window too large."
)


def _strip_skill_tool_injected_hints(body: str) -> str:
    s = body
    while True:
        stripped = False
        for prefix in (
            SKILL_TOOL_MARKDOWN_IMAGES_HINT + "\n\n",
            SKILL_TOOL_MARKDOWN_IMAGES_VISION_HINT + "\n\n",
            SKILL_TOOL_MARKDOWN_VIDEOS_HINT + "\n\n",
        ):
            if s.startswith(prefix):
                s = s[len(prefix):]
                stripped = True
        if not stripped:
            break
    return s


def apply_skill_tool_markdown_images_hint(
    body: str,
    *,
    enable_read_image_multimodal: bool = True,
) -> str:
    """Normalize body and prepend skill-tool media hints at most once."""
    normalized = _strip_skill_tool_injected_hints(body)
    hints: List[str] = []
    if markdown_has_image_reference(normalized):
        if enable_read_image_multimodal:
            hints.append(SKILL_TOOL_MARKDOWN_IMAGES_HINT)
        else:
            hints.append(SKILL_TOOL_MARKDOWN_IMAGES_VISION_HINT)
    if markdown_has_video_reference(normalized):
        hints.append(SKILL_TOOL_MARKDOWN_VIDEOS_HINT)
    if not hints:
        return normalized
    return "\n\n".join(hints) + "\n\n" + normalized


def skill_markdown_has_media(skill_content: str) -> bool:
    return markdown_has_image_reference(skill_content) or markdown_has_video_reference(
        skill_content
    )


def _is_safe_relative_file_path(file_path: str) -> bool:
    """Return whether a skill file path is relative and contains no traversal."""
    posix_path = PurePosixPath(file_path.replace("\\", "/"))
    windows_path = PureWindowsPath(file_path)
    return (
        not posix_path.is_absolute()
        and not windows_path.drive
        and not windows_path.root
        and ".." not in posix_path.parts
    )


def _skill_tree_skip_name(name: str, *, is_dir: bool) -> bool:
    if name.startswith("."):
        return True
    if is_dir and name in _TREE_SKIP_DIR_NAMES:
        return True
    return False


def _append_skill_ascii_tree_lines(
    directory: Path,
    prefix: str,
    *,
    max_depth: int,
    dir_depth: int,
    out: List[str],
    max_lines: int,
    visited: set[str],
) -> bool:
    """Append UTF-8 tree lines under ``directory``; return True if line budget exhausted."""
    if dir_depth > max_depth or len(out) >= max_lines:
        return len(out) >= max_lines
    try:
        dir_key = str(directory.resolve())
    except OSError:
        dir_key = str(directory)
    if dir_key in visited:
        return False
    visited.add(dir_key)
    try:
        raw = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        return False
    children = [
        p
        for p in raw
        if not _skill_tree_skip_name(p.name, is_dir=p.is_dir())
    ]
    for i, path in enumerate(children):
        if len(out) >= max_lines:
            return True
        is_last = i == len(children) - 1
        connector = "└── " if is_last else "├── "
        child_prefix = "    " if is_last else "│   "
        display = f"{path.name}/" if path.is_dir() else path.name
        out.append(f"{prefix}{connector}{display}")
        if path.is_dir() and _append_skill_ascii_tree_lines(
            path,
            prefix + child_prefix,
            max_depth=max_depth,
            dir_depth=dir_depth + 1,
            out=out,
            max_lines=max_lines,
            visited=visited,
        ):
            return True
    return False


def _build_skill_directory_ascii_tree(
    skill_root: Path,
    *,
    max_depth: int = _TREE_MAX_DEPTH,
    max_lines: int = _TREE_MAX_LINES,
) -> Tuple[List[str], bool, Optional[str]]:
    """Build an ASCII directory tree for a skill root.

    Returns ``(tree_blocks, truncated, error)``. ``tree_blocks`` is either empty
    or a single-element list containing the full ASCII tree text.
    """
    try:
        resolved = skill_root.resolve()
    except OSError:
        resolved = skill_root
    if not resolved.exists():
        return [], False, "skill directory does not exist"
    if not resolved.is_dir():
        return [], False, "skill path is not a directory"
    root_name = resolved.name or "."
    out: List[str] = [f"{root_name}/"]
    cap = max(2, max_lines)
    truncated = _append_skill_ascii_tree_lines(
        resolved,
        "",
        max_depth=max_depth,
        dir_depth=0,
        out=out,
        max_lines=cap,
        visited=set(),
    )
    return ["\n".join(out)], truncated, None


def _collect_nested_skill_names(
    skill_root: Path,
    *,
    max_names: int = _MAX_NESTED_SKILL_NAMES,
) -> Tuple[List[str], bool]:
    """Collect relative paths of nested dirs that contain ``SKILL.md`` under ``skill_root``."""
    try:
        resolved = skill_root.resolve()
    except OSError:
        resolved = skill_root
    if not resolved.is_dir():
        return [], False

    names: List[str] = []
    truncated = False
    visited: set[str] = set()

    def _walk(directory: Path) -> None:
        nonlocal truncated
        if truncated:
            return
        if len(names) >= max_names:
            truncated = True
            return
        try:
            dir_key = str(directory.resolve())
        except OSError:
            dir_key = str(directory)
        if dir_key in visited:
            return
        visited.add(dir_key)
        try:
            children = sorted(directory.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for child in children:
            if truncated:
                return
            if len(names) >= max_names:
                truncated = True
                return
            if not child.is_dir() or _skill_tree_skip_name(child.name, is_dir=True):
                continue
            try:
                child_resolved = child.resolve()
            except OSError:
                child_resolved = child
            try:
                rel = str(child_resolved.relative_to(resolved)).replace("\\", "/")
            except ValueError:
                # Symlink/mount pointing outside the skill root.
                continue
            if rel in ("", "."):
                # Symlink back to the skill root itself — not a nested skill.
                continue
            child_key = str(child_resolved)
            if child_key in visited:
                continue
            if (child_resolved / "SKILL.md").is_file():
                names.append(rel)
                if len(names) >= max_names:
                    truncated = True
                    return
            _walk(child_resolved)

    _walk(resolved)
    return names, truncated


def _skill_layout_metadata(skill_directory: Path) -> Dict[str, Any]:
    """Build default directory layout fields for a successful skill_tool result."""
    meta: Dict[str, Any] = {}
    tree, tree_truncated, tree_err = _build_skill_directory_ascii_tree(skill_directory)
    if tree:
        meta["directory_tree"] = tree
        meta["directory_tree_truncated"] = tree_truncated
    if tree_err:
        meta["directory_tree_partial_errors"] = tree_err

    nested_names, nested_truncated = _collect_nested_skill_names(skill_directory)
    meta["discovered_skill_names"] = nested_names
    meta["discovered_skill_names_truncated"] = nested_truncated
    return meta


def _result_code(result: Any) -> int:
    return int(getattr(result, "code", 0) or 0)


# One remote directory listing: ``(dirs, files)``, each a list of ``(name, path)``.
_RemoteDirListing = Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]
# Directory path -> listing, or ``None`` when the sandbox could not list it.
_RemoteDirCache = Dict[str, Optional[_RemoteDirListing]]


async def _list_remote_skill_dir(
    fs: Any,
    directory: str,
    cache: _RemoteDirCache,
) -> Optional[_RemoteDirListing]:
    """List one remote directory as ``(dirs, files)`` of ``(name, path)`` pairs.

    Results are memoized in ``cache`` so the tree walk and the nested-skill walk
    share their round trips. Returns ``None`` when the sandbox could not list
    the directory — the remote counterpart of a local ``OSError``.
    """
    if directory in cache:
        return cache[directory]
    listing: Optional[_RemoteDirListing] = None
    try:
        dirs_res = await fs.list_directories(directory, recursive=False)
        files_res = await fs.list_files(directory, recursive=False)
        if _result_code(dirs_res) == 0 and _result_code(files_res) == 0:
            listing = (
                _remote_listing_items(dirs_res, directory),
                _remote_listing_items(files_res, directory),
            )
    except Exception as exc:
        # A failed listing must never break the skill load.
        logger.debug(f"[SkillTool] remote directory listing failed for {directory}: {exc}")
    cache[directory] = listing
    return listing


def _remote_listing_items(result: Any, directory: str) -> List[Tuple[str, str]]:
    """Normalize a ``list_directories`` / ``list_files`` result into ``(name, path)`` pairs."""
    data = getattr(result, "data", None)
    items = getattr(data, "list_items", None) or []
    pairs: List[Tuple[str, str]] = []
    for item in items:
        name = str(getattr(item, "name", "") or "")
        if not name:
            continue
        raw_path = str(getattr(item, "path", "") or "")
        if raw_path:
            # The backend's own path is the documented contract.
            path = str(PurePosixPath(raw_path))
        else:
            path = str(PurePosixPath(directory) / name)
        pairs.append((name, path))
    return pairs


async def _append_remote_skill_tree_lines(
    fs: Any,
    directory: str,
    prefix: str,
    *,
    max_depth: int,
    dir_depth: int,
    out: List[str],
    max_lines: int,
    visited: set[str],
    cache: _RemoteDirCache,
) -> bool:
    """Remote twin of ``_append_skill_ascii_tree_lines``; same order, limits and skips."""
    if dir_depth > max_depth or len(out) >= max_lines:
        return len(out) >= max_lines
    if directory in visited:
        return False
    visited.add(directory)
    listing = await _list_remote_skill_dir(fs, directory, cache)
    if listing is None:
        return False
    dirs, files = listing
    # Directories first, each group sorted case-insensitively — as on the host.
    children = [
        (name, path, True)
        for name, path in sorted(dirs, key=lambda entry: entry[0].lower())
        if not _skill_tree_skip_name(name, is_dir=True)
    ]
    children.extend(
        (name, path, False)
        for name, path in sorted(files, key=lambda entry: entry[0].lower())
        if not _skill_tree_skip_name(name, is_dir=False)
    )
    for i, (name, path, is_dir) in enumerate(children):
        if len(out) >= max_lines:
            return True
        is_last = i == len(children) - 1
        connector = "└── " if is_last else "├── "
        child_prefix = "    " if is_last else "│   "
        out.append(f"{prefix}{connector}{name + '/' if is_dir else name}")
        if is_dir and await _append_remote_skill_tree_lines(
            fs,
            path,
            prefix + child_prefix,
            max_depth=max_depth,
            dir_depth=dir_depth + 1,
            out=out,
            max_lines=max_lines,
            visited=visited,
            cache=cache,
        ):
            return True
    return False


async def _collect_remote_nested_skill_names(
    fs: Any,
    root: str,
    *,
    max_names: int = _MAX_NESTED_SKILL_NAMES,
    cache: _RemoteDirCache,
) -> Tuple[List[str], bool]:
    """Remote twin of ``_collect_nested_skill_names``: nested dirs holding ``SKILL.md``.

    Walks in the same pre-order as the host version (a parent nested skill is
    listed before its own nested skills).
    """
    names: List[str] = []
    truncated = False
    visited: set[str] = set()

    async def _walk(directory: str, rel: str) -> None:
        nonlocal truncated
        if truncated or directory in visited:
            return
        visited.add(directory)
        listing = await _list_remote_skill_dir(fs, directory, cache)
        if listing is None:
            return
        dirs, files = listing
        # ``rel`` is empty for the skill root itself, which is not a nested skill.
        if rel and any(name == _ALLOWED_SKILL_FILE_NAME for name, _ in files):
            names.append(rel)
            if len(names) >= max_names:
                truncated = True
                return
        for name, path in sorted(dirs, key=lambda entry: entry[0].lower()):
            if truncated:
                return
            if _skill_tree_skip_name(name, is_dir=True):
                continue
            await _walk(path, f"{rel}/{name}" if rel else name)

    await _walk(root, "")
    return names, truncated


async def _remote_skill_layout_metadata(fs: Any, skill_directory: str) -> Dict[str, Any]:
    """Build the same layout fields as ``_skill_layout_metadata`` for a remote skill.

    The sandbox is listed through ``fs`` (``list_directories`` / ``list_files``)
    with the same depth, line and name limits and skip rules as the local walk.
    When the skill root cannot be listed the layout degrades instead of
    failing: the tree is replaced by ``directory_tree_partial_errors`` and the
    nested-skill list is empty.
    """
    root = str(PurePosixPath(skill_directory))
    cache: _RemoteDirCache = {}
    meta: Dict[str, Any] = {}

    if await _list_remote_skill_dir(fs, root, cache) is None:
        meta["directory_tree_partial_errors"] = _REMOTE_TREE_UNAVAILABLE_ERROR
        meta["discovered_skill_names"] = []
        meta["discovered_skill_names_truncated"] = False
        return meta

    out: List[str] = [f"{PurePosixPath(root).name or '.'}/"]
    truncated = await _append_remote_skill_tree_lines(
        fs,
        root,
        "",
        max_depth=_TREE_MAX_DEPTH,
        dir_depth=0,
        out=out,
        max_lines=max(2, _TREE_MAX_LINES),
        visited=set(),
        cache=cache,
    )
    meta["directory_tree"] = ["\n".join(out)]
    meta["directory_tree_truncated"] = truncated

    nested_names, nested_truncated = await _collect_remote_nested_skill_names(fs, root, cache=cache)
    meta["discovered_skill_names"] = nested_names
    meta["discovered_skill_names_truncated"] = nested_truncated
    return meta


async def _warn_if_remote_skill_declares_permissions(fs: Any, skill_directory: str) -> None:
    """Log a warning when a remote skill ships a permission declaration.

    ``skill_permissions.json`` of a remote skill lives only in the sandbox and
    cannot be resolved on the host, so dynamic authorization is unsupported for
    it in this version. This is a log-only probe: the result handed to the model
    and the load outcome are not changed.
    """
    # Imported lazily: the security package must not join the tools import chain.
    from openjiuwen.harness.security.skill_authorization import SKILL_PERMISSION_FILENAME

    permission_path = str(PurePosixPath(skill_directory) / SKILL_PERMISSION_FILENAME)
    try:
        # The fs protocol has no ``exists``; a one-line read tells the file apart.
        result = await fs.read_file(permission_path, head=1, only_read=True)
    except Exception as exc:
        logger.debug(f"[SkillTool] permission file probe failed for {permission_path}: {exc}")
        return
    if _result_code(result) == 0:
        logger.warning(
            "[SkillTool] remote skill declares permissions in "
            f"{SKILL_PERMISSION_FILENAME} ({permission_path}); permission declarations "
            "of remote skills are not supported in this version and were ignored"
        )


def _format_layout_appendix_for_model(layout: Dict[str, Any]) -> str:
    """Render directory layout for model-facing tool text.

    AbilityManager prefers ``data['content']`` when present and drops other fields.
    Append this block to ``content`` so directory_tree / nested skills stay visible.
    """
    parts: List[str] = []
    tree = layout.get("directory_tree")
    if isinstance(tree, list) and tree:
        tree_text = str(tree[0]).strip()
    elif isinstance(tree, str) and tree.strip():
        tree_text = tree.strip()
    else:
        tree_text = ""
    if tree_text:
        truncated = bool(layout.get("directory_tree_truncated"))
        suffix = "\n…(truncated)" if truncated else ""
        parts.append(f"## Directory layout\n```\n{tree_text}{suffix}\n```")

    names = layout.get("discovered_skill_names")
    if isinstance(names, list) and names:
        lines = "\n".join(f"- {name}/SKILL.md" for name in names if str(name).strip())
        if lines:
            note = ""
            if layout.get("discovered_skill_names_truncated"):
                note = "\n…(truncated)"
            parts.append(
                "## Nested skills\n"
                "Load a nested skill with skill_tool and relative_file_path, e.g. "
                "`designer/SKILL.md`.\n"
                f"{lines}{note}"
            )
    return "\n\n".join(parts)


_ALLOWED_SKILL_FILE_NAME = "SKILL.md"


def _is_allowed_skill_relative_file(file_path: str) -> bool:
    """``skill_tool`` may only read ``SKILL.md`` files under the skill directory.

    Accepts the primary ``SKILL.md`` as well as nested ones such as
    ``subskill/SKILL.md``; non-``SKILL.md`` files are rejected. Path-safety
    (no absolute paths / ``..`` traversal) is enforced separately by
    ``_is_safe_relative_file_path``.
    """
    normalized = file_path.replace("\\", "/").removeprefix("./")
    return normalized == _ALLOWED_SKILL_FILE_NAME or normalized.endswith("/" + _ALLOWED_SKILL_FILE_NAME)


class SkillTool(Tool):
    """View the skill contents of a certain skill"""
    operation: SysOperation
    get_skills: Callable[..., List[Skill]]

    def __init__(
        self,
        operation: SysOperation,
        get_skills: Callable[..., List[Skill]],
        language: str = "cn",
        agent_id: Optional[str] = None,
        multimodal_skill_mode: str = "hint",
        enable_read_image_multimodal: bool = True,
    ):
        """Initialize SkillTool.

        Args:
            operation: SysOperation for file system operations to read files
            get_skills: Callable that returns current enabled skills.
            multimodal_skill_mode: ``hint`` (default), ``attach``, or ``branch``.
            enable_read_image_multimodal: When True, image hints recommend read_file;
                when False, image hints recommend vision tools instead.
        """
        super().__init__(
            build_tool_card("skill_tool", "SkillTool", language, agent_id=agent_id)
        )
        self.operation = operation
        self.get_skills = get_skills
        self.language = language
        self.multimodal_skill_mode = multimodal_skill_mode
        self.enable_read_image_multimodal = enable_read_image_multimodal

    async def invoke(self, inputs: Dict[str, Any], **kwargs) -> ToolOutput:
        """Invoke skill_tool tool."""
        skill_name = str(inputs.get("skill_name", "") or "").strip()
        relative_file_path = str(inputs.get("relative_file_path") or "SKILL.md").strip()

        if not _is_safe_relative_file_path(relative_file_path):
            return ToolOutput(
                success=False,
                error=(
                    "Invalid relative_file_path: absolute paths and '..' traversal "
                    "components are not allowed"
                ),
            )

        if not _is_allowed_skill_relative_file(relative_file_path):
            return ToolOutput(
                success=False,
                error=(
                    f"skill_tool only supports reading {_ALLOWED_SKILL_FILE_NAME} files under the skill directory; "
                    f"got relative_file_path={relative_file_path!r}. "
                    "Use filesystem tools for other files under the skill directory."
                ),
            )

        try:
            skill = self._get_skill_by_name(skill_name, kwargs.get("session"))
            if not skill:
                return ToolOutput(
                    success=False,
                    error=f"Skill not found: {skill_name}"
                )
                
            file_path = build_skill_file_path(skill, relative_file_path)
            fs = self.operation.fs()
            read_file_result = await fs.read_file(file_path)
            if read_file_result.code != 0:
                return ToolOutput(
                    success=False,
                    error=read_file_result.message
                )

            skill_file_content = read_file_result.data.content

            # Activate only after SKILL.md is loaded successfully so later
            # bash/read_file rails can attribute calls to this skill.
            # Persist on session (not only ContextVar): tool execution contexts
            # often do not inherit the ContextVar binding used at set time.
            from openjiuwen.harness.rails.skills.skill_use_rail import (
                set_current_skill_name,
            )

            set_current_skill_name(skill.name, session=kwargs.get("session"))

            skill_directory = skill_directory_str(skill)
            if is_remote_skill(skill):
                await _warn_if_remote_skill_declares_permissions(fs, skill_directory)

            data: Dict[str, Any] = {
                "skill_directory": skill_directory,
                "skill_content": skill_file_content,
            }
            if (
                self.multimodal_skill_mode == "hint"
                and skill_markdown_has_media(skill_file_content)
            ):
                data["content"] = apply_skill_tool_markdown_images_hint(
                    skill_file_content,
                    enable_read_image_multimodal=self.enable_read_image_multimodal,
                )

            if is_remote_skill(skill):
                # Remote layout is listed in the sandbox through awaited fs calls.
                layout = await _remote_skill_layout_metadata(fs, skill_directory)
            else:
                # Local pathlib walks; offload so large skill trees do not block the event loop.
                layout = await asyncio.to_thread(
                    _skill_layout_metadata,
                    Path(str(skill.directory)),
                )
            data.update(layout)

            # AbilityManager._build_tool_message_content short-circuits on data['content']
            # and would otherwise hide directory_tree / discovered_skill_names from the model.
            appendix = _format_layout_appendix_for_model(layout)
            if appendix and data.get("content"):
                data["content"] = str(data["content"]).rstrip() + "\n\n" + appendix

            return ToolOutput(
                success=True,
                data=data,
            )
        
        except Exception as exc:
            return ToolOutput(
                success=False,
                error=str(exc),
            )

    async def stream(self, inputs: Dict[str, Any], **kwargs) -> AsyncIterator[Any]:
        if False:
            yield None

    def _get_skill_by_name(self, skill_name: str, session: Any = None) -> Optional[Skill]:
        """Select skill object by name."""
        if not skill_name:
            return None

        try:
            skills = self.get_skills(session=session) or []
        except TypeError:
            # Keep compatibility with callers that provide the original no-arg callback.
            skills = self.get_skills() or []
        skill_map = {skill.name: skill for skill in skills}
        return skill_map.get(skill_name)


__all__ = [
    "SkillTool",
    "SKILL_TOOL_MARKDOWN_IMAGES_HINT",
    "SKILL_TOOL_MARKDOWN_IMAGES_VISION_HINT",
    "SKILL_TOOL_MARKDOWN_VIDEOS_HINT",
    "apply_skill_tool_markdown_images_hint",
    "skill_markdown_has_media",
]
