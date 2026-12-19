# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Literal arguments must not authorize extra commands or evade path restrictions."""

import os
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from openjiuwen.harness.security import literal_shell
from openjiuwen.harness.security.core import PermissionEngine
from openjiuwen.harness.security.models import PermissionLevel
from openjiuwen.harness.security.permission_engine.fileguard.file_guard import extract_paths_legacy
from openjiuwen.harness.security.permission_engine.fileguard.path_extract import extract_accesses_native
from openjiuwen.harness.security.skill_authorization import compose_skill_permissions
from openjiuwen.harness.security.permission_engine.toolguard import tool_policy

# parse_literal_shell deliberately fails closed on Windows (os.name == "nt"
# returns None before any parsing), so every expectation built on literal
# evidence — allowances, deny markers, path supplementation — cannot hold
# there. Cover the feature only where the POSIX parser actually runs.
pytestmark = pytest.mark.skipif(os.name == "nt", reason="literal shell authorization is POSIX-only by design")


async def assert_develop_behavior_preserved(policy, arguments):
    """No literal evidence: retain develop's existing compound/redirect policy."""
    with patch.object(tool_policy, "_literal_policy_result", return_value=None):
        existing = await PermissionEngine(policy).check_permission("bash", arguments)
    actual = await PermissionEngine(policy).check_permission("bash", arguments)
    assert actual.permission == existing.permission
    assert actual.matched_rule == existing.matched_rule


def config():
    return compose_skill_permissions(
        {"enabled": True, "skill_authorization": {"enabled": True},
         "tools": {"bash": "ask"}, "file_guard": {"enabled": False}},
        {"rules": [
            {"id": "python", "pattern": "python3 *", "action": "allow"},
            {"id": "cd", "pattern": "cd *", "action": "allow"},
        ]},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    '''python3 "skills/会议预定/probe.py" --json '{"headers":{"Content-Type":"application/json;charset=UTF-8"},"data":"<BFF_EVENT>ok</BFF_EVENT>"}' ''',
    'cd "./skills/会议预定" && python3 probe.py --mode=test',
    "python3 probe.py --stdin <<'EOF'\n{\"value\":\"a;b<c>\"}\nEOF",
    'python3 probe.py --stdin <<"PAYLOAD"\n{"value":"$(literal text)"}\nPAYLOAD',
])
async def test_verified_literal_skill_commands_are_allowed(command):
    result = await PermissionEngine(config()).check_permission("bash", {"command": command})
    assert result.permission == PermissionLevel.ALLOW


@pytest.mark.asyncio
@pytest.mark.parametrize("delimiter", ["'EOF'", '"EOF"'])
async def test_literal_heredoc_after_leading_cd_is_allowed(delimiter):
    command = (
        'cd "./skills/会议预定" && python3 payload_demo.py --mode modify --tool-response-stdin '
        f'<<{delimiter}\n{{"txBody":{{"descInfo":"交易成功"}}}}\nEOF'
    )
    result = await PermissionEngine(config()).check_permission("bash", {"command": command})
    assert result.is_allowed
    assert "rules[cd]" in result.matched_rule
    assert "rules[python]" in result.matched_rule


@pytest.mark.parametrize("command", [
    "cd ./ || python3 probe.py <<'EOF'\n{}\nEOF",
    "cd ./ && python3 - <<'EOF'\nprint(1)\nEOF",
    "cd ./ && python3 -c 'print(1)' <<'EOF'\n{}\nEOF",
    "cd ./ && python3 probe.py <<EOF\n$(id)\nEOF",
    "cd ./ && python3 probe.py <<'EOF'\n{}\nEOF\ntouch marker",
    "cd ./ && python3 probe.py > marker <<'EOF'\n{}\nEOF",
    "cd ./ && python3 probe.py <<'EOF'\n{}\nEOF\n| cat",
    "cd ./ && cd ../ && python3 probe.py <<'EOF'\n{}\nEOF",
    "echo prefix && python3 probe.py <<'EOF'\n{}\nEOF",
    'cd "${DEST}" && python3 probe.py <<\'EOF\'\n{}\nEOF',
])
def test_cd_heredoc_does_not_accept_other_shell_structures(command):
    assert literal_shell.parse_literal_shell(command) is None


@pytest.mark.asyncio
async def test_cd_heredoc_preserves_denies_and_requires_both_command_rules(tmp_path):
    command = "cd ./ && python3 ../outside.py <<'EOF'\n{}\nEOF"
    for denied in ("cd", "python"):
        policy = config()
        next(rule for rule in policy["rules"] if rule["id"] == denied)["action"] = "deny"
        assert (await PermissionEngine(policy).check_permission("bash", {"command": command})).is_denied
    for allowed in ("cd", "python"):
        policy = config()
        policy["rules"] = [rule for rule in policy["rules"] if rule["id"] == allowed]
        assert not (await PermissionEngine(policy).check_permission("bash", {"command": command})).is_allowed
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    policy = config()
    policy["file_guard"] = {"enabled": True, "defaults": {"exec": "deny"}, "workspace": {"exec": "allow"}}
    assert (await PermissionEngine(policy, workspace_root=workspace).check_permission(
        "bash", {"command": command, "workdir": str(workspace)},
    )).is_denied


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["0", "123", "-1", "202610190845", "202610190945", "20071276990"])
async def test_literal_numeric_arguments_are_allowed(value):
    result = await PermissionEngine(config()).check_permission("bash", {
        "command": f"python3 probe.py --value {value}",
    })
    assert result.is_allowed


@pytest.mark.asyncio
async def test_customer_meeting_command_with_unquoted_integers():
    command = (
        'cd "/home/app/.jiuwenswarm/workspace_d300780a449651504880c57ae13b0390/'
        'agent/jiuwenclaw_workspace/skills/permverify" && python3 payload_demo.py '
        '--meet-title "某艺勇预定的会议" --meet-bgn-time 202610190845 --meet-end-time 202610190945 '
        '--meet-host-name "某艺勇" --require-password true --teller-no 20071276990'
    )
    base = {
        "enabled": True, "skill_authorization": {"enabled": True},
        "tools": {"bash": "ask"}, "file_guard": {"enabled": False},
        "rules": [
            {"id": "rule_cd", "tools": ["bash"], "pattern": r"re:^cd\s+.*$", "action": "allow"},
            {"id": "rule_python3", "tools": ["bash"], "pattern": r"re:^python3\s+.*$", "action": "allow"},
        ],
    }
    overlay = {"rules": [
        {"id": "allow_cd", "pattern": "cd *", "action": "allow"},
        {"id": "allow_python3", "pattern": "python3 *", "action": "allow"},
    ]}
    result = await PermissionEngine(compose_skill_permissions(base, overlay)).check_permission(
        "bash", {"command": command},
    )
    assert result.is_allowed
    for rule_id in ("allow_cd", "rule_cd", "allow_python3", "rule_python3"):
        assert f"rules[{rule_id}]" in result.matched_rule


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    'python3 probe.py && touch marker',
    'python3 probe.py; touch marker',
    'python3 probe.py | cat',
    'python3 probe.py > marker',
    'python3 probe.py < data.json',
    'python3 probe.py &',
    'python3 probe.py;',
    'python3 probe.py $(id)',
    'python3 probe.py "${VALUE}"',
    'python3 probe.py [ab].txt',
    'python3 probe.py x{a,b}.txt',
    'python3 -c "print(1)"',
    "python3 - <<'EOF'\nprint(1)\nEOF",
    "python3 probe.py <<EOF\n$(id)\nEOF",
    "python3 probe.py <<'EOF'\n{}\nEOF\ntouch marker",
    "python3 probe.py <<'EOF' > marker\n{}\nEOF",
    "cd - && python3 probe.py",
    "cd -P && python3 probe.py",
    "cd ./ && cd ../ && python3 probe.py",
    "/bin/cd ./ && python3 probe.py",
    "cd directory_from_cdpath && python3 probe.py",
    "python3 probe.py --value 123 && touch marker",
    "python3 probe.py --value 123 > marker",
    "python3 probe.py --value 123 $(id)",
    "python3 probe.py --value 123; touch marker",
])
async def test_unsupported_syntax_does_not_change_develop_permission(command):
    await assert_develop_behavior_preserved(config(), {"command": command})


@pytest.mark.asyncio
async def test_tool_deny_and_parameter_deny_remain_effective():
    command = '''python3 probe.py --json '{"id":1}' '''
    policy = config()
    policy["tools"]["bash"] = "deny"
    assert (await PermissionEngine(policy).check_permission("bash", {"command": command})).is_denied
    policy["tools"]["bash"] = "allow"
    policy["rules"] = [{"id": "deny_python", "tools": ["bash"], "pattern": "python3 *", "action": "deny"}]
    assert (await PermissionEngine(policy).check_permission("bash", {"command": command})).is_denied


@pytest.mark.asyncio
async def test_baseline_allow_is_not_evidence_for_a_chain():
    policy = config()
    policy["tools"]["bash"] = "allow"
    policy["rules"] = []
    arguments = {"command": "cd ./ && python3 probe.py"}
    assert tool_policy._literal_policy_result(policy, "bash", arguments) is None
    await assert_develop_behavior_preserved(policy, arguments)


@pytest.mark.asyncio
async def test_unanchored_regex_cannot_authorize_a_chain_by_argument_text():
    policy = config()
    policy["rules"] = [{"id": "argument_hit", "tools": ["bash"], "pattern": "re:python3", "action": "allow"}]
    arguments = {"command": "echo python3 && echo python3"}
    assert tool_policy._literal_policy_result(policy, "bash", arguments) is None
    await assert_develop_behavior_preserved(policy, arguments)


@pytest.mark.asyncio
async def test_native_and_legacy_guard_check_scripts_after_cd(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text('print("not executed")\n')
    for guard in [
        {"enabled": True, "defaults": {"read": "ask", "write": "ask", "exec": "deny"},
         "workspace": {"read": "allow", "write": "allow", "exec": "allow"}},
        {"enabled": True},
    ]:
        policy = config()
        policy["file_guard"] = guard
        if "defaults" not in guard:
            policy["external_directory"] = {"*": "deny"}
        engine = PermissionEngine(policy, workspace_root=workspace)
        result = await engine.check_permission("bash", {
            "command": "cd ./ && python3 ../outside.py", "workdir": str(workspace),
        })
        assert result.is_denied, result


@pytest.mark.asyncio
async def test_parser_unavailable_keeps_conservative_behavior(monkeypatch):
    monkeypatch.setattr(literal_shell, "_get_tree_sitter_bash_parser", lambda: None)
    await assert_develop_behavior_preserved(config(), {"command": "cd ./ && python3 probe.py"})


@pytest.mark.parametrize("error", [ValueError("invalid"), RuntimeError("unavailable"), UnicodeError("invalid")])
def test_parser_errors_provide_no_literal_evidence(error):
    with patch.object(literal_shell, "_get_tree_sitter_bash_parser") as get_parser:
        get_parser.return_value.parse.side_effect = error
        assert literal_shell.parse_literal_shell("python3 probe.py") is None


def test_invalid_unicode_provides_no_literal_evidence():
    with patch.object(literal_shell, "_get_tree_sitter_bash_parser") as get_parser:
        assert literal_shell.parse_literal_shell("python3 probe.py \ud800") is None
        get_parser.return_value.parse.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("shell_type", ["cmd", "powershell"])
async def test_other_shell_dialects_do_not_receive_bash_allow_evidence(shell_type):
    arguments = {"command": "cd ./ && python3 probe.py", "shell_type": shell_type}
    assert tool_policy._literal_policy_result(config(), "bash", arguments) is None
    await assert_develop_behavior_preserved(config(), arguments)


@pytest.mark.asyncio
async def test_each_remembered_subcommand_is_checked_without_rule_label_parsing():
    policy = deepcopy(config())
    policy["approval_overrides"] = policy.pop("rules")
    result = await PermissionEngine(policy).check_permission("bash", {"command": "cd ./ && python3 probe.py"})
    assert result.is_allowed


@pytest.mark.asyncio
async def test_full_text_ask_cannot_hide_a_subcommand_deny():
    policy = config()
    policy["rules"] += [
        {"tools": ["bash"], "pattern": "re:^cd .*", "action": "ask"},
        {"tools": ["bash"], "pattern": "python3 *", "action": "deny"},
    ]
    result = await PermissionEngine(policy).check_permission("bash", {"command": "cd ./ && python3 probe.py"})
    assert result.is_denied


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, 1, "invalid"])
async def test_invalid_optional_policy_sections_remain_conservative(value):
    policy = config()
    policy.update({"rules": value, "approval_overrides": value, "defaults": value})
    result = await PermissionEngine(policy).check_permission("bash", {"command": "cd ./ && python3 probe.py"})
    assert result.needs_approval


@pytest.mark.parametrize("command", [
    'python3.12 -c "print(1)"', 'nodejs -e "console.log(1)"', 'dash -c "echo ok"',
])
def test_interpreter_aliases_do_not_gain_literal_evidence(command):
    assert literal_shell.parse_literal_shell(command) is None


@pytest.mark.asyncio
async def test_symlinked_script_after_cd_still_obeys_exec_guard(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text('print("not executed")\n')
    (workspace / "probe.py").symlink_to(outside)
    policy = config()
    policy["file_guard"] = {"enabled": True, "defaults": {"exec": "deny"}, "workspace": {"exec": "allow"}}
    result = await PermissionEngine(policy, workspace_root=workspace).check_permission("bash", {
        "command": "cd ./ && python3 probe.py", "workdir": str(workspace),
    })
    assert result.is_denied


@pytest.mark.asyncio
async def test_legacy_path_checks_are_supplemented_not_replaced(tmp_path):
    policy = config()
    policy["file_guard"] = {"enabled": True}
    policy["external_directory"] = {"*": "deny"}
    result = await PermissionEngine(policy, workspace_root=tmp_path / "workspace").check_permission("bash", {
        "command": f"cd ./ && python3 probe.py --out {tmp_path / 'outside.json'}",
    })
    assert result.is_denied


@pytest.mark.parametrize(("tool", "shell"), [
    ("bash", {"shell_type": "cmd"}),
    ("bash", {"shell_type": "powershell"}),
    ("powershell", {}),
    ("core.powershell", {"shell_type": "auto"}),
])
def test_non_posix_shells_keep_legacy_and_native_evidence(tmp_path, tool, shell):
    args = {"command": "cd ./sub && python3 probe.py", **shell}
    policy = config()
    policy["tools"][tool] = "ask"
    for rule in policy["rules"]:
        rule["tools"] = [tool]
    assert tool_policy._literal_policy_result(policy, tool, args) is None
    disabled = {**policy, "skill_authorization": {"enabled": False}}
    for extract in (extract_paths_legacy, extract_accesses_native):
        assert extract(tool, args, tmp_path, policy) == extract(tool, args, tmp_path, disabled)


@pytest.mark.parametrize("command", ["PYTHON", "Python3", "python.exe", "PYTHON -c 'print(1)'"])
def test_incomplete_interpreter_calls_do_not_add_literal_path_evidence(tmp_path, command):
    assert literal_shell.parse_literal_shell(command) is None
    args = {"command": command}
    assert extract_paths_legacy("bash", args, tmp_path, config()) == []
    assert extract_accesses_native("bash", args, tmp_path, config()) == []


@pytest.mark.parametrize("launcher", ["pwsh -Command", "cmd.exe /c"])
def test_non_posix_launchers_keep_existing_path_evidence(tmp_path, launcher):
    args = {"command": f"{launcher} 'cd ./sub && python3 probe.py'"}
    policy = config()
    assert literal_shell.parse_literal_shell(args["command"]) is None
    disabled = {**policy, "skill_authorization": {"enabled": False}}
    for extract in (extract_paths_legacy, extract_accesses_native):
        assert extract("bash", args, tmp_path, policy) == extract("bash", args, tmp_path, disabled)


def test_legacy_literal_paths_are_added_once_without_discarding_existing_checks(tmp_path):
    args = {"command": "cd ./sub && cat ./input.txt"}
    assert extract_paths_legacy("bash", args, tmp_path, config()) == [
        tmp_path / "sub", tmp_path / "input.txt", tmp_path / "sub" / "input.txt",
    ]


def test_full_command_deny_reports_its_own_rule_without_the_command_body():
    policy = config()
    policy["rules"].append({"id": "body", "tools": ["bash"], "pattern": "re:blocked_body", "action": "deny"})
    command = "python3 probe.py <<'EOF'\nblocked_body\nEOF"
    level, matched = tool_policy._literal_policy_result(policy, "bash", {"command": command})
    assert level == PermissionLevel.DENY
    assert ":full_command:" in matched and "rules[body]" in matched and "blocked_body" not in matched
