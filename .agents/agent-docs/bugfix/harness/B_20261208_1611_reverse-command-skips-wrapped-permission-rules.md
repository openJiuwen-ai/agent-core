---
id: B_20261208_1611_reverse-command-skips-wrapped-permission-rules
title: 权限 rail 被宿主包装时，撤销命令不经 deny 规则复查
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/rails/security/tool_security_rail.py
  - openjiuwen/harness/revert/manager.py
  - tests/unit_tests/harness/revert/test_mcp_and_policy.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 权限 rail 被宿主包装时，撤销命令不经 deny 规则复查 修复记录

本文用到的词：
- **撤销命令**：模型调用 bash 时声明的 `reverse_command`。人确认整张撤销单后，它在没有模型参与、也不逐条确认的情况下执行。
- **复查**：执行撤销命令前的检查。先查命令注入，再用 agent 上权限 rail 的 deny 规则检查，命中就不执行。
- **自动权限模式**：WorkSwarm code agent 的一种权限模式。这时挂在 agent 上的是 swarm 的 `AutoPermissionInterruptRail`，core 的权限 rail 被包在它里面（`base_rail`）。

贯穿全文的例子：权限配置里有一条 deny 规则 `no_rm`，bash 命令匹配 `rm -r *` 时拒绝。模型执行 `mkdir -p cache`，声明撤销命令 `rm -r cache`。

## 现象与影响

- 实际（修复前）：自动权限模式下，人确认撤销后 `rm -r cache` 直接执行。
  临时探针用同一条规则对比：core 权限 rail 直接挂在 agent 上时，复查返回
  `the command is denied by the permission policy (tiered_policy:rules:deny:rules[no_rm])`；换成自动权限模式的挂法，复查认为可以执行。
- 预期：两种挂法都拒绝。撤销单里这个动作失败并写明原因，其余部分照常撤销，结果"部分完成"。
- 影响：自动权限模式下，用户配置的 deny 规则管不住撤销命令。普通权限模式不受影响；命令注入检查和 swarm 给 BashTool 加的安全补丁在两种模式下都生效。

## 关联设计与当前契约

S_20「撤销动作的顺序与执行」规定 shell 撤销命令按全局策略复查，`DENY` 则不执行。实现只认 core 的 `PermissionInterruptRail` 类型，没有覆盖宿主包装它的情况。

## 根因与修复决策

根因：`RevertManager._blocked_command` 在 agent 的 rail 里找 `PermissionInterruptRail` 实例，取它的 `engine` 判断。
自动权限模式挂的是 `AutoPermissionInterruptRail`，它继承 `AgentRail`，也没有 `engine` 属性，于是一条规则都没查。

修复：

- core：`RevertManager` 新增仅关键字参数 `command_check(deep_agent, tool_name, command) -> str | None`，在内置复查之后调用。
  返回原因就不执行；它抛异常也不执行，原因写 `the host's command check failed: …`。
- swarm：`tool_revert_runtime` 传入 `_auto_permission_check`。它找到 `AutoPermissionInterruptRail`，把实际 shell 的工具名与命令交给被包住的 Core 权限 rail 复查。

考虑过但没有采用：

- core 按 `base_rail` 这类属性名往里找：core 就要知道 swarm 的包装方式，换一个宿主又不一样。
- 让 swarm 的自动权限 rail 暴露 `engine`：要改权限模块，core 仍然靠属性名猜。
- 撤销命令改走完整的 rail 链，让自动权限 rail 自己判断：撤销由人在两轮之间发起，那时没有进行中的轮，权限 rail 要求确认时弹不出确认。

## 回归证据与适用范围

候选：agent-core-undo 与 jiuwenswarm-undo 的 `feature/tool-undo`，本次提交。

- core `tests/unit_tests/harness/revert/test_mcp_and_policy.py::test_a_revert_command_the_hosts_check_refuses_is_not_run`：
  宿主检查拒绝、宿主检查抛异常两种；撤销命令没有执行（`cache` 目录还在），动作失败且原因与检查给出的一致，结果 `PARTIAL`。
- swarm `tests/unit_tests/test_tool_revert_runtime.py::test_a_revert_command_meets_the_deny_rules_auto_permission_mode_wraps`：
  用真实的 `AutoPermissionInterruptRail` 包住带 `no_rm` 规则的 core 权限 rail，复查返回上面的拒绝原因，`ls cache` 放行。修复前的代码上失败。
- 未做：真实 WorkSwarm 页面上自动权限模式下的撤销验收。

## 防错模式与资料同步

- 宿主可能包装或替换框架的组件。框架靠类型找宿主组件做安全检查时，要给宿主留一个接入口，否则包装之后检查会静默失效。
- 已同步：S_20「撤销动作的顺序与执行」与 `RevertManager` 构造参数；设计 §5.2.1、§10；`F_20261130_0350_tool-undo` 的实施演进。

## 2026-12-09 对齐目标分支的权限接口

目标分支恢复了内置 `PermissionEngine`。原撤销路径仍导入 `agent_shield` 并读取 `permission_key`，在干净环境执行反向命令时失败。Core 和 WorkSwarm 现在都通过已安装的 rail 调用同步的 `evaluate_global_policy_directly`。若宿主提供权限快照，撤销在执行前重新读取；命中拒绝规则或读取失败，结果列出原因并保留原对象。

回归覆盖生成撤销单后变更策略、读取策略异常、普通和自动模式下聊天与撤销命中同一拒绝规则，以及一条仅匹配 PowerShell 的规则对 Bash 和 PowerShell 的不同结果。
