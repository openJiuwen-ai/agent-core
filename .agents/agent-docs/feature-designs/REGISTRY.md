---
title: SDD 编号台账 (REGISTRY)
author: null
author_note: 历史作者待确认；缺少原 owner 和可靠创建署名
id: REGISTRY
type: reference
legacy_type: D
modules: []
files: []
---
# SDD 编号台账 (REGISTRY)

本台账只用于查询原编号与当前文档映射，不分配或追加旧编号。已有稳定 ID 保留；新 D 使用 `D-YYYYMMDD-HHMM-<slug>`。历史批次的迁移说明已集中到 [旧规则记录索引](../history/README.md#source-58d850dbea5c)，仅在明确要求追溯时读取。当前状态、阶段、日期和归属以源 frontmatter 与 [D 索引](INDEX.md) 为准。

| id | slug | created | author         | initial-PR | 当前 D 标识 | 当前入口 |
|----|------|---------|---------------|------------|---|---|
| SDD-0001 | sample-design | 2026-06-15 | @your-handle  | - | D-20261107-1635-sample-design | [agent-core](proposals/D_20260615_sample-design/design.md) |
| SDD-0002 | swarmflow-stateful-sessions-and-human | 2026-06-08 | @alan_cheng   | - | D-20261107-1635-swarmflow-stateful-sessions-and-human | [agent-core](archive/D_20260608_swarmflow-sessions-and-human-input/design.md) |
| SDD-0003 | swarmflow-interruption-recovery-and-durable-state | 2026-06-08 | @alan_cheng   | - | D-20261107-1635-swarmflow-interruption-recovery-and-durable-state | [agent-core](archive/D_20260608_swarmflow-durable-run-recovery/design.md) |
| SDD-0004 | swarmflow-nested-workflow-and-hardening | 2026-06-16 | @alan_cheng   | - | D-20261107-1635-swarmflow-nested-workflow-and-hardening | [agent-core](archive/D_20260616_swarmflow-nested-workflow-guards/design.md) |
| SDD-0005 | swarmflow-script-enhancement-and-cc-alignment | 2026-06-22 | @alan_cheng   | - | D-20261107-1635-swarmflow-script-enhancement-and-cc-alignment | [agent-core](archive/D_20260622_swarmflow-script-api-and-guards/design.md) |
| SDD-0006 | native-harness-async-tool-control-and-spill | 2026-06-22 | @alan_cheng   | - | D-20261107-1635-native-harness-async-tool-control-and-spill | [agent-core](archive/D_20260622_native-harness-async-tool-control-and-spill/design.md) |
| SDD-0007 | swarmflow-worker-decouple-from-team-db | 2026-06-23 | @alan_cheng   | - | D-20261107-1635-swarmflow-worker-decouple-from-team-db | [agent-core](archive/D_20260623_swarmflow-worker-db-decoupling/design.md) |
| SDD-0008 | swarmflow-concurrency-governor | 2026-06-22 | @chenchunzhou | - | D-20261107-1635-swarmflow-concurrency-governor | [agent-core](archive/D_20260622_swarmflow-concurrency-governor/design.md) |
| SDD-0009 | jiuwen-tui-swarmflow-human-session-adaptation | 2026-07-17 | @chenchunzhou | - | D-20261107-1635-jiuwen-tui-swarmflow-human-session-adaptation | [jiuwenswarm](../../../../jiuwenswarm/.agents/agent-docs/designs/archive/SDD-0009-jiuwen-tui-swarmflow-human-session-adaptation/design.md) |
| SDD-0010 | jiuwen-tui-nested-workflow-and-budget-observability | 2026-07-30 | @chenchunzhou | - | D-20261107-1635-jiuwen-tui-nested-workflow-and-budget-observability | [jiuwenswarm](../../../../jiuwenswarm/.agents/agent-docs/designs/archive/SDD-0010-jiuwen-tui-nested-workflow-and-budget-observability/design.md) |
| SDD-0011 | evolvable-team-workspace | 2026-08-12 | @xiajing      | - | D-20261107-1635-evolvable-team-workspace | [agent-core](archive/D_20260812_team-workspace-evolution/design.md) |
| SDD-0012 | swarmflow-dual-layer-budget | 2026-08-14 | @wangcan103   | - | D-20261107-1635-swarmflow-dual-layer-budget | [agent-core](archive/D_20260814_swarmflow-dual-layer-budget/design.md) |
| SDD-0013 | swarmflow-runtime-control-intents | 2026-08-15 | @chenchunzhou | - | D-20261107-1635-swarmflow-runtime-control-intents | [agent-core](archive/D_20260815_swarmflow-runtime-control-intents/design.md) |
| SDD-0014 | swarmflow-session-fork | 2026-08-17 | @sodawlh      | - | D-20261107-1635-swarmflow-session-fork | [agent-core](archive/D_20260817_swarmflow-session-fork/design.md) |
| SDD-0015 | agent-team-scheduled-dispatch | 2026-08-20 | @alan_cheng   | - | D-20261107-1635-agent-team-scheduled-dispatch | [agent-core](archive/D_20260820_team-task-graph-scheduling/design.md) |
| SDD-0016 | third-party-agent-reliability | 2026-08-21 | @zhanglongmin | - | D-20261107-1635-third-party-agent-reliability | [agent-core](archive/D_20260821_external-sdk-reliability/design.md) |
| SDD-0017 | swarmflow-verify-primitive | 2026-08-26 | @sodawlh | - | D-20261107-1635-swarmflow-verify-primitive | [agent-core](archive/D_20260826_swarmflow-verify-primitive/design.md) |
| SDD-0018 | swarmflow-team-runtime-binding | 2026-09-05 | @chenchunzhou | - | D-20261107-1635-swarmflow-team-runtime-binding | [agent-core](archive/D_20260905_swarmflow-team-lifecycle/design.md) |
| SDD-0019 | team-model-group | 2026-09-14 | @huanghao | - | D-20261107-1635-team-model-group | [agent-core](archive/D_20260914_team-model-group-allocation/design.md) |
| SDD-0020 | swarmflow-operator-options | 2026-09-14 | @wangcan103 | - | D-20261107-1635-swarmflow-operator-options | [agent-core](archive/D_20260914_swarmflow-operator-options/design.md) |
| SDD-0021 | swarmflow-toolsearch-and-thirdparty-agent | 2026-09-18 | @chenchunzhou | - | D-20261107-1635-swarmflow-toolsearch-and-thirdparty-agent | [agent-core](archive/D_20260918_swarmflow-tool-search-and-agent-type/design.md) |
| SDD-0022 | trajectory-observability-framework | 2026-09-15 | @alan_cheng | - | D-20261107-1635-trajectory-observability-framework | [agent-core](archive/D_20260915_otel-trajectory-collection/design.md) |
| SDD-0023 | trajectory-export-langfuse-otel | 2026-09-15 | @alan_cheng | - | D-20261107-1635-trajectory-export-langfuse-otel | [agent-core](archive/D_20260915_trajectory-langfuse-and-otlp-export/design.md) |
| SDD-0024 | trajectory-projection-evolution-rl | 2026-09-15 | @alan_cheng | - | D-20261107-1635-trajectory-projection-evolution-rl | [agent-core](archive/D_20260915_trajectory-projection/design.md) |
| SDD-0025 | trajectory-session-store-and-serving | 2026-09-15 | @alan_cheng | - | D-20261107-1635-trajectory-session-store-and-serving | [jiuwenswarm](../../../../jiuwenswarm/.agents/agent-docs/designs/proposals/SDD-0025-trajectory-session-store-and-serving/design.md) |
| SDD-0026 | trajectory-observability-web-ui | 2026-09-15 | @alan_cheng | - | D-20261107-1635-trajectory-observability-web-ui | [jiuwenswarm](../../../../jiuwenswarm/.agents/agent-docs/designs/proposals/SDD-0026-trajectory-observability-web-ui/design.md) |
| SDD-0027 | swarmflow-per-run-journal-wal-split | 2026-09-16 | @xiajing      | - | D-20261107-1635-swarmflow-per-run-journal-wal-split | [agent-core](archive/D_20260916_swarmflow-per-run-journal-wal/design.md) |
| SDD-0028 | swarmflow-verify-fork-observability | 2026-09-22 | @xiajing      | - | D-20261107-1635-swarmflow-verify-fork-observability | [jiuwenswarm](../../../../jiuwenswarm/.agents/agent-docs/designs/archive/SDD-0028-swarmflow-verify-fork-observability/design.md) |
| SDD-0029 | team-session-runtime-integration | 2026-10-09 | @zhanglongmin | - | D-20261107-1635-team-session-runtime-integration | [jiuwenswarm](../../../../jiuwenswarm/.agents/agent-docs/designs/proposals/SDD-0029-team-session-runtime-integration/design.md) |
| SDD-0030 | swarmflow-agent-group-expert-worker | 2026-10-14 | @chenchunzhou | - | D-20261107-1635-swarmflow-agent-group-expert-worker | [agent-core](archive/D_20261014_swarmflow-expert-template-worker/design.md) |

## 其他历史标识对应入口

| 历史标识 | 来源 | 当前入口 |
|---|---|---|
| swarmchat_design | 原文档 id | [D-20261107-1635-swarmchat-design](archive/D_20260930_swarmchat-group-chat/design.md) |
| SSD-0012 | 原目录编号 | [D-20261107-1635-swarmchat-design](archive/D_20260930_swarmchat-group-chat/design.md) |
| SDD-0031 | 原文档 legacy_id；原台账未登记 | [D-20261107-1635-teammate-swarmflow-orchestration](archive/D_20261027_teammate-swarmflow/design.md) |
