# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static safety checks for generated scripts and interpreter payloads.

The checks are intentionally conservative for *recursive* deletes whose target
cannot be proven to stay inside the workspace.  They never execute a command.
The module is shared by file tools, shell tools, and (later) the permission
engine so every entry point applies the same rules.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SCRIPT_SUFFIXES = (".bat", ".cmd", ".ps1", ".sh", ".bash", ".py", ".js", ".vbs")
GENERATED_SCRIPT_SUFFIXES = (".bat", ".cmd", ".ps1", ".sh", ".bash")
MAX_SCRIPT_BYTES = 256 * 1024
MAX_SCAN_LINES = 4000

_SCRIPT_SAFETY_PREFIX = "[SCRIPT_SAFETY] blocked: "

_DELETE_CMD_RE = re.compile(
    r"(?i)(?:^|[&|(;{]\s*"
    r"|\b(?:do|then|else)\b\s*\(?\s*"
    r"|(?:^|[&|(;{]\s*)@?(?:cmd(?:\.exe)?\s+(?://c|/c)|"
    r"(?:powershell|pwsh)(?:\.exe)?\b[^\r\n;|&]*?(?:-command|-c))\s+[\"']?"
    r"|\bif\s+(?:not\s+)?exist\s+(?:\"[^\"]*\"|'[^']*'|[^\s&|;)]+)\s+"
    r"|\bif\s+\S+\s*==\s*\S+\s+"
    r"|\bif\s+\S+\s+(?:equ|neq|lss|leq|gtr|geq)\s+\S+\s+"
    r"|\bif\s+(?:defined\s+\S+|errorlevel\s+\d+)\s+"
    r")"
    r"(?:(?:call|start)\s+)?"
    r"(?P<cmd>rmdir|rd|del|erase|remove-item|ri|rm|unlink|shred)\b"
    r"(?=(?P<rest>[^\r\n)&|;]*))"
)
_PY_DELETE_RE = re.compile(
    r"(?i)\b(?:shutil\.rmtree|os\.(?:remove|unlink|rmdir))\s*\((?P<args>[^)]*)"
)
_PATHLIB_DELETE_RE = re.compile(
    r"(?i)\b(?:pathlib\.)?Path\s*\((?P<path>[^)]*)\)\s*\.\s*(?:unlink|rmdir)\s*\("
)
_JS_DELETE_RE = re.compile(
    r"(?i)\b(?:fs\.(?:rmSync|rm)|unlinkSync|rmdirSync|rmSync)\s*\((?P<args>[^)]*)"
)
_FIND_RE = re.compile(r"(?i)\bfind\b(?P<rest>[^\r\n;|&]*)")
_GIT_CLEAN_RE = re.compile(r"(?i)\bgit\b(?P<rest>[^\r\n;|&]*)")
_ROBOCOPY_RE = re.compile(r"(?i)\brobocopy\b(?P<rest>[^\r\n;|&]*)")
_RSYNC_RE = re.compile(r"(?i)\brsync\b(?P<rest>[^\r\n;|&]*)")
_XARGS_RM_RE = re.compile(r"(?i)\bxargs\b(?P<rest>[^\r\n;|&]*)\brm\b(?P<rmrest>[^\r\n;|&]*)")

_MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])/(.*)$")
_DRIVE_ROOT_RE = re.compile(r"^[A-Za-z]:[\\/]*$")
_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:$")
_UNC_ROOT_RE = re.compile(r"^[\\/]{2,}$")
_PARENT_SEGMENT_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")
_WILDCARD_CHARS = frozenset("*?[]{}")
_UNRESOLVABLE_RE = re.compile(
    r"%[^%]+%|![^!]+!|%~[A-Za-z0-9]+|%{1,2}~?[0-9A-Za-z]"
    r"|\$env:|\$[A-Za-z_{]|`[^`]+`|\$\([^)]*\)"
)
_TEMP_VAR_RE = re.compile(
    r"(?i)^(?:%temp%|%tmp%|!temp!|!tmp!|\$env:temp|\$env:tmp|\$\{temp\}|\$\{tmp\})"
)

_SYSTEM_ROOTS = frozenset({
    "c:/windows",
    "c:/program files",
    "c:/program files (x86)",
    "c:/programdata",
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib64",
    "/proc",
    "/sbin",
    "/sys",
    "/usr",
    "/var",
    "/system",
    "/library",
})

_INLINE_PATTERNS = (
    re.compile(r"(?i)(?:^|[&|(;]\s*)(?:python|python3|py)(?:\.exe)?\s+(?:-c|--command)\s+(?P<body>.*)$"),
    re.compile(r"(?i)(?:^|[&|(;]\s*)node(?:\.exe)?\s+(?:-e|--eval)\s+(?P<body>.*)$"),
    re.compile(
        r"(?i)(?:^|[&|(;]\s*)(?:powershell|pwsh)(?:\.exe)?\b[^\r\n;|&]*?"
        r"(?:-command|-c)\s+(?P<body>.*)$"
    ),
    re.compile(r"(?i)(?:^|[&|(;]\s*)(?:bash|sh|zsh|dash)(?:\.exe)?\s+(?:-lc|-c)\s+(?P<body>.*)$"),
)

_CMD_LAUNCH_RE = re.compile(r"(?i)\bcmd(?:\.exe)?\s+(?://c|/c)\s+(?P<body>.*)$")
_CALL_RE = re.compile(r"(?i)(?:^|[&|(;]\s*)call\s+(?P<body>.*)$")
_PS_FILE_RE = re.compile(r"(?i)\b(?:powershell|pwsh)(?:\.exe)?\b[^\r\n;|&]*?-file\s+(?P<body>.*)$")
_POSIX_FILE_RE = re.compile(r"(?i)(?:^|[&|(;]\s*)(?:bash|sh|zsh|dash)(?:\.exe)?\s+(?P<body>.*)$")
_PY_FILE_RE = re.compile(r"(?i)(?:^|[&|(;]\s*)(?:python|python3|py)(?:\.exe)?\s+(?P<body>.*)$")
_NODE_FILE_RE = re.compile(r"(?i)(?:^|[&|(;]\s*)node(?:\.exe)?\s+(?P<body>.*)$")

_FILE_PATTERNS = (
    _CMD_LAUNCH_RE,
    _CALL_RE,
    _PS_FILE_RE,
    _POSIX_FILE_RE,
    _PY_FILE_RE,
    _NODE_FILE_RE,
)
_INTERPRETER_FILE_PATTERNS = (_POSIX_FILE_RE, _PY_FILE_RE, _NODE_FILE_RE)


@dataclass(frozen=True)
class DeleteIntent:
    """One delete statement found in a script or inline command.

    Attributes:
        command: The delete command name (for diagnostics).
        recursive: Whether a recursive/force flag is present.
        force: Whether a force/quiet flag is present.
        targets: Static target tokens as written.
        unresolvable: A target is a variable, parent path, or unknown expression.
        catastrophic: A target is a drive root or a system directory.
        outside_workspace: A resolvable target is outside the workspace.
    """

    command: str
    recursive: bool
    force: bool
    targets: tuple[str, ...]
    unresolvable: bool
    catastrophic: bool
    outside_workspace: bool

    @property
    def dangerous(self) -> bool:
        """Whether this intent must be blocked before execution/write."""
        if self.catastrophic or self.unresolvable:
            return True
        return self.recursive and self.outside_workspace


def is_script_path(path: str | Path) -> bool:
    """Return True when *path* has a script suffix we know how to inspect."""
    return str(path).lower().endswith(SCRIPT_SUFFIXES)


def active_code_page_encoding() -> str:
    """Return the encoding cmd.exe uses for the active code page.

    Returns:
        A Python codec name.  Non-Windows hosts use UTF-8.
    """
    if os.name != "nt":
        return "utf-8"
    try:
        import ctypes

        acp = int(ctypes.windll.kernel32.GetACP())
    except Exception:  # noqa: BLE001 - best-effort platform probe
        return "utf-8"
    codec = {
        932: "cp932",
        936: "gbk",
        949: "cp949",
        1252: "cp1252",
        54936: "gb18030",
        65001: "utf-8",
    }.get(acp, f"cp{acp}")
    try:
        "".encode(codec)
    except LookupError:
        return "utf-8"
    return codec


def prepare_script_text(
    path: str | Path,
    content: str,
    encoding: str = "utf-8",
) -> tuple[str, str]:
    """Normalize text for the target script interpreter.

    ``.bat``/``.cmd`` files always use CRLF and the active code page for
    non-ASCII content.  ``.ps1`` files get a UTF-8 BOM when non-ASCII, because
    Windows PowerShell 5.1 reads BOM-less UTF-8 as ANSI.  Shell scripts are
    normalized to LF.

    Args:
        path: Target file path; its suffix selects the rule.
        content: Logical text supplied by the model.
        encoding: Existing encoding, preserved for ordinary text files.

    Returns:
        ``(content, encoding)`` ready for ``write_file``.

    Raises:
        UnicodeEncodeError: The active code page cannot represent the content.
    """
    lower = str(path).lower()
    if content.startswith("\ufeff"):
        content = content[1:]

    if lower.endswith((".bat", ".cmd")):
        content = content.replace("\r\n", "\n").replace("\r", "\n")
        content = content.replace("\n", "\r\n")
        try:
            content.encode("ascii")
            return content, "utf-8"
        except UnicodeEncodeError:
            codec = active_code_page_encoding()
            content.encode(codec)  # Surface an error instead of writing mojibake.
            return content, codec

    if lower.endswith(".ps1"):
        try:
            content.encode("ascii")
            return content, "utf-8"
        except UnicodeEncodeError:
            return "\ufeff" + content, "utf-8"

    if lower.endswith((".sh", ".bash")):
        content = content.replace("\r\n", "\n").replace("\r", "\n")
        return content, encoding or "utf-8"

    return content, encoding or "utf-8"


def read_script_text(path: str | Path) -> str:
    """Read a script as text using BOM, UTF-8, then GBK detection.

    Args:
        path: Script path.

    Returns:
        Decoded script text.

    Raises:
        OSError: The file cannot be read.
        UnicodeError: The file looks binary.
    """
    raw = Path(path).read_bytes()[:MAX_SCRIPT_BYTES]
    if b"\x00" in raw[:1024]:
        raise UnicodeError("binary script")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gbk", errors="replace")


def scan_script_text(text: str, workspace: str | Path | None = None) -> list[DeleteIntent]:
    """Scan script or inline-command text for delete intents.

    Args:
        text: Script body or inline interpreter code.
        workspace: Workspace root used to decide whether a target is outside.

    Returns:
        Every delete intent found.  Callers should block intents whose
        :attr:`DeleteIntent.dangerous` is true.
    """
    ws = _workspace_path(workspace)
    intents: list[DeleteIntent] = []
    for line in _logical_lines(text):
        if _is_comment(line):
            continue
        for segment in _split_segments(line):
            intents.extend(_scan_segment(segment, ws))
    return intents


def check_generated_script(
    path: str | Path,
    content: str,
    workspace: str | Path | None = None,
) -> Optional[str]:
    """Return an error when a script about to be written is unsafe.

    Args:
        path: Target file path.
        content: Text about to be written.
        workspace: Workspace root for target classification.

    Returns:
        An actionable error string, or ``None`` when the script is safe or not
        a script type.
    """
    if not str(path).lower().endswith(GENERATED_SCRIPT_SUFFIXES):
        return None
    if content.count("\n") + 1 > MAX_SCAN_LINES:
        return (
            f"{_SCRIPT_SAFETY_PREFIX}script is too large to verify "
            f"(more than {MAX_SCAN_LINES} lines)"
        )
    intents = scan_script_text(content, workspace)
    dangerous = [intent for intent in intents if intent.dangerous]
    if not dangerous:
        return None
    first = dangerous[0]
    return (
        f"{_SCRIPT_SAFETY_PREFIX}generated script contains a destructive delete "
        f"with an unsafe target ({first.command} {list(first.targets)}). "
        "Use a constant path inside the workspace; never delete a variable, "
        "drive root, parent path, or bare wildcard target."
    )


def check_script_invocation(
    command: str,
    workdir: str | Path | None = None,
    workspace: str | Path | None = None,
) -> Optional[str]:
    """Return an error when a shell command runs an unsafe script or payload.

    Only script files and inline interpreter payloads are inspected; direct
    commands are left to the permission layer so the user can still approve
    them.

    Args:
        command: Shell command about to run.
        workdir: Directory used to resolve a relative script path.
        workspace: Workspace root for target classification.

    Returns:
        An actionable error string, or ``None`` when nothing unsafe is found.
    """
    payload = detect_script_payload(command)
    ws = _workspace_path(workspace)
    cmd_match = _CMD_LAUNCH_RE.search(command)
    if cmd_match:
        inline_error = _scan_error(
            _body_to_code(cmd_match.group("body")), ws, "cmd /c payload",
        )
        if inline_error:
            return inline_error
    if payload is None:
        return None
    kind, value = payload
    if kind == "inline":
        return _scan_error(value, ws, "inline interpreter code")

    base = Path(workdir) if workdir else Path.cwd()
    script = Path(value)
    if not script.is_absolute():
        script = base / script
    try:
        script = script.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    if not script.is_file():
        return None
    try:
        if script.stat().st_size > MAX_SCRIPT_BYTES:
            return f"{_SCRIPT_SAFETY_PREFIX}script is too large to verify: {script}"
        text = read_script_text(script)
    except (OSError, UnicodeError):
        return f"{_SCRIPT_SAFETY_PREFIX}cannot read script to verify safety: {script}"
    if text.count("\n") + 1 > MAX_SCAN_LINES:
        return (
            f"{_SCRIPT_SAFETY_PREFIX}script is too large to verify: {script} "
            f"(more than {MAX_SCAN_LINES} lines)"
        )
    return _scan_error(text, ws, str(script))


def detect_script_payload(command: str) -> Optional[tuple[str, str]]:
    """Detect a script file or inline interpreter payload in *command*.

    Args:
        command: Shell command.

    Returns:
        ``("file", path)`` or ``("inline", code)``, or ``None`` when the
        command does not invoke an interpreter/script.
    """
    for pattern in _INLINE_PATTERNS:
        match = pattern.search(command)
        if match:
            return "inline", _body_to_code(match.group("body"))

    cmd_match = _CMD_LAUNCH_RE.search(command)
    if cmd_match:
        body = cmd_match.group("body")
        token = _body_to_token(body)
        if token and is_script_path(token):
            return "file", token
        if _starts_with_delete(body):
            return "inline", _body_to_code(body)

    for pattern in _FILE_PATTERNS:
        if pattern is _CMD_LAUNCH_RE:
            continue
        match = pattern.search(command)
        if not match:
            continue
        body = match.group("body")
        token = _body_to_token(body)
        if token and is_script_path(token):
            return "file", token
        if pattern in _INTERPRETER_FILE_PATTERNS:
            token = _first_script_token(body)
            if token:
                return "file", token
    return None


def _first_script_token(body: str) -> str:
    """Find the first token that looks like a script path."""
    try:
        tokens = shlex.split(body, posix=False)
    except ValueError:
        tokens = body.split()
    for token in tokens:
        candidate = _strip_quotes(token)
        if is_script_path(candidate):
            return candidate
    return ""


def _starts_with_delete(text: str) -> bool:
    stripped = _strip_quotes(text.strip().lstrip("@(").strip())
    return bool(_DELETE_CMD_RE.match(stripped))


def _scan_error(text: str, workspace: Path, label: str) -> Optional[str]:
    intents = scan_script_text(text, workspace)
    dangerous = [intent for intent in intents if intent.dangerous]
    if not dangerous:
        return None
    first = dangerous[0]
    return (
        f"{_SCRIPT_SAFETY_PREFIX}{label} contains a destructive delete with an "
        f"unsafe target ({first.command} {list(first.targets)}). "
        "Verify the target is a constant path inside the workspace."
    )


def _workspace_path(workspace: str | Path | None) -> Path:
    if workspace is None:
        try:
            from openjiuwen.core.sys_operation.cwd import get_cwd, get_workspace

            workspace = get_workspace() or get_cwd()
        except Exception:  # noqa: BLE001 - optional runtime context
            workspace = None
    if workspace is None:
        workspace = Path.cwd()
    try:
        return Path(workspace).expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(workspace).absolute()


def _logical_lines(text: str) -> list[str]:
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")[:MAX_SCAN_LINES]
    result: list[str] = []
    pending = ""
    for raw in lines:
        line = pending + raw
        stripped = line.rstrip()
        if stripped.endswith("^") and not stripped.endswith("^^"):
            pending = stripped[:-1] + " "
            continue
        if stripped.endswith("`"):
            pending = stripped[:-1] + " "
            continue
        result.append(line)
        pending = ""
    if pending:
        result.append(pending)
    return result


def _is_comment(line: str) -> bool:
    stripped = line.lstrip()
    lowered = stripped.lower()
    if stripped.startswith("::"):
        return True
    if lowered == "rem" or lowered.startswith("rem ") or lowered.startswith("rem\t"):
        return True
    return stripped.startswith("#")


def _split_segments(line: str) -> list[str]:
    segments: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(line):
        char = line[index]
        if char in {'"', "'"}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            buffer.append(char)
            index += 1
            continue
        if quote is None and char in "&|;":
            segments.append("".join(buffer).strip())
            buffer = []
            while index + 1 < len(line) and line[index + 1] in "&|;":
                index += 1
            index += 1
            continue
        buffer.append(char)
        index += 1
    segments.append("".join(buffer).strip())
    return [segment for segment in segments if segment]


def _scan_segment(segment: str, workspace: Path) -> list[DeleteIntent]:
    intents: list[DeleteIntent] = []
    for match in _DELETE_CMD_RE.finditer(segment):
        intent = _intent_from_match(match, workspace)
        if intent is not None:
            intents.append(intent)

    for pattern in (_PY_DELETE_RE, _JS_DELETE_RE):
        for py_match in pattern.finditer(segment):
            matched = py_match.group(0).lower()
            recursive = "rmtree" in matched or "rmsync" in matched
            intent = _python_intent(py_match.group("args"), workspace, recursive)
            if intent is not None:
                intents.append(intent)

    for path_match in _PATHLIB_DELETE_RE.finditer(segment):
        intent = _python_intent(path_match.group("path"), workspace, False)
        if intent is not None:
            intents.append(intent)

    find_match = _FIND_RE.search(segment)
    if find_match and "-delete" in find_match.group("rest").lower():
        targets = _find_targets(find_match.group("rest"))
        intents.append(
            _make_intent("find", True, True, targets, workspace),
        )

    git_match = _GIT_CLEAN_RE.search(segment)
    if git_match and _is_git_clean(git_match.group("rest")):
        targets = _git_clean_targets(git_match.group("rest"))
        intents.append(
            _make_intent("git clean", True, True, targets, workspace),
        )

    robocopy_match = _ROBOCOPY_RE.search(segment)
    if robocopy_match and _has_any_flag(
        robocopy_match.group("rest"), ("/mir", "/purge"),
    ):
        targets = _last_positional_tokens(robocopy_match.group("rest"), count=1)
        intents.append(
            _make_intent("robocopy", True, True, targets, workspace),
        )

    rsync_match = _RSYNC_RE.search(segment)
    if rsync_match and "--delete" in rsync_match.group("rest").lower():
        targets = _last_positional_tokens(rsync_match.group("rest"), count=1)
        intents.append(
            _make_intent("rsync", True, True, targets, workspace),
        )

    xargs_match = _XARGS_RM_RE.search(segment)
    if xargs_match:
        recursive = _has_recursive_flag(xargs_match.group("rmrest"), "rm")
        if recursive:
            intents.append(
                DeleteIntent(
                    command="xargs rm",
                    recursive=True,
                    force=True,
                    targets=("<xargs input>",),
                    unresolvable=True,
                    catastrophic=False,
                    outside_workspace=False,
                ),
            )
    return intents


def _intent_from_match(match: re.Match[str], workspace: Path) -> DeleteIntent | None:
    command = match.group("cmd").lower()
    tokens = _tokenize(match.group("rest"))
    if command == "remove-item" and not tokens:
        return None
    recursive = _has_recursive_flag(tokens, command)
    force = _has_force_flag(tokens, command)
    targets = _target_tokens(tokens, command)
    if not targets:
        if not recursive:
            return None
        return DeleteIntent(
            command=command,
            recursive=True,
            force=force,
            targets=("<pipeline/stdin input>",),
            unresolvable=True,
            catastrophic=False,
            outside_workspace=False,
        )
    return _make_intent(command, recursive, force, targets, workspace)


def _python_intent(args: str, workspace: Path, recursive: bool) -> DeleteIntent | None:
    target, literal = _first_argument(args)
    if not target:
        return None
    if literal:
        catastrophic, unresolvable, outside = _classify_target(target, workspace)
    else:
        catastrophic, unresolvable, outside = False, True, False
    return DeleteIntent(
        command="python delete",
        recursive=recursive or "recursive" in args.lower(),
        force=False,
        targets=(target,),
        unresolvable=unresolvable,
        catastrophic=catastrophic,
        outside_workspace=outside,
    )


def _make_intent(
    command: str,
    recursive: bool,
    force: bool,
    targets: list[str] | tuple[str, ...],
    workspace: Path,
) -> DeleteIntent:
    catastrophic = False
    unresolvable = False
    outside = False
    for target in targets:
        target_catastrophic, target_unresolvable, target_outside = _classify_target(
            target, workspace,
        )
        catastrophic = catastrophic or target_catastrophic
        unresolvable = unresolvable or target_unresolvable
        outside = outside or target_outside
    return DeleteIntent(
        command=command,
        recursive=recursive,
        force=force,
        targets=tuple(targets),
        unresolvable=unresolvable,
        catastrophic=catastrophic,
        outside_workspace=outside,
    )


def _tokenize(rest: str) -> list[str]:
    try:
        return shlex.split(rest, posix=False)
    except ValueError:
        return rest.split()


def _has_recursive_flag(tokens: list[str] | str, command: str) -> bool:
    if isinstance(tokens, str):
        tokens = _tokenize(tokens)
    for token in tokens:
        lowered = _strip_quotes(token).lower()
        if command in {"rmdir", "rd", "del", "erase"} and lowered == "/s":
            return True
        if command in {"remove-item", "ri"} and lowered.startswith("-recur"):
            return True
        if command == "rm" and lowered.startswith("-") and "r" in lowered:
            return True
        if lowered in {"-r", "-rf", "-fr", "--recursive"}:
            return True
    return False


def _has_force_flag(tokens: list[str] | str, command: str) -> bool:
    if isinstance(tokens, str):
        tokens = _tokenize(tokens)
    for token in tokens:
        lowered = _strip_quotes(token).lower()
        if command in {"rmdir", "rd", "del", "erase"} and lowered in {"/q", "/f"}:
            return True
        if command in {"remove-item", "ri"} and lowered in {"-force", "-fo"}:
            return True
        if command in {"rm", "unlink", "shred"} and lowered in {"-f", "-rf", "-fr", "--force"}:
            return True
    return False


_CMD_SWITCHES = frozenset({"/s", "/q", "/f", "/a", "/p"})


def _target_tokens(tokens: list[str], command: str) -> list[str]:
    targets: list[str] = []
    skip_value = False
    for token in tokens:
        stripped = _strip_quotes(token)
        if not stripped:
            continue
        if skip_value:
            targets.append(stripped)
            skip_value = False
            continue
        if stripped.lower() in {"-path", "-literalpath", "-filepath"}:
            skip_value = True
            continue
        if stripped.startswith("-") and len(stripped) > 1:
            continue
        if command in {"rmdir", "rd", "del", "erase"} and stripped.lower() in _CMD_SWITCHES:
            continue
        if stripped in {">", ">>", "<", "2>", "2>&1", "&>"}:
            continue
        targets.append(stripped)
    return targets


def _strip_quotes(token: str) -> str:
    token = token.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        return token[1:-1]
    return token


def _classify_target(
    token: str,
    workspace: Path,
) -> tuple[bool, bool, bool]:
    """Return ``(catastrophic, unresolvable, outside_workspace)``."""
    target = _strip_quotes(token).strip()
    if not target:
        return False, True, False
    if target.startswith("~"):
        # Do not trust the shell/CLI to expand this relative to the workspace.
        return False, True, False

    normalized = target.replace("\\", "/")
    if os.name == "nt":
        msys = _MSYS_DRIVE_RE.match(target)
        if msys and _msys_drive_exists(msys.group(1)):
            drive = msys.group(1).upper()
            remainder = msys.group(2)
            normalized = f"{drive}:/{remainder}" if remainder else f"{drive}:/"
        else:
            bare_drive = re.match(r"^/([A-Za-z])$", target)
            if bare_drive and _msys_drive_exists(bare_drive.group(1)):
                normalized = f"{bare_drive.group(1).upper()}:/"

    if any(char in normalized for char in _WILDCARD_CHARS):
        prefix = _wildcard_prefix(normalized)
        if prefix in {"", ".", "./", ".\\"}:
            return False, True, False
        return _classify_target(prefix, workspace)

    if _PARENT_SEGMENT_RE.search(target):
        return False, True, False

    if _DRIVE_ROOT_RE.match(normalized) or _DRIVE_RELATIVE_RE.match(
        normalized,
    ) or _UNC_ROOT_RE.match(normalized):
        return True, False, False

    lowered = normalized.lower().rstrip("/")
    if lowered in _SYSTEM_ROOTS or any(
        lowered.startswith(root + "/") for root in _SYSTEM_ROOTS
    ):
        return True, False, False

    if _TEMP_VAR_RE.match(target) and _temp_subpath_is_constant(target):
        return False, False, False

    if _UNRESOLVABLE_RE.search(target):
        return False, True, False

    path = Path(normalized if os.name == "nt" else target)
    if not path.is_absolute():
        path = workspace / path
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):
        return False, True, False
    inside = resolved == workspace or workspace in resolved.parents
    if os.name != "nt" and re.match(r"^[A-Za-z]:[\\/]", target):
        # A Windows absolute path cannot be proven inside a POSIX workspace.
        inside = False
    return False, False, not inside


def _msys_drive_exists(letter: str) -> bool:
    """Whether ``/<letter>/...`` is a Git-Bash drive mount, not ``/tmp`` etc."""
    return os.path.isdir(f"{letter.upper()}:\\")


def _wildcard_prefix(target: str) -> str:
    parts = re.split(r"[\\/]+", target)
    static: list[str] = []
    for part in parts:
        if any(char in part for char in _WILDCARD_CHARS):
            break
        static.append(part)
    return "/".join(static)


def _temp_subpath_is_constant(target: str) -> bool:
    stripped = target.lower()
    match = _TEMP_VAR_RE.match(stripped)
    if not match:
        return False
    remainder = stripped[match.end():].lstrip("\\/")
    if not remainder:
        return False
    if _PARENT_SEGMENT_RE.search(remainder):
        return False
    return not any(char in remainder for char in _WILDCARD_CHARS)


def _first_argument(args: str) -> tuple[str, bool]:
    match = re.search(r"""\s*(['"])(.*?)\1""", args, re.S)
    if match:
        return match.group(2), True
    bare = args.split(",", 1)[0].strip()
    if not bare or bare.startswith(("_", "[")):
        return "", False
    return bare, False


def _find_targets(rest: str) -> list[str]:
    tokens = [token for token in _tokenize(rest) if not token.startswith("-")]
    return tokens[:1] or ["."]


def _is_git_clean(rest: str) -> bool:
    lowered = rest.lower()
    if "clean" not in lowered:
        return False
    if "-n" in lowered or "--dry-run" in lowered:
        return False
    return bool(re.search(r"(?i)(?:^|\s)-(?:[a-z]*f[a-z]*|d|x|X)\b", rest))


def _git_clean_targets(rest: str) -> list[str]:
    match = re.search(r"""(?i)(?:^|\s)-C\s+("[^"]+"|'[^']+'|\S+)""", rest)
    if match:
        return [_strip_quotes(match.group(1))]
    return ["."]


def _has_any_flag(rest: str, flags: tuple[str, ...]) -> bool:
    lowered = rest.lower()
    return any(flag in lowered for flag in flags)


def _last_positional_tokens(rest: str, count: int) -> list[str]:
    tokens = [
        _strip_quotes(token)
        for token in _tokenize(rest)
        if not token.startswith("-")
    ]
    return tokens[-count:] if len(tokens) >= count else []


def _body_to_code(body: str) -> str:
    body = body.strip()
    if not body:
        return ""
    if body[0] in {'"', "'"}:
        quote = body[0]
        end = body.rfind(quote)
        if end > 0:
            return body[1:end]
    return body


def _body_to_token(body: str) -> str:
    body = re.sub(r"(?i)^call\s+", "", body.strip())
    if not body:
        return ""
    if body[0] in {'"', "'"}:
        quote = body[0]
        end = body.find(quote, 1)
        inner = body[1:end] if end > 0 else body[1:]
        first = inner.split()[0] if inner.split() else ""
        if first.lower().endswith(SCRIPT_SUFFIXES):
            body = first
        elif inner.lower().endswith(SCRIPT_SUFFIXES):
            body = inner
        else:
            body = first
    else:
        body = body.split()[0]
    return body.strip()


__all__ = [
    "DeleteIntent",
    "GENERATED_SCRIPT_SUFFIXES",
    "MAX_SCRIPT_BYTES",
    "SCRIPT_SUFFIXES",
    "active_code_page_encoding",
    "check_generated_script",
    "check_script_invocation",
    "detect_script_payload",
    "is_script_path",
    "prepare_script_text",
    "read_script_text",
    "scan_script_text",
]
