---
id: B_20261203_2101_external-runtime-drops-input-with-run-context
title: 带 RunContext 的用户输入投给三方 harness 成员时被静默丢弃
type: B
author: alan_cheng
author_email: chengshuo5@huawei.com
modules:
  - openjiuwen/agent_teams
files:
  - openjiuwen/agent_teams/agent/team_agent.py
  - tests/unit_tests/agent_teams/external/test_external_leader.py
designs: []
design_note: 调用方按既有 MemberRuntime 协议传参，协议与 TeamHarness 契约不变，无需独立设计。
---

# 带 RunContext 的用户输入投给三方 harness 成员时被静默丢弃

## 现象

团队 Leader 跑在 Claude Code 上（`LeaderSpec.cli_agent="claude"`）时，用户在 Web 端发「你好」，Leader 的 CLI
只收到框架单独公告的团队上下文（`REFRESH_TEAM_CONTEXT` → `announce_team_context`），从未收到用户消息。
模型面对没有请求的输入，自行编造了一条 `<team-inbound from="user">` 并按它工作。服务日志无任何告警。

## 根因

`USER_INPUT` 由 `AgentLifecycleHandler.on_user_input` 带上 payload 中的 request-local `run_context` 调
`TeamAgent.deliver_input`（F 来源：7711af2f8，2026-10-14）。`deliver_input` 在 `run_context` 非空时一律调用
`harness.send(content, immediate=..., run_context=run_context)`。

只有 `TeamHarness.send` 接受 `run_context`；`MemberRuntime` 协议的 `send` 没有这个参数，
`ExternalHarnessMemberRuntime.send` 因而抛出 `TypeError: send() got an unexpected keyword argument 'run_context'`。
该异常被 `AsyncCallbackFramework.trigger` 吞掉，只记在 runtime 日志（`openjiuwen_runtime.log`），
用户输入就此丢失。swarm 的每条用户请求都带 `run_context`，所以外部 Leader 收不到任何用户输入；
原生成员不受影响。

同文件的 `resume_interrupt` 早已按 `isinstance(harness, TeamHarness)` 决定是否传 `run_context`，`deliver_input` 漏了同样的判断。

## 修复

`TeamAgent.deliver_input` 仅在 harness 是 `TeamHarness` 时传 `run_context`；其他 `MemberRuntime`
（三方 harness 成员、外部 Leader）只收输入本身，与 `resume_interrupt` 一致。外部 harness 没有进程内的模型循环
可承载 request-local 上下文，丢弃它不改变其行为。

## 回归证据

- 新增 `test_external_leader.py::test_user_input_with_a_run_context_reaches_the_external_leader`：
  以 `MemberRuntime` 签名替身接收输入，修复前复现同一 `TypeError`，修复后输入以 steer 送达。
- `pytest tests/unit_tests/agent_teams tests/unit_tests/harness_providers`：5158 通过，1 失败为
  `test_codex.py::test_thread_start_injects_raw_events_and_dynamic_tools_into_low_level_request`
  （本机 venv 缺 `openai_codex`，修复前同样失败）。
- 未用真实 CLI 重跑端到端；修复后需在 Web 端重新发起一轮确认 Leader 收到用户消息。
