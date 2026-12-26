# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import os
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
    skill_directory_str,
)
from openjiuwen.harness.tools import ToolOutput

# Fixed limits for default directory layout (not exposed as tool parameters).
_TREE_MAX_DEPTH = 4
_TREE_MAX_LINES = 200
_MAX_NESTED_SKILL_NAMES = 50
# Hard bound for the nested-skill walk; only reached by a backend that cannot
# report canonical child paths, i.e. one where a symlink cycle looks like an
# ever growing chain of real directories.
_NESTED_MAX_DEPTH = 8
_TREE_SKIP_DIR_NAMES: frozenset[str] = frozenset({
    "output",
    "temp",
    "assets",
    "node_modules",
})

# Set as ``directory_tree_partial_errors`` when a skill root cannot be listed.
_SKILL_TREE_UNAVAILABLE_ERROR = "skill directory tree unavailable"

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


def _result_code(result: Any) -> int:
    return int(getattr(result, "code", 0) or 0)


# One skill directory listing: ``(dirs, files)``, each a list of ``(name, path)``.
_SkillDirListing = Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]
# Directory path -> listing, or ``None`` when the backend could not list it.
_SkillDirCache = Dict[str, Optional[_SkillDirListing]]


async def _list_skill_dir(
    fs: Any,
    directory: str,
    cache: _SkillDirCache,
) -> Optional[_SkillDirListing]:
    """List one skill directory as ``(dirs, files)`` of ``(name, path)`` pairs.

    Results are memoized in ``cache`` so the tree walk and the nested-skill walk
    share their round trips. Returns ``None`` when the backend could not list
    the directory.
    """
    if directory in cache:
        return cache[directory]
    listing: Optional[_SkillDirListing] = None
    try:
        dirs_res = await fs.list_directories(directory, recursive=False)
        files_res = await fs.list_files(directory, recursive=False)
        if _result_code(dirs_res) == 0 and _result_code(files_res) == 0:
            listing = (
                _listing_items(dirs_res, directory),
                _listing_items(files_res, directory),
            )
    except Exception as exc:
        # A failed listing must never break the skill load.
        logger.debug(f"[SkillTool] skill directory listing failed for {directory}: {exc}")
    cache[directory] = listing
    return listing


def _listing_items(result: Any, directory: str) -> List[Tuple[str, str]]:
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
            # The backend's own path is the documented contract. A local Windows
            # backend returns backslashes; normalise to POSIX so recursive walks
            # keep every level POSIX (PurePosixPath treats ``\`` as a literal).
            path = str(PurePosixPath(raw_path.replace("\\", "/")))
        else:
            path = str(PurePosixPath(directory) / name)
        pairs.append((name, path))
    return pairs


async def _append_skill_tree_lines(
    fs: Any,
    directory: str,
    prefix: str,
    *,
    max_depth: int,
    dir_depth: int,
    out: List[str],
    max_lines: int,
    visited: set[str],
    cache: _SkillDirCache,
) -> bool:
    """Append UTF-8 tree lines under a directory listed through ``fs``."""
    if dir_depth > max_depth or len(out) >= max_lines:
        return len(out) >= max_lines
    # Listings are lexical, so a link pointing back to an ancestor would keep
    # producing fresh-looking paths.  Fold cycles by the directory's resolved
    # identity (see _canonical_directory_identity), not by its lexical path.
    identity = _canonical_directory_identity(directory)
    if identity in visited:
        return False
    visited.add(identity)
    listing = await _list_skill_dir(fs, directory, cache)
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
        if is_dir and await _append_skill_tree_lines(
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


def _stat_identity(local: str) -> str:
    """Return a filesystem identity for ``local`` or '' when it cannot be told.

    ``(st_dev, st_ino)`` is what makes two aliases of one directory compare
    equal, and unlike ``realpath`` it does not depend on a native
    resolve-path-by-handle round trip.  On Windows the NTFS file index is
    reported as ``st_ino``, so a junction and its target do share an identity.
    """
    try:
        st = os.stat(local)
    except (OSError, ValueError):
        return ''
    ino = getattr(st, 'st_ino', 0)
    dev = getattr(st, 'st_dev', 0)
    if not ino:
        return ''
    return f'{dev}:{ino}'


def _canonical_directory_identity(directory: str) -> str:
    """Return a cycle-folding identity for a visited skill directory.

    Listings are lexical on purpose: the fs backends must not resolve paths on
    their hot path (native resolution can block or raise on filter-driver
    filesystems).  Cycle folding therefore happens here, once per visited
    directory, and without native path resolution: a directory that exists is
    identified by its ``(st_dev, st_ino)`` pair, which is what makes a link
    pointing back to an ancestor compare equal to that ancestor.  Paths that
    cannot be stat'ed (virtual/sandbox backends, missing directories) keep
    their lexical identity and rely on the depth bound, as before.
    """
    local = PurePosixPath(directory).as_posix().replace("/", os.sep)
    if os.name == "nt" and not os.path.splitdrive(local)[0]:
        # A rooted-but-driveless path (e.g. ``\skills\...``) is not a host
        # path on Windows; stat would look on the current drive and could
        # bind to an unrelated directory.
        return directory
    if not os.path.isabs(local):
        return directory
    identity = _stat_identity(local)
    return identity or directory


def _listing_identity(directory: str, listing: _SkillDirListing) -> str:
    """Return the identity of a listed directory.

    Children of one listing share a single parent, which is the directory
    itself under lexical listings.  That shared parent is the identity; when a
    backend reports children that disagree on a parent, fall back to the
    queried ``directory``.  The result is then folded to a filesystem identity
    (see ``_canonical_directory_identity``) so a symlink pointing back to an
    ancestor collapses onto the ancestor's identity and stops the walk.
    """
    parents = {
        str(PurePosixPath(path).parent)
        for _, path in [*listing[0], *listing[1]]
    }
    identity = parents.pop() if len(parents) == 1 else str(PurePosixPath(directory))
    return _canonical_directory_identity(identity)


async def _collect_nested_skill_names(
    fs: Any,
    root: str,
    *,
    max_names: int = _MAX_NESTED_SKILL_NAMES,
    cache: _SkillDirCache,
) -> Tuple[List[str], bool]:
    """Collect nested dirs holding ``SKILL.md`` under a directory listed through ``fs``.

    Walks in the same pre-order as a local walk (a parent nested skill is
    listed before its own nested skills).

    Symlink cycles are not collected and the walk is depth-bounded:
    ``_listing_identity`` gives each visited directory its filesystem identity
    (``st_dev``/``st_ino``), so a link back to an ancestor is recognised and
    skipped, and ``_NESTED_MAX_DEPTH`` caps any backend whose paths cannot be
    stat'ed.
    """
    names: List[str] = []
    truncated = False
    visited: set[str] = set()

    async def _walk(directory: str, rel: str, depth: int) -> None:
        nonlocal truncated
        if truncated:
            return
        listing = await _list_skill_dir(fs, directory, cache)
        if listing is None:
            return
        identity = _listing_identity(directory, listing)
        if identity in visited:
            return
        visited.add(identity)
        dirs, files = listing
        # ``rel`` is empty for the skill root itself, which is not a nested skill.
        if rel and any(name == _ALLOWED_SKILL_FILE_NAME for name, _ in files):
            names.append(rel)
            if len(names) >= max_names:
                truncated = True
                return
        if depth >= _NESTED_MAX_DEPTH:
            return
        for name, path in sorted(dirs, key=lambda entry: entry[0].lower()):
            if truncated:
                return
            if _skill_tree_skip_name(name, is_dir=True):
                continue
            await _walk(path, f"{rel}/{name}" if rel else name, depth + 1)

    await _walk(root, "", 0)
    return names, truncated


async def _skill_layout_metadata(fs: Any, skill_directory: str) -> Dict[str, Any]:
    """Build directory layout fields for a successful skill_tool result.

    The directory is listed through ``fs`` (``list_directories`` /
    ``list_files``) with the depth, line and name limits and skip rules of the
    skill layout. When the skill root cannot be listed the layout degrades
    instead of failing: the tree is replaced by ``directory_tree_partial_errors``
    and the nested-skill list is empty.
    """
    root = str(PurePosixPath(skill_directory))
    cache: _SkillDirCache = {}
    meta: Dict[str, Any] = {}

    if await _list_skill_dir(fs, root, cache) is None:
        meta["directory_tree_partial_errors"] = _SKILL_TREE_UNAVAILABLE_ERROR
        meta["discovered_skill_names"] = []
        meta["discovered_skill_names_truncated"] = False
        return meta

    out: List[str] = [f"{PurePosixPath(root).name or '.'}/"]
    truncated = await _append_skill_tree_lines(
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

    nested_names, nested_truncated = await _collect_nested_skill_names(fs, root, cache=cache)
    meta["discovered_skill_names"] = nested_names
    meta["discovered_skill_names_truncated"] = nested_truncated
    return meta


async def _warn_if_sandbox_skill_declares_permissions(fs: Any, skill: Skill) -> None:
    """Log a warning when a skill the host cannot read ships a permission declaration.

    ``skill_permissions.json`` of a sandbox-only skill lives only in the sandbox,
    so the authorization gate cannot resolve it on the host and lets the load
    through without an overlay. The declaration would otherwise be ignored
    silently. Skills whose directory the host can read are skipped: the gate
    parses their declaration itself. This is a log-only probe: the result handed
    to the model and the load outcome are not changed.
    """
    # Imported lazily: the security package must not join the tools import chain.
    from openjiuwen.harness.security.skill_authorization import SKILL_PERMISSION_FILENAME

    try:
        host_readable = Path(str(skill.directory)).is_dir()
    except (OSError, ValueError):
        # Unstatable on this host, or not a path this host can even represent.
        host_readable = False
    if host_readable:
        return
    permission_path = build_skill_file_path(skill, SKILL_PERMISSION_FILENAME)
    try:
        # The fs protocol has no ``exists``; a one-line read tells the file apart.
        result = await fs.read_file(permission_path, head=1, only_read=True)
    except Exception as exc:
        logger.debug(f"[SkillTool] permission file probe failed for {permission_path}: {exc}")
        return
    if _result_code(result) == 0:
        logger.warning(
            "[SkillTool] sandbox skill '%s' declares permissions in %s (%s); the "
            "declaration cannot be resolved on the host and was ignored",
            skill.name,
            SKILL_PERMISSION_FILENAME,
            permission_path,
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


def _is_primary_skill_relative_file(file_path: str) -> bool:
    """Whether ``file_path`` is the Skill's top-level ``SKILL.md``.

    Nested ``sub/SKILL.md`` reads are legitimate content access, but they are
    not proof that the top-level Skill itself was loaded.
    """
    return file_path.replace("\\", "/").removeprefix("./") == _ALLOWED_SKILL_FILE_NAME


def _record_team_skill_load_evidence(
    skill_name: str,
    content: str,
    skill_directory: str,
    *,
    session: Any = None,
) -> None:
    """Best-effort load evidence for a team's explicit Skill request.

    Nothing happens outside a team request scope: the lookup is a dict miss on
    an empty registry. Imports are local so the harness does not depend on
    ``agent_teams`` at module load, and every failure is swallowed — evidence
    collection must never affect a non-team Skill read.
    """
    try:
        session_id = ""
        getter = getattr(session, "get_session_id", None)
        if callable(getter):
            session_id = str(getter() or "")
        if not session_id:
            from openjiuwen.agent_teams.context import get_session_id

            session_id = str(get_session_id() or "")
        if not session_id:
            return
        from openjiuwen.agent_teams.skill.request_scope import record_loaded_skill

        record_loaded_skill(
            skill_name,
            content=content,
            skill_directory=str(skill_directory),
            session_id=session_id,
        )
    except Exception:
        return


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

            # A sandbox-only skill cannot be authorized on the host; do not let a
            # shipped permission declaration disappear without a trace. The probe
            # is log-only and must never fail the load.
            try:
                await _warn_if_sandbox_skill_declares_permissions(fs, skill)
            except Exception as exc:
                logger.debug(
                    f"[SkillTool] permission declaration probe failed for '{skill.name}': {exc}"
                )
            # Only the top-level SKILL.md proves that this Skill itself was
            # loaded; reading ``sub/SKILL.md`` is a nested content read.
            if _is_primary_skill_relative_file(relative_file_path):
                _record_team_skill_load_evidence(
                    skill.name,
                    skill_file_content,
                    skill_directory,
                    session=kwargs.get("session"),
                )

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

            # Layout is listed through sys_operation fs calls: local in local
            # deployment, the sandbox in brain-hand separation.
            layout = await _skill_layout_metadata(fs, skill_directory)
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
