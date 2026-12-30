# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""批量删除计数估算器（Pipeline D，删除数量防护）。

在 shell 类工具执行前，对命令里的删除目标做静态解析 + 文件系统递归计数，
用于把「一次调用删除大量文件」抬升为 ASK。

计数语义（对齐设计文档 §4.2）：

- 普通文件 / 符号链接 / 目录连接点（junction）：计 1（不追踪指向，指向目录也按 1 计）。
  唯一例外是操作数带尾部分隔符（``rm -rf link/``）：POSIX 与 PowerShell 此时强制
  按目录解析并跟随链接，实际删除目标目录的内容，因此对目标目录递归计数。
- 目录：不统计目录节点自身，递归统计其内部的「文件 + 链接 + 子目录内容」。
- 空目录：计 0。
- 同一调用内多条删除命令（``rm a && rm -rf b``、``Remove-Item a; Remove-Item b``）
  的计数累加，并按绝对路径去重。路径只做规范化和拼接，不调用 ``resolve()``：
  解析会把链接替换成目标，导致链接身份丢失、目标目录被展开计数。
"""

from __future__ import annotations

import glob as _glob
import os
import re
import shlex
import stat as _stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from openjiuwen.harness.security.permission_engine.toolguard.command_canonicalize import (
    canonicalize_shell_command_for_permission,
)
from openjiuwen.harness.security.permission_engine.toolguard.shell_ast import (
    parse_shell_for_permission,
)

# 删除命令按 shell 归类。
_BASH_DELETE_CMDS = frozenset({"rm", "unlink"})
_CMD_DELETE_CMDS = frozenset({"del", "erase", "rd", "rmdir"})
_PS_DELETE_CMDS = frozenset({"remove-item", "ri", "rm", "del", "erase", "rd", "rmdir"})

# 改变后续命令工作目录的命令。``cd a && rm x`` 的 x 必须按 a 解析。
_BASH_CD_CMDS = frozenset({"cd"})
_CMD_CD_CMDS = frozenset({"cd", "chdir"})
_PS_CD_CMDS = frozenset({"cd", "chdir", "set-location", "sl"})

# 候选工作目录上限。超过后不再接受新的 cd 结果，只按已知目录计数，避免扫描失控。
_MAX_CWD_CANDIDATES = 8

# ReFS/NTFS 的目录连接点（junction）不一定是 S_ISLNK，必须看 reparse 属性。
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

# 递归 / 强制标志只影响语义，不影响目标抽取；这里保留用于注释说明，不参与过滤。
_RECURSIVE_FLAGS = frozenset({"-r", "-r", "-rf", "-fr", "-R", "--recursive", "-recurse", "/s"})

# 拆分链式命令：`;`、`&&`、`||`、`|`、代码块起始的 `{`、以及幂等断开用的换行。
# 管道右侧同样是真实执行的命令，不切分会漏掉其中的删除目标。
# 只在引号外和注释外切分（见 _mask_quoted_and_comments），输出文字里的
# ``{ Remove-Item $x }`` 不是代码块里的删除。
# 代码块（``if(...){ ... }``、``foreach(...){ ... }``）里的命令紧跟在 ``{`` 后面，
# 在这里断开才能让它落在命令段首。只断开前面是行首、空白或 ``)`` 等分隔位置的 ``{``，
# ``${var}`` 和路径里的 ``{`` 前面是其他字符，不会被切开。
_SEGMENT_SPLIT_RE = re.compile(r"(?:\r?\n|&&|\|\||;|\||(?:^|(?<=[\s)};&|]))\{)")

# 未展开变量外壳（例如 ``$x`` / ``${x}`` / ``%VAR%``）和命令替换 ``$(...)``。
_UNEXPANDED_VAR_RE = re.compile(r"\$(\w+|\{[^}]+\}|\()|%\w+%")

# ``'a','b'`` / ``"a","b"``：引号之间的逗号才是 PowerShell 列表分隔，引号内逗号不是。
_QUOTED_LIST_GAP_RE = re.compile(r"""['"]\s*,\s*['"]""")


def _basename_lower(cmd: str) -> str:
    base = Path(cmd.replace("\\", "/")).name.lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _delete_cmds_for(shell_type: str) -> frozenset[str]:
    st = (shell_type or "auto").strip().lower()
    if st in {"cmd", "dos"}:
        return _CMD_DELETE_CMDS
    if st in {"powershell", "pwsh", "ps"}:
        return _PS_DELETE_CMDS
    return _BASH_DELETE_CMDS | _CMD_DELETE_CMDS | _PS_DELETE_CMDS


def _cd_cmds_for(shell_type: str) -> frozenset[str]:
    st = (shell_type or "auto").strip().lower()
    if st in {"cmd", "dos"}:
        return _CMD_CD_CMDS
    if st in {"powershell", "pwsh", "ps"}:
        return _PS_CD_CMDS
    return _BASH_CD_CMDS | _CMD_CD_CMDS | _PS_CD_CMDS


def _mask_quoted_and_comments(text: str, escapes: str) -> str:
    """把引号内和注释里的字符换成空格，长度不变。

    ``Write-Output 'x { Remove-Item $p }'`` 只输出文字，引号里的花括号不是代码块，
    注释里的命令也不会执行。回退切分只应看这些内容之外的分隔符。

    Args:
        escapes: 双引号内用来转义引号的字符。bash 用反斜杠，PowerShell 用反引号。
    """
    chars = list(text)
    quote = ""
    # 非空表示在注释里：行注释到换行为止，块注释（``<# ... #>``）到 ``#>`` 为止。
    commented = ""
    escaped = False
    previous = " "
    for index, char in enumerate(text):
        if commented:
            # 结束行注释的换行要保留：它是注释下一行命令的分隔符。
            # 块注释在 ``#>`` 处结束。
            if commented == "\n" and char == "\n":
                commented = ""
            elif commented == "#>" and char == ">" and previous == "#":
                commented = ""
            else:
                chars[index] = " "
            previous = char
            continue
        if escaped:
            # 被转义的字符只是字符串内容，不能当作字符串的结束。
            escaped = False
        elif quote == '"' and char in escapes and index + 1 < len(text):
            escaped = True
        elif quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#" and previous.isspace():
            commented = "\n"
        elif char == "#" and previous == "<":
            commented = "#>"
        else:
            previous = char
            continue
        chars[index] = " "
        previous = char
    return "".join(chars)


def _segments(command: str, shell_type: str = "") -> list[str]:
    """把复合命令拆成独立命令段，优先树 sitter，退化为分隔符启发式。

    启发式切分不看引号内和注释里的分隔符。
    """
    text = canonicalize_shell_command_for_permission((command or "").strip())
    if not text:
        return []
    parsed = parse_shell_for_permission(text)
    subs = [sc.text.strip() for sc in (parsed.subcommands or ()) if sc.text and sc.text.strip()]
    if len(subs) >= 2:
        return subs
    # 判断不了 shell 时按 PowerShell 处理：PowerShell 路径里反斜杠很常见，
    # 把反斜杠当成转义会漏掉后面的引号；这条回退路径主要处理的也是 PowerShell 命令。
    escapes = "\\" if (shell_type or "").strip().lower() in {"bash", "sh"} else "`"
    masked = _mask_quoted_and_comments(text, escapes)
    heuristic = []
    start = 0
    for separator in _SEGMENT_SPLIT_RE.finditer(masked):
        end = separator.start()
        heuristic.append(text[start:end].strip())
        start = separator.end()
    heuristic.append(text[start:].strip())
    # 命令开头、结尾等位置的分隔符会产生空段，去掉。
    heuristic = list(filter(None, heuristic))
    if len(heuristic) >= 2:
        return heuristic
    if subs:
        return subs
    return [text]


def _split_tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment.strip(), posix=False)
    except ValueError:
        return segment.strip().split()


def _is_flag(token: str, *, shell_type: str = "") -> bool:
    """``-r`` / ``--force`` 始终是旗标。

    ``/f``、``/s``、``/q`` 这种单词开关只在 cmd.exe 下丢弃。``/tmp``、``/etc``、
    ``/opt``、``/data`` 是单层 POSIX 路径，不能用同一条正则静默吞掉。
    """
    t = token.strip().strip('"').strip("'")
    if not t:
        return True
    if t.startswith("-"):
        return True
    if (shell_type or "").strip().lower() in {"cmd", "dos"} and re.match(
        r"^/[A-Za-z][A-Za-z0-9]*$", t
    ):
        return True
    return False


def _peel_shlex_comma(token: str) -> str:
    """去掉 ``shlex(posix=False)`` 粘在下一参数上的前导逗号（``,'b'``）。"""
    raw = token.strip()
    while raw.startswith(","):
        nxt = raw[1:].lstrip()
        if not nxt:
            return ""
        if (
            nxt[0] in "\"'"
            or re.match(r"^[A-Za-z]:[\\/]", nxt)
            or nxt.startswith(("\\\\", "./", "../", "/", "\\"))
        ):
            raw = nxt
            continue
        break
    return raw


def _split_unquoted_commas(token: str) -> list[str]:
    """按引号外的逗号拆分；引号内逗号保留（``'foo,bar.txt'`` 仍是一个路径）。"""
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    while i < len(token):
        ch = token[i]
        if quote:
            if quote == "'" and token.startswith("''", i):
                buf.append("'")
                i += 2
                continue
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ",":
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def split_shell_operands(token: str, *, shell_type: str, cmd0: str) -> list[str]:
    """把一个 shell 词展开成删除/路径操作数。

    PowerShell 的 ``Remove-Item a,b`` 和 ``'a','b'`` 是多个目标。``shlex(posix=False)``
    会把逗号粘到后一个带引号参数上（``,'b'``），这里先剥掉再按引号外逗号拆开。
    bash 的普通 ``rm`` 不把文件名里的逗号当成分隔符。
    """
    if _is_flag(token, shell_type=shell_type):
        return []
    peeled = _peel_shlex_comma(token)
    if not peeled or _is_flag(peeled, shell_type=shell_type):
        return []
    st = (shell_type or "auto").strip().lower()
    split = (
        st in {"powershell", "pwsh", "ps"}
        or cmd0 in {"remove-item", "ri"}
        or bool(_QUOTED_LIST_GAP_RE.search(peeled))
    )
    if split and "," in peeled:
        return [
            part for part in _split_unquoted_commas(peeled)
            if part and not _is_flag(part, shell_type=shell_type)
        ]
    return [peeled]


def _absolute_path(raw: str, base: Path, *, expand: bool = True) -> Path:
    """把操作数拼成绝对路径。只做规范化，不解析链接（``resolve()`` 会跟随链接）。"""
    # 单引号里不展开变量和 ``~``：``'$HOME'``、``'~'`` 是字面文件名，expand=False 时原样使用。
    expanded = os.path.expandvars(os.path.expanduser(raw)) if expand else raw
    p = Path(expanded)
    candidate = p if p.is_absolute() else base / p
    return Path(os.path.normpath(os.path.abspath(str(candidate))))


def _is_link_like(path: str | os.PathLike[str], info: os.stat_result | None = None) -> bool:
    """符号链接 / 目录连接点判定。不跟随目标；悬空链接也返回 True。"""
    try:
        info = info if info is not None else os.lstat(path)
    except OSError:
        return False
    if _stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _is_single_quoted(token: str) -> bool:
    """操作数是否是整段单引号字符串。

    单引号内两种 shell 都不做展开，``'$R59QXYG'``（回收站文件名）是字面路径。
    中间还夹着引号的是拼接串，不能整体当作字面量。
    """
    text = token.strip()
    if len(text) < 2 or not (text.startswith("'") and text.endswith("'")):
        return False
    return "'" not in text[1:-1] and '"' not in text[1:-1]


def _is_unexpanded_variable(token: str) -> bool:
    """操作数里是否有运行时才展开的内容。"""
    text = token.strip()
    if _is_single_quoted(text):
        return False
    return bool(_UNEXPANDED_VAR_RE.search(text.strip('"').strip("'")))


def _expand_target(raw: str, base: Path) -> list[Path]:
    """展开操作数：绝对/相对路径 + glob。返回实际存在的候选绝对路径。

    叶子路径一般保持原样（链接就是链接），不做 ``resolve()``：删除链接只删链接
    本体，把链接替换成目标会让计数对象和审批列表都变成另一个路径。带尾部分隔符
    的链接是例外，见下方分支注释。
    """
    unexpanded = _is_unexpanded_variable(raw)
    literal = _is_single_quoted(raw)
    raw = raw.strip().strip('"').strip("'")
    if not raw or unexpanded:
        return []
    # 尾部分隔符会被 _absolute_path 的 normpath 抹掉，先记下语义：POSIX rm 与
    # PowerShell Remove-Item 对 ``link/`` 强制按目录解析并跟随链接，删除的是
    # 目标目录的内容，不能与 ``rm -rf link``（只删链接本体）同路径同计数。
    trailing_sep = raw.endswith(("/", "\\"))
    expanded = raw if literal else os.path.expandvars(os.path.expanduser(raw))
    has_glob = any(c in expanded for c in ("*", "?", "["))
    try:
        candidate = _absolute_path(expanded, base, expand=not literal)
    except (OSError, ValueError):
        return []

    if not has_glob:
        # ``lstat`` 能捕捉到悬空链接，``exists`` 不能。
        try:
            info = os.lstat(candidate)
        except OSError:
            return []
        if trailing_sep and _is_link_like(candidate, info):
            # 计数对象换成链接的目标目录：_entry_cost 对目录递归计内容数，
            # 与实际删除范围一致；否则只计 1 会让达阈值的批量删除静默放行。
            try:
                return [Path(os.path.realpath(candidate))]
            except OSError:
                return [candidate]
        return [candidate]

    # glob 特殊字符（* ? [）在 Windows 文件名中非法，出现即视为通配意图；
    # 直接以候选为 pattern 展开（不 escape/replace，避免破坏通配符）。
    try:
        matches = _glob.glob(str(candidate), recursive=True)
    except Exception:  # noqa: BLE001 - 任何 glob 异常都不应抬升误判
        return []
    out: list[Path] = []
    for m in matches:
        try:
            out.append(Path(os.path.normpath(os.path.abspath(m))))
        except (OSError, ValueError):
            continue
    return out


def _entry_cost(path: Path) -> int:
    """递归计数：文件/链接 = 1，目录不自身计，递归内部文件 + 链接 + 子目录。"""
    try:
        info = os.lstat(path)
    except OSError:
        return 0
    # 链接/连接点删的是本体，目标目录内容不会被删除，因此只计 1 且不展开。
    if _is_link_like(path, info):
        return 1
    if _stat.S_ISREG(info.st_mode):
        return 1
    if not _stat.S_ISDIR(info.st_mode):
        return 0
    cost = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    child_info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if _is_link_like(entry.path, child_info) or _stat.S_ISREG(child_info.st_mode):
                    cost += 1
                elif _stat.S_ISDIR(child_info.st_mode):
                    cost += _entry_cost(Path(entry.path))
                # 其它（套接字/FIFO/设备）不计
    except OSError:
        # 目录读了一部分就算已知部分，不要把已经数到的结果清零。
        return cost
    return cost


def _extend_cwds(
    cwds: set[Path],
    tokens: list[str],
    shell_type: str,
    cd_cmds: frozenset[str],
) -> None:
    """``cd <目录>`` 后把新目录加入候选集合。

    无法判断 ``cd`` 实际成功与否（``&&`` 失败即中止，``;``/``||`` 则会继续），
    因此只做并集，保留旧目录。这样只会多算，不会漏算删除目标。
    """
    cmd0 = _basename_lower(tokens[0].strip('"').strip("'"))
    if cmd0 not in cd_cmds:
        return
    operands = [tok for tok in tokens[1:] if not _is_flag(tok, shell_type=shell_type)]
    if len(operands) != 1:
        return
    raw = operands[0].strip().strip('"').strip("'")
    if not raw or _is_unexpanded_variable(operands[0]):
        return
    # 单引号里的 ``$`` 和 ``~`` 是字面字符，不展开。
    expand = not _is_single_quoted(operands[0])
    for cwd in list(cwds):
        if len(cwds) >= _MAX_CWD_CANDIDATES:
            return
        try:
            target = _absolute_path(raw, cwd, expand=expand)
        except (OSError, ValueError):
            continue
        if target.is_dir():
            cwds.add(target)


def _delete_operands(tokens: list[str], shell_type: str, cmd0: str) -> list[str]:
    """删除命令的路径操作数。

    代码块的首尾花括号会落进命令段，例如 ``if($x){ Remove-Item $x }`` 的最后一段带着 ``}``。
    花括号不是路径，不计入操作数；否则块内不带路径的删除会因为有了一个“操作数”，
    被当作目标明确而放行。
    """
    operands: list[str] = []
    for token in tokens:
        for operand in split_shell_operands(token, shell_type=shell_type, cmd0=cmd0):
            if operand.strip("{}"):
                operands.append(operand)
    return operands


def count_deletion_targets(
    command: str,
    shell_type: str,
    workdir: str | Path | None,
) -> tuple[int, list[str]]:
    """估算一次 shell 调用删除的文件/符号链接数。

    Returns:
        ``(count, hit_paths)``：``count`` 为去重后的累计删除计数；``hit_paths``
        为命中的顶层目标绝对路径（供审批展示）。删除目标无法静态确定时也返回
        ``(0, [])``，调用方须用 :func:`unresolved_delete_targets` 把它与未达阈值区分开。
    """
    if not command or not isinstance(command, str):
        return 0, []
    try:
        base = Path(workdir).resolve() if workdir else Path.cwd().resolve()
    except (OSError, ValueError):
        base = Path.cwd().resolve()

    delete_cmds = _delete_cmds_for(shell_type)
    cd_cmds = _cd_cmds_for(shell_type)
    seen: set[str] = set()
    hit_paths: list[str] = []
    # 每个命令段可能在不同目录下执行（``cd a && rm x``），按候选目录逐个展开；
    # 同一绝对路径只计一次，所以并集不会重复计数。
    cwds: set[Path] = {base}

    for segment in _segments(command, shell_type):
        tokens = _split_tokens(segment)
        if not tokens:
            continue
        cmd0 = _basename_lower(tokens[0].strip('"').strip("'"))
        if cmd0 in cd_cmds:
            _extend_cwds(cwds, tokens, shell_type, cd_cmds)
            continue
        if cmd0 not in delete_cmds:
            continue
        operands = _delete_operands(tokens[1:], shell_type, cmd0)
        for tok in operands:
            for cwd in sorted(cwds, key=str):
                for candidate in _expand_target(tok, cwd):
                    key = os.path.normcase(os.path.normpath(str(candidate)))
                    if key in seen:
                        continue
                    seen.add(key)
                    hit_paths.append(str(candidate))

    count = 0
    for key in hit_paths:
        try:
            count += _entry_cost(Path(key))
        except (OSError, ValueError):
            continue
    return count, hit_paths


def unresolved_delete_targets(command: str, shell_type: str) -> bool:
    """命令中有删除语句的目标无法静态确定，实际删除数量未知。

    目标是变量或命令替换，或者 PowerShell 删除命令不带路径参数、从管道读取目标时，
    :func:`count_deletion_targets` 计为 0，这个 0 不代表删除数量低于阈值。
    """
    if not command or not isinstance(command, str):
        return False
    delete_cmds = _delete_cmds_for(shell_type)
    powershell = (shell_type or "").strip().lower() in {"powershell", "pwsh", "ps"}
    for segment in _segments(command, shell_type):
        tokens = _split_tokens(segment)
        if not tokens:
            continue
        cmd0 = _basename_lower(tokens[0].strip('"').strip("'"))
        if cmd0 not in delete_cmds:
            continue
        # 操作数是变量时删除数量未知。PowerShell 的删除命令还可以不带路径参数、
        # 从管道读取目标；bash 的 rm 不带路径时不会删除任何文件，不按未知处理。
        operands = _delete_operands(tokens[1:], shell_type, cmd0)
        variable = any(_is_unexpanded_variable(operand) for operand in operands)
        pipeline_input = not operands and (powershell or cmd0 in {"remove-item", "ri"})
        if variable or pipeline_input:
            return True
    return False


__all__ = ["count_deletion_targets", "unresolved_delete_targets", "_entry_cost"]


def _iter_flags_for_tests() -> Iterable[Any]:
    """测试辅助：暴露内部常量供单测断言覆盖。"""
    return (_BASH_DELETE_CMDS, _CMD_DELETE_CMDS, _PS_DELETE_CMDS)