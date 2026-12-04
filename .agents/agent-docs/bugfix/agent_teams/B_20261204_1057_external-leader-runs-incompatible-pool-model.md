---
id: B_20261204_1057_external-leader-runs-incompatible-pool-model
title: 三方 harness Leader 拿到协议不兼容的池模型，CLI 报模型不存在
type: B
author: alan_cheng
author_email: chengshuo5@huawei.com
modules:
  - openjiuwen/agent_teams
files:
  - openjiuwen/agent_teams/spawn/external_cli_spawn.py
  - tests/unit_tests/agent_teams/external/test_external_cli_model_provider.py
designs: []
design_note: 把成员侧既有的 CLI 协议过滤补到 Leader 的模型解析上，模型分配契约不变，无需独立设计。
---

# 三方 harness Leader 拿到协议不兼容的池模型，CLI 报模型不存在

## 现象

团队 Leader 跑在 Claude Code 上（`LeaderSpec.cli_agent="claude"`），swarm 当前选中的模型是 OpenAI 协议的
`deepseek-flash`。Leader runtime 被重建后（新请求冷恢复团队），用户让它建成员，Leader 直接回复：

```
There's an issue with the selected model (deepseek-flash). It may not exist or you may not have access to it.
```

Claude 会话记录显示同一会话前几轮用的是 CLI 登录的模型，重建后的请求 `params.model` 变成了 `deepseek-flash`。

## 根因

`TeamAgentSpec.build` 在不知道 Leader 跑什么 harness 的阶段，用 `model_allocator.allocate(...)` 给 Leader
分配池模型，**没有 provider 过滤**，结果放进 `ctx.member_model`。外部 Leader 的
`build_external_leader_runtime` 经 `_resolve_member_models` 把 `ctx.member_model` 直接转成
`ExternalCliModelConfig` 交给 CLI。

成员走的是另一条路：`SpawnManager` 按 `provider_filter_for_cli(cli_agent)` 从池里挑（Claude 只接受
Anthropic 协议，Codex 只接受非 Anthropic），所以不兼容的模型到不了成员。Leader 漏了这道过滤，
OpenAI 协议的模型被当成 Claude 的模型名下发。

## 修复

`_resolve_member_models` 在使用池模型前，用 `provider_filter_for_cli` 检查其 `client_provider`；
不兼容时与"没有池模型"同等处理，回落到该 CLI 种类的静态配置（未配置则是 CLI 自己的登录）。
内置模型（`builtin_model`）优先级不变；三方 provider 后端照旧由 `_negotiate_provider_endpoint`
按卡片协商，不在这里过滤。成员的池模型本已过滤，这一步对它们是空操作。

## 回归证据

- 新增 `test_external_cli_model_provider.py::test_pool_model_is_used_only_when_the_cli_speaks_its_protocol`
  （claude/codex × OpenAI/Anthropic 四组）。修复前 `claude-OpenAI`、`codex-Anthropic` 两组失败，修复后全部通过。
- `pytest tests/unit_tests/agent_teams`：4944 通过，37 跳过，2 xfail。
