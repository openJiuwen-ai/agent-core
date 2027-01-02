---
title: Codex / DSH 系统提示词保留与替换模式
author: alan_cheng
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: F_100_harness-system-prompt-modes
type: F
modules:
- openjiuwen/agent_teams
files: []
designs: null
design_note: 历史设计关联待核实，不等同于没有关联设计
author_email: chengshuo5@huawei.com
path_date: '2026-09-11'
path_topic: harness-system-prompt-modes
path_date_note: 原稿 .agents/agent-docs/features/agent_teams/F_100_harness-system-prompt-modes.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/agent_teams/F_100_harness-system-prompt-modes.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 187dfaf395ccfc7c38825333b2ec906233d4d1d4
  migration_sha256: 7233de8cecf087dbec8595a5dedb493b4c1782fce18517523f9bc7acd546431a
- migration_source: .agents/agent-docs/features/agent_teams/F_100_harness-system-prompt-modes.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 187dfaf395ccfc7c38825333b2ec906233d4d1d4
  migration_sha256: 7233de8cecf087dbec8595a5dedb493b4c1782fce18517523f9bc7acd546431a
migration_source: .agents/agent-docs/features/agent_teams/F_100_harness-system-prompt-modes.md
migration_revision: 487ba93977ef912a238b2eb166dc93c762e8f809
migration_blob: 187dfaf395ccfc7c38825333b2ec906233d4d1d4
migration_sha256: 7233de8cecf087dbec8595a5dedb493b4c1782fce18517523f9bc7acd546431a
---

# Codex / DSH 系统提示词保留与替换模式

- 日期：2026-09-11
- Refs: #751

## 接口

```python
create_harness(manifest, provider="codex", config={"system_prompt_mode": "append"})
create_harness(manifest, provider="dsh", config={"system_prompt_mode": "append", "dsh_home": "/path/to/home"})
```

DSH 默认 `replace`。**Codex 默认 `append`**（2026-09-21 起，原为 `replace`）：宿主提示词加在 CLI 既有 `developer_instructions` 之上，与 Claude 的 preset append 语义一致——代价是每次连接多一次 `config/read`，且该读取失败即启动失败。Claude 默认仍为 `append`。
`ExternalCliAgentSpec.system_prompt_mode` 可将模式传到团队 Claude/Codex provider；未指定则保留各自默认值。

## Codex

append 在创建/恢复 thread 前通过 app-server `config/read(cwd)` 读取生效配置，包含 CLI/project 配置层；
若显式提供 thread_config.developer_instructions，则以该值为追加基底。只追加一次宿主提示词，
连接重建/fallback/resume 都重新读取基底，不以先前合并过的 thread 字段继续叠加。
读取失败则关闭新 client 并报告启动失败，不静默丢弃原指令。
replace 保留原先直接传 developer_instructions 的行为。两者都不设置 base_instructions。
空宿主提示词不做覆盖或追加；不自行扫描配置文件，也不把 AGENTS.md 当作 developer_instructions 字段拼接。

## DSH

append 使用临时 Cordis plugin 注册 `openjiuwen:host-instructions` section，顺序在原生 sections 之后，
保留全部已有 prefix/suffix。通过单次模板变量替换传入宿主内容，原始 `{{...}}` 不会被再次解析。
replace 通过 `system-prompt/assemble` hook 仅替换 `deployment:persona-prefix` 文本，保留其它 sections；
不用 config 对象覆盖，因为 Cordis 不对该字段做深度 merge。replace 新文本保留原生模板语法。

插件文件只包含固定代码和生成的环境变量名；用户文本仍只通过环境 JSON 传输。停止或启动失败均清理。
显式 system_prompt_env_var 是旧 custom composition 路径，与 append 不可同时设置。

## 验证

- 单测：有效配置读取与合并、重复连接不重复追加、thread config 优先、读取失败关闭 client、配置校验、
  DSH 独立 section/变量注册及文件不含宿主文本。
- 真机：Codex 原 developer codeword 在 append 中保留、replace 中消失；DSH prefix codeword 在 append
  中保留、replace 中消失，suffix codeword 两种模式均保留；append 的未注册模板字面量不触发解析错误。
