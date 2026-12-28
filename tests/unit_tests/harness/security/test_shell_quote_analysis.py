# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Quoted shell arguments must keep their original permission semantics."""

import re
from unittest.mock import patch

import pytest

from openjiuwen.harness.security.permission_engine.core import PermissionEngine
from openjiuwen.harness.security.permission_engine.toolguard import tool_policy as policy


@pytest.mark.parametrize("prefix", [
    "sudo -u dev env MODE=test timeout 5 /bin/bash -lc ",
    "nice -n 1 /usr/bin/python3 -B -c",
    "echo ok && node.exe --eval ",
    "echo ok; pwsh -NoProfile -Command ",
    "ssh host ", "docker.exe exec box ", "su user --command ",
    "cmd.exe /c ", "echo ok|ruby -c ", "pythonw.exe -c ",
])
def test_executable_quotes(prefix):
    assert policy._regex_matches_shell_text(re.compile("marker"), prefix + "'marker'")


@pytest.mark.parametrize("prefix", [
    "echo bash -c ", "sudo echo ", "python script.py ", "printf ",
    "ssh ", "docker run ", "echo node -e ", "su user ",
])
def test_ordinary_quotes(prefix):
    assert not policy._regex_matches_shell_text(re.compile("marker"), prefix + "'marker'")


def test_mixed_quotes_and_rule_hits():
    match = policy._regex_matches_shell_text
    text = """printf 'first' 'second'; node -e 'body'; printf "end" """
    assert not match(re.compile("first|second|end"), text)
    assert match(re.compile("body"), text)
    assert match(re.compile("first|node"), text)
    assert match(re.compile("inner"), 'echo "$(printf inner)"')
    assert not match(re.compile("inner"), "echo '$(printf inner)'")
    assert match(re.compile("value"), r"C:\bin\python.exe -c 'value'")


def test_quote_analysis_shared_only_within_one_evaluation():
    text = "printf " + " ".join(f"'entry{i}'" for i in range(800))
    cfg = {
        "tools": {"bash": "allow"},
        "rules": [
            {"id": str(i), "tools": ["bash"], "pattern": f"re:missing{i}", "action": "ask"}
            for i in range(5)
        ],
    }
    with patch.object(policy, "_analyze_shell_quotes", wraps=policy._analyze_shell_quotes) as analyze:
        for count in (1, 2):
            level, _ = policy.evaluate_tiered_policy(cfg, "bash", {"command": text})
            assert level == policy.PermissionLevel.ALLOW
            assert sum(call.args == (text,) for call in analyze.call_args_list) == count


@pytest.mark.asyncio
async def test_long_javascript_heredoc_is_analyzed_once_per_permission_check(tmp_path):
    # Match the reported question length without copying any user script.
    head = "cd . && cat > viewer.js <<'JSEOF'\n(function(){\n  \"use strict\";\n"
    tail = "\n})();\nJSEOF"
    script = '  var label = "example";\n' * 600
    size = 31_552 - len("bash: ")
    command = (head + script + "//").ljust(size - len(tail), "x") + tail
    assert len(command) == size

    rule = {"id": "script_write", "tools": ["bash"], "pattern": r"re:\bcat\s+>", "action": "ask"}
    config = {"enabled": True, "tools": {"bash": "allow"}, "rules": [rule]}
    engine = PermissionEngine(config=config, workspace_root=tmp_path)
    with patch.object(policy, "_analyze_shell_quotes", wraps=policy._analyze_shell_quotes) as analyze:
        first = await engine.check_permission("bash", {"command": command})
        assert first.permission == policy.PermissionLevel.ASK
        assert sum(call.args == (command,) for call in analyze.call_args_list) == 1

        # A policy change while awaiting approval must take effect on recheck.
        engine.update_config({**config, "rules": [{**rule, "action": "deny"}]})
        second = await engine.check_permission("bash", {"command": command})
        assert second.permission == policy.PermissionLevel.DENY
        assert "script_write" in second.matched_rule
        assert sum(call.args == (command,) for call in analyze.call_args_list) == 2
