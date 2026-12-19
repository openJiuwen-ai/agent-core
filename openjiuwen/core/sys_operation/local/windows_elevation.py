# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Observe an explicit Windows RunAs launch, never request elevation on access errors."""
from __future__ import annotations

import re


# Accept only one literal cmdlet invocation. In particular, do not wrap arbitrary
# programs, expressions, assignments, redirections, or user-defined pipelines.
_LITERAL = re.compile(r"""'(?:[^'\r\n]|'')*'|"[^"$\x60\r\n]*"|[a-zA-Z0-9_./:\\-]+""")
_PROJECTION = re.compile(r"\|\s*Select-Object\s+-ExpandProperty\s+ExitCode\s*$", re.I)


def _literal_value(token: str) -> str:
    if token.startswith("'"):
        return token[1:-1].replace("''", "'")
    if token.startswith('"'):
        return token[1:-1]
    return token


def observed_launch(command: str) -> str | None:
    """Add completion reporting to a standalone, explicitly elevated Start-Process."""
    command = command.strip()
    if not command.lower().startswith("start-process "):
        return None
    if re.search(r"[\r\n\x00\u2018-\u201f]", command):
        return None
    launch = _PROJECTION.sub("", command).rstrip()
    tokens = []
    end = 0
    for token in _LITERAL.finditer(launch):
        if token.start() != end and not launch[end:token.start()].isspace():
            return None
        if end and token.start() == end:
            return None
        tokens.append(token.group())
        end = token.end()
    if end != len(launch) or not tokens:
        return None

    flags = set()
    arguments = {}
    index = 1
    while index < len(tokens):
        name = tokens[index].lower()
        index += 1
        if name in {"-wait", "-passthru"}:
            if name in flags:
                return None
            flags.add(name)
            continue
        if index == 2 and not name.startswith("-"):
            name = "-filepath"
            index -= 1
        if name not in {"-filepath", "-argumentlist", "-verb"} or name in arguments:
            return None
        if index >= len(tokens) or tokens[index].startswith("-"):
            return None
        arguments[name] = _literal_value(tokens[index])
        index += 1

    program = arguments.get("-filepath", "")
    if not program.strip() or arguments.get("-verb", "").lower() != "runas":
        return None
    # Bind only the two approved literals. PowerShell single-quoted strings
    # escape apostrophes by doubling them and never interpolate expressions.
    args = arguments.get("-argumentlist", "")
    return _OBSERVE % (program.replace("'", "''"), args.replace("'", "''"))


# Start-Process can discard the native error inside InvalidOperationException.
# Use the same Windows consent UI once, but retain the Win32Exception on failure.
_OBSERVE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$info = [System.Diagnostics.ProcessStartInfo]::new('%s', '%s')
# Resolve bare names as PowerShell applications before using the shell verb.
if ($info.FileName -notmatch '[/\\:]') {
    $types = [System.Management.Automation.CommandTypes]'Application,ExternalScript'
    $target = $ExecutionContext.InvokeCommand.GetCommand($info.FileName, $types)
    if ($null -ne $target) { $info.FileName = $target.Path }
}
$info.UseShellExecute = $true
$info.Verb = 'RunAs'
$info.WorkingDirectory = $PWD.ProviderPath
try {
    $child = [System.Diagnostics.Process]::Start($info)
} catch {
    $failure = $_.Exception
    $native = $failure
    while ($null -ne $native -and $native -isnot [System.ComponentModel.Win32Exception]) {
        $native = $native.InnerException
    }
    @{stage='launch'; code=$native.NativeErrorCode; message=$failure.Message} | ConvertTo-Json -Compress
    exit 0
}
if ($null -eq $child) {
    @{stage='child'; code=$null} | ConvertTo-Json -Compress
    exit 0
}
try {
    $child.WaitForExit()
    @{stage='child'; code=$child.ExitCode} | ConvertTo-Json -Compress
} finally {
    $child.Dispose()
}
"""
