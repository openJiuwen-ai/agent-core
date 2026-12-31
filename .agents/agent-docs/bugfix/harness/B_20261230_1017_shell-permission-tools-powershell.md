---
id: B_20261230_1017_shell-permission-tools-powershell
title: skill_permissions.json 的 shell 工具整工具 allow 黑名单漏掉 powershell
type: B
author: Hu Keping
author_email: hukeping@huawei.com
modules:
- openjiuwen/harness/security
files:
- openjiuwen/harness/security/skill_authorization/schema.py
- tests/unit_tests/harness/security/test_skill_permission_schema.py
designs: []
design_note: 修正 skill 授权 schema 的校验名单，不改授权流程、审批卡协议或合成语义，无独立设计。
---

# skill_permissions.json 的 shell 工具整工具 allow 黑名单漏掉 powershell

## 现象与影响

`skill_authorization/schema.py` 的 `SHELL_PERMISSION_TOOLS` 是 skill manifest 的
「shell 类工具禁止整工具 allow」校验名单。它是一份字面量副本，与安全仓真源
`agent_shield.tool_permission.toolguard.builtin_rules.SHELL_TOOLS`（经
`harness/security/tool_catalog.py` 再导出）不一致：真源为
`bash / powershell / core.powershell / mcp_exec_command / create_terminal`，
schema 只有 `bash / shell / mcp_exec_command / create_terminal / exec_command`。

于是 skill 的 `skill_permissions.json` 写

```json
{"permissions": {"tools": {"powershell": "allow"}}}
```

可以通过 `validate_skill_permission`：`tools.bash=allow` 被拒，`tools.powershell=allow`
和 `tools.core.powershell=allow` 都被接受。随后
`compose_skill_permissions` 把基线 `ask` 提升成 `allow`，整个 powershell 工具被
skill 放行，绕开「shell 工具只能按 `rules[*].action=allow` 申请命令模式」的约束。

## 关联设计与当前契约

依据当前 spec `specs/harness/S_08_security-engine.md` 的 skill 授权契约与 schema
自身注明的规则「Shell-like tools cannot be granted wholesale by a Skill manifest」。
`approval_rules.py` 已因同一类漏名单问题改为从 `tool_catalog._SHELL_TOOLS` 取真源
（注释：“漏掉 powershell 会让「永久记住 powershell 某条命令」错误地写
tools.powershell=allow 整工具放行”）；schema 这一份是 2026-11-07 从 jiuwenswarm
企业分支收敛时带过来的字面量，其后 `tool_catalog` 改为「真源在 agent_shield、禁止
手工补名单」时未同步它。无独立 D。

## 根因与修复决策

根因：校验名单是本地字面量副本，没跟随真源更新，漂移后漏了两个 PowerShell 工具名。

修复：`SHELL_PERMISSION_TOOLS` 保持原有字面量（兼容 `shell` / `exec_command` 等
产品侧名字），并 **union** `tool_catalog._SHELL_TOOLS`（其内部对 agent_shield 缺失
已有 try/except 降级，不可用时集合并集仍是原字面量，不会变成 fail-open）。没有选择
手工往字面量里补 `powershell`、`core.powershell`：仓库在 `tool_catalog.py` 明确
「禁止在本仓手工补名单」，union 能同时接住以后真源新增的名字；也没有选择让 schema
直接依赖 agent_shield 的模块，避免破坏原注释说明的“通用 schema 不依赖产品 rail”。

## 回归证据与适用范围

- 新增 `tests/unit_tests/harness/security/test_skill_permission_schema.py`：
  - `_SHELL_TOOLS ⊆ SHELL_PERMISSION_TOOLS`（真源覆盖断言）；
  - `bash / powershell / core.powershell / mcp_exec_command / create_terminal` 的
    `tools.<name>=allow` 必须抛 `SkillPermissionValidationError`；
  - `powershell` / `core.powershell` 的 `ask` / `deny` 仍然合法（收紧不受影响）。
- 候选（工作区改动，未提交）：该文件 10 passed；退回修改前的 `schema.py` 时 3 failed
  （真源覆盖断言 + `powershell`、`core.powershell` 两个 allow 用例未被拒）。
- 相关回归：`tests/unit_tests/harness/security/test_approval_rules.py`、
  `test_rail_shell_allowlist.py`、`tests/unit_tests/harness/rails/skills/` 两个
  skill_authorization 用例加新增文件，合计 55 passed。
- 评审跟进（PR 评审意见）：直查真源后可见 `_validate_tools` 用原始键名比对，而
  `normalize_skill_permission` 会对键 `name.strip()`，因此 `{"tools": {" powershell":
  "allow"}}` 能过校验并在归一化后落回同名工具。已改为 `tool_name.strip() in
  SHELL_PERMISSION_TOOLS` 并补 3 个带首尾空白键的拒绝用例（修复前 3 failed，
  修复后全文件 13 passed）；同时把真源覆盖断言改为直接对比 agent_shield 的
  `SHELL_TOOLS`，避免与被 union 的 `tool_catalog._SHELL_TOOLS` 自证（评审 P3）。
- 环境：Windows / Python 3.12（venv-web），`PYTHONPATH` 含本仓与 agent-security 仓；
  pytest `-o addopts="" -o asyncio_mode=auto`。未在 Linux CI 上跑；未验证其他调用方。

## 防错模式与资料同步

模式：`schemas` 里的“禁止名单”不要依赖本地字面量副本，应 union 安全仓真源并加一致性
断言测试。本次未改 spec / AGENTS（S_08 未逐条列出该名单）；无需新增模式文档。

## 遗留与后续

没有发现其它直接受影响的名单（`tool_catalog` 的 `_SHELL_TOOLS` 与
`approval_rules` 已跟随真源）。`skill_authorization` 的其它校验分支本次未改动。
