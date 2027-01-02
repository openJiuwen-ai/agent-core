---
title: F_01 ask_user 跨中断 OTel 事件
author: alan_cheng
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: F_01_ask-user-otel-events
type: F
modules:
- openjiuwen/harness
files: []
designs: null
design_note: 历史设计关联待核实，不等同于没有关联设计
author_email: chengshuo5@huawei.com
path_date: '2026-09-01'
path_topic: ask-user-otel-events
path_date_note: 原稿 .agents/agent-docs/features/harness/F_01_ask-user-otel-events.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/harness/F_01_ask-user-otel-events.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: ae4f49c1e2c2f52e4962ee610cb867d5a10cea5d
  migration_sha256: 5fe3690f7e7ef68d7180ac35de5df329759db1df0b5fc287099e61269165cada
- migration_source: .agents/agent-docs/features/harness/F_01_ask-user-otel-events.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: ae4f49c1e2c2f52e4962ee610cb867d5a10cea5d
  migration_sha256: 5fe3690f7e7ef68d7180ac35de5df329759db1df0b5fc287099e61269165cada
migration_source: .agents/agent-docs/features/harness/F_01_ask-user-otel-events.md
migration_revision: 145dcabde753bd53a2cfc0bb004e2265c40e5209
migration_blob: ae4f49c1e2c2f52e4962ee610cb867d5a10cea5d
migration_sha256: 5fe3690f7e7ef68d7180ac35de5df329759db1df0b5fc287099e61269165cada
---

# F_01 ask_user 跨中断 OTel 事件

## 元信息

| 项 | 值 |
|---|---|
| 类型 | feature |
| 日期 | 2026-09-01 |
| 关联 spec | `S_04_rails-contract.md` |

## 问题

`ask_user` 由 interrupt rail 拦截，不进入普通 Tool 执行生命周期，因此不会触发
`on_tool_call_started/finished/error`。把一个 Tool Span 跨用户中断长期保存在内存里又无法覆盖
进程重启、任务恢复和上下文切换。

## 决策

- ask_user 不创建跨中断 Tool Span。
- 首次中断前，在当前 Agent/Step Span 写入 `ask_user.requested` OTel event；随后当前 Span按
  既有中断收尾路径闭合。
- 用户答案恢复后，在新 Span 写入 `ask_user.resolved` OTel event；恢复 Span同样正常闭合。
- 两条事件使用同一个 `interaction_id` / `tool_call_id`，并依赖 schema-v2 envelope 的 session、
  execution subject、sequence 和 recorded-at 字段确定性关联。
- requested 负载携带 arguments、完整 Schema 和 pending 状态；resolved 负载携带 answers、
  result、outcome 和 completed 状态。
- 前端只消费这两条权威事件，不从 `llm.call` 输出、工具目录或下一次模型输入补齐，也不保留
  历史兼容分支。

## 拒绝的方案

1. **跨中断保持开放 Tool Span**：依赖进程内对象，无法安全跨恢复边界。
2. **前端拼接 LLM 输出与下一次请求**：下一次请求可能不存在，时间只是请求边界估算，且职责
   越过 Core 事实层。
3. **同时保留旧数据回退**：会形成两套真相来源和重复记录，明确不采用。

## 验证基线

- Core 测试验证 requested/resolved 分别落在两个已闭合 Span 中，call id、Schema、answers 和
  outcome 完整。
- 前端 reducer 测试验证只含 LLM tool_call 时不生成 ask_user 行；两条事件齐备时生成一条完整
  TOOL 行并计算事件时间差。
