---
title: Team Permission System — leader-mediated ASK resolution
author: zhanglongmin
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: F_38_team-permission-system
type: F
modules:
- openjiuwen/agent_teams
files: []
designs: null
design_note: 历史设计关联待核实，不等同于没有关联设计
author_email: zhanglongmin@huawei.com
path_date: '2026-06-17'
path_topic: team-permission-system
path_date_note: 原稿 .agents/agent-docs/features/agent_teams/F_38_team-permission-system.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/agent_teams/F_38_team-permission-system.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: eb66a5a00fdbfa4f0d2900aa97f77c028125afde
  migration_sha256: 215333e75156f94af158b2ab915331d0b565872e72bed10fd78cdcfdf6e38cc5
- migration_source: .agents/agent-docs/features/agent_teams/F_38_team-permission-system.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: eb66a5a00fdbfa4f0d2900aa97f77c028125afde
  migration_sha256: 215333e75156f94af158b2ab915331d0b565872e72bed10fd78cdcfdf6e38cc5
migration_source: .agents/agent-docs/features/agent_teams/F_38_team-permission-system.md
migration_revision: f704d9171679e26ad0f4462956efea6c3bc51d86
migration_blob: eb66a5a00fdbfa4f0d2900aa97f77c028125afde
migration_sha256: 215333e75156f94af158b2ab915331d0b565872e72bed10fd78cdcfdf6e38cc5
---

# Team Permission System — leader-mediated ASK resolution

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-06-17 |
| 范围 | `agent_teams/rails/team_permission_rail.py`、`agent_teams/rails/confirm_payload.py`、`agent_teams/security/narrowing.py`、`agent_teams/tools/member_options.py`、`agent_teams/schema/blueprint.py`、`agent_teams/schema/team.py`、`agent_teams/agent/agent_configurator.py`、`agent_teams/agent/spawn_manager.py`、`agent_teams/agent/coordination/handlers/message.py`、`agent_teams/rails/team_context.py`、`agent_teams/rails/elements.py`、`agent_teams/rails/team_tool_rail.py`、`agent_teams/tools/tool_factory.py`、`agent_teams/tools/tool_member.py`、`agent_teams/tools/team.py`、`agent_teams/tools/locales/{cn,en}.py`、`agent_teams/tools/database/{engine,member_dao,message_dao}.py`、`agent_teams/tools/memory_database.py`、`agent_teams/tools/message_manager.py`、`agent_teams/tools/models.py`、`agent_teams/monitor/models.py`、`core/single_agent/interrupt/{handler,response}.py` |
| 测试基线 | `pytest tests/unit_tests/agent_teams/ tests/unit_tests/harness/security/` → 251 passed, 16 skipped |
| Refs | #751 |

## 背景

`TeamToolApprovalRail` 仅覆盖 `approval_required_tools` 列出的工具——leader 为指定工具名
配置"需要审批"后 teammate 才触发中断。对于不在该列表中的工具，如果权限引擎判定 ASK，
teammate 路径没有对应的审批机制：要么走用户前端 HITL（单 agent 路径），要么静默 deny。

团队场景需要更完整的权限覆盖：teammate 的所有工具调用统一经过 `PermissionEngine` 三级
判定（ALLOW / DENY / ASK），ASK 结果经内部消息通道路由给 leader 审批，leader 调
`approve_tool` 后 teammate 自动恢复——无需用户前端交互。

## 决策

1. **`TeamPermissionRail` 继承 `PermissionInterruptRail`**：复用完整的 `PermissionEngine`
   三级判定 + auto_confirm。override `_persist_allow_always() → False`
   （leader 审批 session-scoped，不写 teammate 本地 YAML）。

2. **`TeamApprovalOrchestrator` 作为 hosted 确认路径**：实现
   `RequestPermissionConfirmationHook`，注入到 `ToolPermissionHost`。收到 ASK 结果后
   发消息给 leader，返回 `"interrupt"` 让 rail 挂起 teammate。

3. **`protocol="json"` 消息通道 + DB fallback**：leader `approve_tool` 写
   `protocol="json"` DB message（`type=tool_approval_result`）。teammate 的
   `MessageHandler._try_parse_approval_payload` 识别该类消息并 `resume_interrupt`，
   解决 interrupt-resolving 的 fallback delivery。

4. **`enable_permissions=True` 替代 `TeamToolApprovalRail`**：两者互斥。
   `AgentConfigurator` 在 `enable_permissions=True` 时挂 `TeamPermissionRail`，
   不挂 `TeamToolApprovalRail`。leader 在 `build_mode` 下也保留 `approve_tool`。

5. **`permissions_override` per-member narrowing**：`spawn_teammate.permissions`
   接收 `{tool_name: level_string}` dict，经 `narrow_permissions` 收紧基础配置
   （只收紧、不放宽），存入 `TeamMember.options.permissions_override`。

6. **`parse_tool_args` 等受保护方法提升为公共方法**：`PermissionInterruptRail` 的
   `_parse_tool_args` / `_format_args_preview` / `_parse_confirm_payload` 去掉
   `_` 前缀，因为 `TeamApprovalOrchestrator`（非子类）需要调用它们——符合 G.CLS.11
   规则。

## 拒绝的方案

- **在 `TeamToolApprovalRail` 上加 PermissionEngine 继承**：破坏双 rail 分层，
  `TeamToolApprovalRail` 是简单中断 rail，加引擎后职责模糊。
- **用 event bus 做 interrupt resume**：pub/sub event 可能丢失（进程重启 /
  zmq 断连），DB message 是可靠 fallback。
- **`_parse_tool_args_from_str` 方法**：`TeamPermissionRail._parse_confirm_payload`
   的 str 分支最初调用不存在的方法，实际应与父类一致用 `json.loads` + 递归调用。

## 验证基线

- `pytest tests/unit_tests/agent_teams/ tests/unit_tests/harness/security/`
- Import 测试：`from openjiuwen.agent_teams.rails.team_permission_rail import TeamPermissionRail, TeamApprovalOrchestrator`
- `narrow_permissions` 单测覆盖收紧规则（allow→ask→deny 单调、deny→allow 自动修正）

## 已知遗留

- `TeamPermissionRail` 暂无专项单测文件（行为由 `PermissionInterruptRail` 继承测试 +
  `test_member_options.py` + import 测试覆盖）
- `format_base_permissions_for_desc` 的 prompt 注入路径尚未接入 `TeamToolRail`
  的工具描述
