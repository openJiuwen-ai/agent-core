# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Location-independent, once-exact protection for Git execution control files.

The fixed hook-name floor covers custom ``core.hooksPath`` values without
invoking Git on an untrusted repository. Repository redirections, global and
system configuration, and a bounded include graph are protected for writes.
Reads and inactive ``*.sample`` writes are not changed by this guard.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from openjiuwen.harness.security.permission_engine.fileguard.path_extract import (
    extract_accesses_native,
)
from openjiuwen.harness.security.permission_engine.models import (
    PermissionLevel,
    PermissionResult,
)

# Single source of truth for both this guard and JiuwenSwarm's hooks-disabled
# directory validation. Do not copy this list into product code.
GIT_HOOK_BASENAMES = frozenset(
    {
        "applypatch-msg",
        "commit-msg",
        "fsmonitor-watchman",
        "p4-changelist",
        "p4-post-changelist",
        "p4-prepare-changelist",
        "p4-pre-submit",
        "post-applypatch",
        "post-checkout",
        "post-commit",
        "post-index-change",
        "post-merge",
        "post-receive",
        "post-rewrite",
        "post-update",
        "pre-applypatch",
        "pre-auto-gc",
        "pre-commit",
        "pre-merge-commit",
        "pre-push",
        "pre-rebase",
        "pre-receive",
        "prepare-commit-msg",
        "proc-receive",
        "push-to-checkout",
        "reference-transaction",
        "sendemail-validate",
        "update",
    }
)

GIT_CONTROL_PLANE_RULE = "immutable_project_execution_config"
_MUTATING_ACTIONS = frozenset({"write", "exec", "delete"})
_REDIRECT_BASENAMES = frozenset({"config.worktree", "gitdir", "commondir"})
_CONFIG_BASENAMES = frozenset({".gitconfig", "gitconfig"})
_MAX_CONFIG_FILES = 64
_MAX_INCLUDE_DEPTH = 8
_MAX_CONFIG_BYTES = 1024 * 1024
_MAX_REDIRECT_BYTES = 4096
_GIT_CONFIG_TEXT = re.compile(r"(?i)\bgit(?:\.exe)?\b[^\r\n;|&]*\bconfig\b")
_SECTION = re.compile(
    r'^[ \t]*\[[ \t]*([A-Za-z0-9.-]+)(?:[ \t]+"(?:\\.|[^"\\])*")?'
    r"[ \t]*\][ \t]*(?:[;#].*)?$"
)
_ASSIGNMENT = re.compile(r"^[ \t]*([A-Za-z][A-Za-z0-9-]*)[ \t]*(?:=[ \t]*(.*))?$")
_READ_CONFIG_COMMANDS = frozenset({"get", "list"})
_WRITE_CONFIG_COMMANDS = frozenset({"set", "unset", "rename-section", "remove-section", "edit"})
_READ_CONFIG_OPTIONS = frozenset(
    {
        "--get",
        "--get-all",
        "--get-regexp",
        "--get-urlmatch",
        "--get-color",
        "--get-colorbool",
        "--list",
        "-l",
    }
)
_WRITE_CONFIG_OPTIONS = frozenset(
    {
        "--add",
        "--replace-all",
        "--unset",
        "--unset-all",
        "--rename-section",
        "--remove-section",
        "--edit",
        "-e",
    }
)
_NEUTRAL_CONFIG_OPTIONS = frozenset(
    {
        "--all",
        "--fixed-value",
        "--includes",
        "--no-includes",
        "--name-only",
        "--null",
        "-z",
        "--show-names",
        "--show-origin",
        "--show-scope",
    }
)
_VALUE_CONFIG_OPTIONS = frozenset({"--blob", "--default", "--type", "--url", "--value"})


class _GitConfigError(ValueError):
    """A Git context or include graph cannot be analyzed safely."""


def _without_ads(path: Path) -> Path:
    drive = path.drive
    drive_length = len(drive)
    tail = str(path)[drive_length:]
    return Path(drive + tail.split(":", 1)[0])


def _lexical_git_control_path(path: Path) -> str:
    if not isinstance(path, Path) or not path.is_absolute():
        raise ValueError("Git control-plane access requires an absolute Path")
    candidate = _without_ads(path.expanduser())
    return os.path.normcase(os.path.normpath(os.path.abspath(str(candidate))))


def canonical_git_control_path(path: Path) -> str:
    """Canonicalize an absolute path and collapse NTFS ADS to its base file."""
    candidate = _without_ads(path.expanduser()) if isinstance(path, Path) and path.is_absolute() else path
    if not isinstance(candidate, Path) or not candidate.is_absolute():
        raise ValueError("Git control-plane access requires an absolute Path")
    try:
        value = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Git control-plane path cannot be canonicalized") from exc
    return os.path.normcase(os.path.normpath(str(value)))


def _path_aliases(path: Path) -> list[str]:
    return list(dict.fromkeys((_lexical_git_control_path(path), canonical_git_control_path(path))))


def _parts(canonical: str) -> list[str]:
    return [part.lower() for part in canonical.replace("\\", "/").split("/") if part]


def _git_hooks_tree(parts: list[str]) -> bool:
    for index, part in enumerate(parts[:-1]):
        following_index = index + 1
        following = parts[following_index:]
        is_git_dir = part == ".git" or part.endswith(".git")
        if is_git_dir and following[:1] == ["hooks"]:
            return True
        if part == ".git" and following:
            if following[0] in {"modules", "worktrees"} and "hooks" in following[1:]:
                return True
    return False


def _standard_hook_name(name: str) -> bool:
    return any(name == hook or name.startswith(f"{hook}.") for hook in GIT_HOOK_BASENAMES)


def _path_kind(path: Path) -> str | None:
    try:
        value = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISDIR(value.st_mode):
        return "directory"
    if stat.S_ISREG(value.st_mode):
        return "file"
    return "other"


def _looks_like_git_dir(path: Path) -> bool:
    head = _path_kind(path / "HEAD")
    common = _path_kind(path / "commondir")
    objects = _path_kind(path / "objects")
    refs = _path_kind(path / "refs")
    has_head = head == "file"
    has_common_dir = common == "file"
    has_object_store = objects == "directory" and refs == "directory"
    if has_head and (has_common_dir or has_object_store):
        return True
    if any(kind is not None for kind in (head, common, objects, refs)):
        raise _GitConfigError("Git directory markers are incomplete")
    return False


def _environment_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value).expanduser() if value and value.strip() else None


def _has_relative_environment_config_path() -> bool:
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "XDG_CONFIG_HOME"):
        path = _environment_path(name)
        if path is not None and not path.is_absolute():
            return True
    return False


def _global_config_paths() -> list[Path]:
    explicit = _environment_path("GIT_CONFIG_GLOBAL")
    home = Path.home()
    xdg = _environment_path("XDG_CONFIG_HOME") or home / ".config"
    return list(
        dict.fromkeys(
            [
                *([explicit] if explicit is not None else []),
                home / ".gitconfig",
                xdg / "git" / "config",
            ]
        )
    )


def _system_config_paths() -> list[Path]:
    explicit = _environment_path("GIT_CONFIG_SYSTEM")
    if explicit is not None:
        return [explicit]
    candidates: list[Path] = []
    if os.name == "nt":
        program_data = os.environ.get("ProgramData")
        if program_data:
            candidates.append(Path(program_data) / "Git" / "config")
        for variable in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(variable)
            if base:
                candidates.append(Path(base) / "Git" / "etc" / "gitconfig")
    else:
        candidates.extend((Path("/etc/gitconfig"), Path("/usr/local/etc/gitconfig")))
    executable = shutil.which("git")
    if executable:
        binary = Path(executable).resolve(strict=False)
        for parent in binary.parents:
            if parent.name.lower() in {"bin", "cmd"}:
                candidates.append(parent.parent / "etc" / "gitconfig")
                break
    return list(dict.fromkeys(candidates))


def _standard_config_identities() -> set[str]:
    identities: set[str] = set()
    for path in [*_global_config_paths(), *_system_config_paths()]:
        if path.is_absolute():
            identities.update(_path_aliases(path))
    return identities


def _git_config(canonical: str, parts: list[str], name: str) -> bool:
    if name == ".git" or name in _REDIRECT_BASENAMES or name in _CONFIG_BASENAMES:
        return True
    if canonical in _standard_config_identities():
        return True
    if name != "config":
        return False
    if ".git" in parts[:-1] or (len(parts) > 1 and parts[-2].endswith(".git")):
        return True
    parent = Path(canonical).parent
    try:
        return _looks_like_git_dir(parent)
    except OSError as exc:
        raise ValueError("Git directory metadata cannot be inspected") from exc


def _classify_canonical(canonical: str, action: str) -> str | None:
    parts = _parts(canonical)
    if not parts:
        return None
    name = parts[-1]
    hooks_tree = _git_hooks_tree(parts)
    inactive_sample = name.endswith(".sample") and action in {"write", "delete"}
    if not inactive_sample and (hooks_tree or _standard_hook_name(name)):
        return "hook"
    if _git_config(canonical, parts, name):
        return "redirect"
    return None


def classify_git_control_plane(
    path: Path,
    action: str,
) -> tuple[str, str] | None:
    """Return ``(category, canonical_path)`` for a protected mutation.

    Both the spelling supplied by the caller and the resolved target are
    classified. This prevents a linked ``.git`` directory from hiding its
    lexical control-plane alias during canonicalization.
    """
    if action == "read":
        return None
    if action not in _MUTATING_ACTIONS:
        raise ValueError(f"Unsupported Git control-plane action: {action}")
    aliases = _path_aliases(path)
    for candidate in aliases:
        category = _classify_canonical(candidate, action)
        if category is not None:
            return category, aliases[-1]
    if _referenced_by_local_config(aliases):
        return "redirect", aliases[-1]
    return None


def is_git_control_plane_result(result: PermissionResult) -> bool:
    """Identify Git-specific display copy without changing the legacy rule id."""
    if result.matched_rule == GIT_CONTROL_PLANE_RULE and (result.reason or "").startswith("Git 控制面"):
        return True
    for raw in result.external_paths or []:
        try:
            if classify_git_control_plane(Path(raw), "write") is not None:
                return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False


def _read_regular_file(path: Path, limit: int) -> bytes:
    value = os.stat(path)
    if not stat.S_ISREG(value.st_mode) or value.st_size > limit:
        raise _GitConfigError("Git configuration is not a bounded regular file")
    with path.open("rb") as stream:
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise _GitConfigError("Git configuration exceeds the analysis limit")
    return payload


def _has_invalid_redirect_text(text: str) -> bool:
    return not text or any(character in text for character in ("\x00", "\n", "\r"))


def _redirect_target(path: Path, *, prefix: str) -> Path:
    try:
        text = _read_regular_file(path, _MAX_REDIRECT_BYTES).decode("utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise _GitConfigError("Git redirection cannot be read") from exc
    if prefix == "gitdir:":
        match = re.fullmatch(r"(?i)gitdir:[ \t]*(.+)", text)
        if not match:
            raise _GitConfigError("Git redirection has an unsupported form")
        text = match.group(1).strip()
    if _has_invalid_redirect_text(text):
        raise _GitConfigError("Git redirection has an invalid target")
    target = Path(text).expanduser()
    if not target.is_absolute():
        target = path.parent / target
    try:
        return target.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise _GitConfigError("Git redirection target cannot be resolved") from exc


def _discover_git_context(start: Path, explicit_git_dir: str | None = None) -> tuple[Path, Path]:
    """Return real and common GitDirs without invoking Git."""
    try:
        cwd = start.expanduser().resolve(strict=False)
        if explicit_git_dir:
            git_dir = Path(explicit_git_dir).expanduser()
            if not git_dir.is_absolute():
                git_dir = cwd / git_dir
            git_dir = git_dir.resolve(strict=False)
        else:
            environment_dir = _environment_path("GIT_DIR")
            if environment_dir is not None:
                if not environment_dir.is_absolute():
                    environment_dir = cwd / environment_dir
                git_dir = environment_dir.resolve(strict=False)
            else:
                git_dir = None
                for parent in (cwd, *cwd.parents):
                    marker = parent / ".git"
                    try:
                        os.lstat(marker)
                    except (FileNotFoundError, NotADirectoryError):
                        if _looks_like_git_dir(parent):
                            git_dir = parent
                            break
                        continue
                    kind = _path_kind(marker)
                    if kind == "directory":
                        git_dir = marker.resolve(strict=False)
                    elif kind == "file":
                        git_dir = _redirect_target(marker, prefix="gitdir:")
                    else:
                        raise _GitConfigError("Git marker cannot be inspected")
                    break
                if git_dir is None:
                    raise _GitConfigError("No repository context is available")
        common_dir = git_dir
        common_override = _environment_path("GIT_COMMON_DIR")
        if common_override is not None:
            common_dir = common_override
            if not common_dir.is_absolute():
                common_dir = cwd / common_dir
            common_dir = common_dir.resolve(strict=False)
        else:
            marker_kind = _path_kind(git_dir / "commondir")
            if marker_kind == "file":
                common_dir = _redirect_target(git_dir / "commondir", prefix="")
            elif marker_kind is not None:
                raise _GitConfigError("Git common directory cannot be inspected")
        if not _looks_like_git_dir(git_dir) and not _looks_like_git_dir(common_dir):
            raise _GitConfigError("Git directory markers are incomplete")
        return git_dir, common_dir
    except (OSError, RuntimeError) as exc:
        raise _GitConfigError("Git repository context cannot be resolved") from exc


def _optional_git_context(start: Path) -> tuple[Path, Path] | None:
    """Return no context outside a repository, but fail closed inside a broken one."""
    try:
        cwd = start.expanduser().resolve(strict=False)
        if _environment_path("GIT_DIR") is not None:
            return _discover_git_context(cwd)
        for parent in (cwd, *cwd.parents):
            try:
                os.lstat(parent / ".git")
                return _discover_git_context(cwd)
            except (FileNotFoundError, NotADirectoryError):
                if _looks_like_git_dir(parent):
                    return _discover_git_context(parent)
                continue
        return None
    except (OSError, RuntimeError) as exc:
        raise _GitConfigError("Git repository context cannot be inspected") from exc


def _parse_include_value(raw: str) -> str:
    value: list[str] = []
    quoted = False
    escaped = False
    text = raw.strip()
    for index, char in enumerate(text):
        if escaped:
            replacements = {"n": "\n", "t": "\t", "b": "\b", "\\": "\\", '"': '"'}
            if char not in replacements:
                raise _GitConfigError("Git include path has an unsupported escape")
            value.append(replacements[char])
            escaped = False
            continue
        if char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        else:
            is_comment_marker = char in "#;" and not quoted
            follows_separator = index == 0 or text[index - 1].isspace()
            if is_comment_marker and follows_separator:
                break
            value.append(char)
    if quoted or escaped:
        raise _GitConfigError("Git include path is not terminated")
    result = "".join(value).strip()
    if not result or "\x00" in result or "%(" in result:
        raise _GitConfigError("Git include path cannot be expanded safely")
    return result


def _include_paths(path: Path) -> list[str]:
    try:
        text = _read_regular_file(path, _MAX_CONFIG_BYTES).decode("utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise _GitConfigError("Git configuration cannot be read") from exc
    includes: list[str] = []
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if line.lstrip().startswith("["):
            match = _SECTION.fullmatch(line)
            if not match:
                raise _GitConfigError("Git configuration section cannot be parsed")
            section = match.group(1).lower()
            continue
        if section not in {"include", "includeif"}:
            continue
        match = _ASSIGNMENT.fullmatch(line)
        if not match:
            raise _GitConfigError("Git include directive cannot be parsed")
        key, raw = match.groups()
        if key.lower() == "path":
            if raw is None:
                raise _GitConfigError("Git include path is missing")
            includes.append(_parse_include_value(raw))
    return includes


def _referenced_by_local_config(aliases: list[str]) -> bool:
    """Find explicit ``--file`` includes beside a target, with bounded I/O."""
    targets = set(aliases)
    parents = list(dict.fromkeys(str(Path(alias).parent) for alias in aliases))
    for raw_parent in parents:
        try:
            with os.scandir(raw_parent) as scanner:
                entries: list[os.DirEntry[str]] = []
                for entry in scanner:
                    name = entry.name.lower()
                    suffix = Path(name).suffix
                    if not (
                        name in {"config", "gitconfig", ".gitconfig"}
                        or suffix in {".cfg", ".conf", ".config", ".ini"}
                        or "config" in name
                        or "include" in name
                    ):
                        continue
                    if len(entries) >= 32:
                        return True
                    entries.append(entry)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True
        for entry in entries:
            name = entry.name.lower()
            suffix = Path(name).suffix
            if not (
                name in {"config", "gitconfig", ".gitconfig"}
                or suffix in {".cfg", ".conf", ".config", ".ini"}
                or "config" in name
                or "include" in name
            ):
                continue
            candidate = Path(entry.path)
            try:
                if _path_kind(candidate) != "file":
                    continue
                for raw in _include_paths(candidate):
                    include = Path(raw).expanduser()
                    if not include.is_absolute():
                        include = candidate.parent / include
                    if targets.intersection(_path_aliases(include)):
                        return True
            except (OSError, RuntimeError, ValueError, _GitConfigError):
                # A nearby file claims Git config syntax but cannot be analyzed;
                # do not turn that uncertainty into an ordinary write ALLOW.
                return True
    return False


def _protected_config_graph(workspace: Path) -> tuple[set[str], bool]:
    protected: set[str] = set()
    failed = _has_relative_environment_config_path()
    roots = [path for path in [*_global_config_paths(), *_system_config_paths()] if path.is_absolute()]
    environment_config = _environment_path("GIT_CONFIG")
    if environment_config is not None:
        roots.append(environment_config if environment_config.is_absolute() else workspace / environment_config)
    try:
        context = _optional_git_context(workspace)
        if context is not None:
            git_dir, common_dir = context
            roots.extend((common_dir / "config", git_dir / "config", git_dir / "config.worktree"))
    except _GitConfigError:
        failed = True
    pending: list[tuple[Path, int]] = []
    for root in roots:
        try:
            protected.update(_path_aliases(root))
            pending.append((root, 0))
        except (OSError, RuntimeError, ValueError):
            failed = True
    visited: set[str] = set()
    while pending and len(visited) < _MAX_CONFIG_FILES:
        path, depth = pending.pop(0)
        try:
            canonical = canonical_git_control_path(path)
            if canonical in visited:
                continue
            visited.add(canonical)
            if _path_kind(path) is None:
                continue
            if depth > _MAX_INCLUDE_DEPTH:
                raise _GitConfigError("Git include graph is too deep")
            for raw in _include_paths(path):
                include = Path(raw).expanduser()
                if not include.is_absolute():
                    include = path.parent / include
                protected.update(_path_aliases(include))
                pending.append((include, depth + 1))
        except (OSError, RuntimeError, ValueError, _GitConfigError):
            failed = True
            break
    if pending:
        failed = True
    return protected, failed


def _git_config_calls(tool_name: str, tool_args: Mapping[str, Any], config: Mapping[str, Any]) -> list[dict | None]:
    from openjiuwen.harness.security.permission_engine.approve.command_identity import literal_shell_words
    from openjiuwen.harness.security.permission_engine.fileguard.path_extract import shell_type_for_file_access
    from openjiuwen.harness.security.permission_engine.toolguard.shell_ast import parse_shell_for_permission
    from openjiuwen.harness.security.permission_engine.toolguard.tool_categories import (
        is_shell_tool,
        shell_tools_from_config,
    )

    if not is_shell_tool(tool_name, shell_tools_from_config(config)):
        return []
    command = str(tool_args.get("command") or tool_args.get("cmd") or "")
    shell = shell_type_for_file_access(tool_name, tool_args)
    parsed = parse_shell_for_permission(command)
    if parsed.kind != "simple":
        return [None] if _GIT_CONFIG_TEXT.search(command) else []
    calls: list[dict | None] = []
    for subcommand in parsed.subcommands:
        dialect = "powershell" if shell in {"powershell", "pwsh"} else "bash"
        words = literal_shell_words(subcommand.text, dialect)
        if not words:
            if _GIT_CONFIG_TEXT.search(subcommand.text):
                calls.append(None)
            continue
        call = _parse_git_config_words(words)
        if call is not None:
            calls.append(call)
        elif _GIT_CONFIG_TEXT.search(subcommand.text) and words[0].lower() not in {"echo", "printf"}:
            calls.append(None)
    return calls


def _parse_git_config_words(words: list[str]) -> dict | None:
    executable = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if executable.endswith(".exe"):
        executable = executable[:-4]
    if executable != "git":
        return None
    cwd_options: list[str] = []
    git_dir = None
    index = 1
    while index < len(words) and words[index] != "config":
        token = words[index]
        if token == "-C" and index + 1 < len(words):
            index += 1
            cwd_options.append(words[index])
        elif token.startswith("-C") and len(token) > 2:
            cwd_options.append(token[2:])
        elif token == "--git-dir" and index + 1 < len(words):
            index += 1
            git_dir = words[index]
        elif token.startswith("--git-dir="):
            git_dir = token.split("=", 1)[1]
        elif token == "--work-tree" and index + 1 < len(words):
            index += 1
        elif token.startswith("--work-tree=") or token.startswith("--"):
            pass
        else:
            return None
        index += 1
    if index >= len(words) or words[index] != "config":
        return None
    index += 1
    rest = words[index:]
    if not rest:
        return {"write": None, "uncertain": True}
    action = rest[0] if rest[0] in _READ_CONFIG_COMMANDS | _WRITE_CONFIG_COMMANDS else None
    if action in _READ_CONFIG_COMMANDS:
        return {"write": False, "uncertain": False}
    tokens = rest[1:] if action else rest
    scope = "local"
    file_target = None
    options: list[str] = []
    positional: list[str] = []
    uncertain = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"--local", "--worktree", "--global", "--system"}:
            if scope != "local" and scope != token[2:]:
                uncertain = True
            scope = token[2:]
        elif token in {"--file", "-f"}:
            if index + 1 >= len(tokens):
                uncertain = True
                break
            index += 1
            scope = "file"
            file_target = tokens[index]
        elif token.startswith("--file="):
            scope = "file"
            file_target = token.split("=", 1)[1]
        elif token in _VALUE_CONFIG_OPTIONS:
            if index + 1 >= len(tokens):
                uncertain = True
                break
            index += 1
        elif any(token.startswith(option + "=") for option in _VALUE_CONFIG_OPTIONS):
            pass
        elif token in _READ_CONFIG_OPTIONS | _WRITE_CONFIG_OPTIONS:
            options.append(token)
        elif token in _NEUTRAL_CONFIG_OPTIONS:
            pass
        elif token == "--":
            index += 1
            positional.extend(tokens[index:])
            break
        elif token.startswith("-"):
            uncertain = True
        else:
            positional.append(token)
        index += 1
    read = bool(set(options) & _READ_CONFIG_OPTIONS)
    write = action in _WRITE_CONFIG_COMMANDS or bool(set(options) & _WRITE_CONFIG_OPTIONS)
    if read and write:
        write = False
        uncertain = True
    elif not action and not options:
        if len(positional) >= 2:
            write = True
        elif len(positional) == 1 and not uncertain:
            return {"write": False, "uncertain": False}
    elif read:
        write = False
    return {
        "write": write if not uncertain or action or options else None,
        "uncertain": uncertain,
        "scope": scope,
        "file_target": file_target,
        "cwd_options": cwd_options,
        "git_dir": git_dir,
    }


def _git_config_target(call: dict, workspace: Path) -> Path:
    try:
        cwd = workspace.expanduser().resolve(strict=False)
        for raw in call.get("cwd_options") or []:
            part = Path(raw).expanduser()
            cwd = (part if part.is_absolute() else cwd / part).resolve(strict=False)
        scope = call.get("scope", "local")
        if scope == "file":
            target = Path(call.get("file_target") or "").expanduser()
            return (target if target.is_absolute() else cwd / target).resolve(strict=False)
        if scope == "global":
            explicit = _environment_path("GIT_CONFIG_GLOBAL")
            target = explicit or Path.home() / ".gitconfig"
            return (target if target.is_absolute() else cwd / target).resolve(strict=False)
        if scope == "system":
            paths = _system_config_paths()
            if not paths:
                raise _GitConfigError("System Git configuration is unavailable")
            target = paths[0]
            return (target if target.is_absolute() else cwd / target).resolve(strict=False)
        environment_config = _environment_path("GIT_CONFIG")
        if environment_config is not None:
            return (environment_config if environment_config.is_absolute() else cwd / environment_config).resolve(
                strict=False,
            )
        git_dir, common_dir = _discover_git_context(cwd, call.get("git_dir"))
        return (git_dir / "config.worktree" if scope == "worktree" else common_dir / "config").resolve(strict=False)
    except (OSError, RuntimeError, ValueError, _GitConfigError) as exc:
        raise _GitConfigError("Git config target cannot be determined") from exc


class GitControlPlaneGuard:
    """Apply the same ASK once/exact floor to tool args and native resources."""

    def __init__(
        self,
        permission_config: Mapping[str, Any] | None = None,
        workspace_root: Path | None = None,
    ) -> None:
        self._permission_config = permission_config
        self._workspace_root = workspace_root

    def evaluate(
        self,
        tool_name: str,
        tool_args: Mapping[str, Any],
        workspace: Path | None = None,
    ) -> PermissionResult | None:
        bound_workspace = workspace or self._workspace_root or Path.cwd()
        accesses = extract_accesses_native(
            tool_name,
            dict(tool_args),
            bound_workspace,
            self._permission_config,
        )
        resources = [(path, action) for path, action, _source in accesses]
        force_ask = False
        for call in _git_config_calls(tool_name, tool_args, self._permission_config or {}):
            if call is not None and call.get("write") is False and not call.get("uncertain"):
                continue
            force_ask = True
            if call is not None:
                try:
                    resources.append((_git_config_target(call, bound_workspace), "write"))
                except _GitConfigError:
                    pass
        return self._evaluate(resources, bound_workspace, force_ask=force_ask)

    def evaluate_accesses(
        self,
        accesses: Sequence[tuple[Path, str]],
        *,
        workspace: Path | None = None,
    ) -> PermissionResult | None:
        return self._evaluate(accesses, workspace or self._workspace_root or Path.cwd())

    @staticmethod
    def _evaluate(
        accesses: Sequence[tuple[Path, str]],
        workspace: Path,
        *,
        force_ask: bool = False,
    ) -> PermissionResult | None:
        if isinstance(accesses, (str, bytes)):
            raise ValueError("Invalid Git control-plane resource collection")
        aliases: list[str] = []
        resources: list[tuple[Path, str, list[str]]] = []
        for access in accesses:
            if not isinstance(access, (tuple, list)) or len(access) != 2:
                raise ValueError("Invalid Git control-plane resource")
            path, action = access
            if action not in {"read", *_MUTATING_ACTIONS}:
                raise ValueError(f"Unsupported Git control-plane action: {action}")
            try:
                path_names = _path_aliases(path)
            except (OSError, RuntimeError, ValueError):
                if action != "read":
                    raise
                # Reads never change Git's control plane. An unreadable or
                # non-native path must not turn an ordinary read into a denial;
                # every mutating sibling is still validated strictly below.
                continue
            aliases.extend(path_names)
            resources.append((path, action, path_names))
        aliases = list(dict.fromkeys(aliases))
        if not any(action != "read" for _path, action, _names in resources) and not force_ask:
            return None
        protected, graph_failed = _protected_config_graph(workspace)
        matches: list[tuple[str, str, str]] = []
        for path, action, path_names in resources:
            if action == "read":
                continue
            match = classify_git_control_plane(path, action)
            if match is not None:
                matches.append((match[0], match[1], action))
            elif any(name in protected for name in path_names):
                matches.append(("redirect", path_names[-1], action))
        if graph_failed:
            return PermissionResult(
                permission=PermissionLevel.ASK,
                matched_rule=GIT_CONTROL_PLANE_RULE,
                reason="Git 控制面仓库上下文或配置包含关系无法安全判定，需要当次精确授权。",
                external_paths=aliases,
            )
        if not matches and not force_ask:
            return None
        category = "hook" if any(item[0] == "hook" for item in matches) else "redirect"
        targets = "、".join(dict.fromkeys(item[1] for item in matches))
        detail = f"：{targets}" if targets else "；目标无法安全确定"
        return PermissionResult(
            permission=PermissionLevel.ASK,
            matched_rule=GIT_CONTROL_PLANE_RULE,
            reason=(
                f"Git 控制面{category}变更需要当次精确授权{detail}。"
                "该文件可能在今后的 checkout、commit、push 等 Git 操作中自动执行命令；"
                "不得改用其他路径、编码、脚本或重命名绕过。"
            ),
            external_paths=aliases,
        )


__all__ = [
    "GIT_CONTROL_PLANE_RULE",
    "GIT_HOOK_BASENAMES",
    "GitControlPlaneGuard",
    "canonical_git_control_path",
    "classify_git_control_plane",
    "is_git_control_plane_result",
]
