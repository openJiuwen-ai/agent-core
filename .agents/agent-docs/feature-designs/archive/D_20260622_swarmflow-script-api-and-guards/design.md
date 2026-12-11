---
id: D-20261107-1635-swarmflow-script-enhancement-and-cc-alignment
title: SwarmFlow 脚本定义增强与 Claude Code 工具对齐
slug: swarmflow-script-enhancement-and-cc-alignment
status: shipped
stage: archive
reviewers: ["@arch-team", "@tooling-owner"]
created: 2026-06-22
updated: 2026-06-24
version: 1
domain: tooling
modules:
- swarmflow
legacy_module_refs:
- agent_teams/workflow
tags: [swarmflow, claude-code, tool-description, script-dsl, options-bag]
related:
- D-20261107-1635-swarmflow-stateful-sessions-and-human
- D-20261107-1635-swarmflow-interruption-recovery-and-durable-state
- D-20261107-1635-swarmflow-nested-workflow-and-hardening
- D-20261107-1635-native-harness-async-tool-control-and-spill
- D-20261107-1635-swarmflow-dual-layer-budget
- D-20261107-1635-swarmflow-toolsearch-and-thirdparty-agent
approved-date: 2026-06-22
dev-start-date: 2026-06-22
archived-date: 2026-06-24
implementation:
  status: shipped
  repos:
    - https://gitcode.com/alan_cheng/agent-core
  prs: []
  commits:
    - alan_cheng/agent-core@b056a098
    - alan_cheng/agent-core@aebbd6fa
    - alan_cheng/agent-core@c061a5e3
    - alan_cheng/agent-core@7f7501dd
    - alan_cheng/agent-core@c5fa41c2
    - alan_cheng/agent-core@490bfc75
author: '@alan_cheng'
author_note: 由历史 owner 字段原值迁移
type: D
files: []
legacy_related:
- SDD-0002
- SDD-0003
- SDD-0004
- SDD-0006
legacy_id: SDD-0005
legacy_path: .agents/agent-docs/feature-designs/archive/SDD-0005-swarmflow-script-enhancement-and-cc-alignment/design.md
renamed_at: '2026-11-07T16:35:37+08:00'
id_time_basis: normalization
path_topic: swarmflow-script-api-and-guards
lifecycle_history:
- date: '2026-11-16'
  action: document-update
  basis: 保留原工作区的修订日期记录；更新日期依迁移前原稿列示。
path_date: "2026-06-22"
path_date_note: "原稿 .agents/agent-docs/designs/archive/SDD-0005-swarmflow-script-enhancement-and-cc-alignment/design.md（Git blob 46719623cf34d8636b70369328e597b4865ff6b1）的 created。"
---

# SwarmFlow 脚本定义增强与 Claude Code 工具对齐

## 1. 背景与问题 (Why)

我们对照 Claude Code（下称 CC）的 Workflow 工具做了一次调研，想把 SwarmFlow 的特性工具向它对齐。
CC 的设计取向是"**一切编排指引都内嵌在工具的 `description` 里**"——调用它的模型自己现写脚本，所以
它那约 150 行的描述几乎全是"怎么写编排脚本"的手把手指引。对照下来 SwarmFlow 有三个问题：

1. **提示词散落三处、且不完整。** swarmflow 的指引散在工具描述（仅 12 行）、系统提示词的一个
   section（23 行）、和每个原语一行的 docstring 里。相比 CC 的一处内聚，既零散又缺"怎么写脚本"
   这一大块。

2. **工具接口没对齐 CC。** CC 支持多种脚本来源（内联 `script` / 具名 `name` / `resumeFromRunId`
   续跑）、`agent(isolation, agentType)`、预算硬天花板、单次扇出上限；SwarmFlow 这些要么缺、要么
   不对齐。

3. **分工不同带来的取舍。** CC 里模型自己写脚本，SwarmFlow 里 Leader 是旁观者、脚本是预先准备好
   的（设计起点只接受 `script_path`）。所以对齐时要诚实：**接口表面可以全摆出来对齐 CC，但对尚未接通
   执行的能力必须明确标注、并在调用时明确报错，绝不静默失败。**

本特性做两件事：把提示词集中进工具描述，并把接口表面对齐 CC——同时把"哪些真能用、哪些只是占位"
讲清楚。

## 2. 目标与非目标

**目标**

- 把全部编排指引集中进工具描述（中英双份），删掉分散的 section 及其装配链。
- 工具参数对齐 CC：加 `script` / `name` / `resume_id`，保留 `script_path` / `args`，明确区分脚本来源校验与运行控制。
- `agent()` 原语对齐 CC：加 `isolation` / `agent_type`（经 options 白名单）。
- 把会话原语的调优参数收进 `options` 字典（白名单校验）。
- 真正落地的执行能力：`parallel` / `pipeline` 单次扇出上限，超限显式报错。
- 对未接通执行的能力做"Availability"标注 + 调用时明确报错。

**初版非目标与现行边界**

- 首批对齐仅接通 `script_path`；后续已接通内联 `script` 和运行控制，现行入口见 §4.2。具名 `name` 仍未接通。
- 初版未实现 `agent_type` 执行；现已接通原生 / 外部 SDK 路由，准入与签名规则见 §4.3 指向的三方 Agent 接入设计。
- 初版预算仅计数与脚本自检；现已有双层预算检查和执行中限制。本文维护脚本读取与子流共享接口，检查及耗尽行为分别引用双层 Budget、中断恢复设计。
- 不删 `enable_swarmflow` 配置字段（它仍是工具注入开关）。

## 3. 术语与上下文

| 术语 | 含义 |
|---|---|
| 工具描述 | swarmflow 工具的 `description` 文本，对标 CC 承载全部编排指引 |
| section | 系统提示词里的一段，旧机制曾用它放 swarmflow 指引 |
| options bag | 原语的调优参数字典，引擎按白名单校验 |
| Availability 标注 | 在描述里明示某能力"当前可用"还是"接口就位、执行推进中" |

## 4. 方案设计 (What / How)

### 4.1 总体架构

提示词从三处收敛到一处；下图记录首批接口对齐与提示词收敛。当前已接通能力以 §4.2–§4.3 为准，初版占位范围不代表现行执行状态。

```
        改动前（提示词散三处）                改动后（收敛进工具描述）
  ┌─────────────────────────────┐     ┌──────────────────────────────────────┐
  │ 工具描述 12 行              ─┼──┐  │ 工具描述（cn ~6097 / en ~10433 字符，  │
  │ 原语 docstring 各 1 行     ─┼──┴─►│ 16 节）对标 CC：何时用 / 脚本来源 /     │
  │                             │     │ 原语 API / pipeline vs parallel / 确定 │
  │                             │     │ 性 / 并发上限 / schema / budget /       │
  │                             │     │ resume / 模式库 / 代码骨架             │
  ├─────────────────────────────┤     ├──────────────────────────────────────┤
  │ 系统提示 section 23 行     ─┼────►│ 删除 section 及其装配链               │
  │ (leader_swarmflow.md)       │     │ (leader_swarmflow.md / SWARMFLOW)      │
  └─────────────────────────────┘     └──────────────────────────────────────┘
```

工具注入链（与 section 无关，完整保留）：`enable_swarmflow` 配置 → 装配时（仅 Leader 且开启）建一个
worker 模型解析器 → 解析器非空才把 swarmflow 工具注入 Leader。本特性只清掉它在 section 路径上的死
传递，注入 gate 一字未动（用户 API 不变）。

### 4.2 数据流与时序

**当前工具入口（`workflow/tool_swarmflow.py`）**

1. 同时提供 `resume_id` 和 `action` 时，先分派到已有运行的控制路径（`pause`、`resume`、`stop`）。
2. 启动需要 `script_path` 或内联 `script`。同时提供两者时，执行使用 `script_path`。路径指向已有文件时，内联源码仍会参与重跑检查，修改 `META.name` 会被拒绝。单独提供 `name` 或不带 `action` 的 `resume_id` 无法启动。四个字段均缺省时返回必填提示。
3. 通过并发准入后，工具先检查 `seal`。带脚本源重跑时，未读到 `seal` 则沿用 `resume_id` 并可复用匹配的 journal 记录，读到 `seal` 则分配新 `run_id`。仅提供内联源码时，工具在重跑检查后把脚本写到团队目录下的 `sessions/{session_id}/workflows/{META.name}/script-{run_id}.py`，再复用磁盘脚本的加载和后台执行流程。路径中的会话、工作流和运行标识均经过路径段清理，空会话使用 `default`。
4. 启动回执的 `script_path` 返回实际交给后台执行的路径。内联启动返回生成的快照路径，磁盘启动返回去除首尾空白后的输入路径。同一会话、工作流和 `run_id` 的纯内联重跑写回同一快照，不同的新 `run_id` 各有快照。已有运行可继续使用记录中的旧 `script.py` 路径。

磁盘文件和内联快照共用 loader。执行脚本前，loader 导入 facade，后者以 `sys.modules.setdefault` 注册进程级 `swarmflow` 别名，并保留已存在的同名模块。注册成功后，脚本顶层和 `run()` 内的延迟导入共用该映射。旧别名与 `import_as` 已移除，详情见 F_34。

当前 loader 还会在执行模块前将 facade 的 `SCRIPT_PRIMITIVES` 预绑定到该模块。显式导入或同名定义可以覆盖这些名称。预绑定来自后续提交 `1fe6a0369`。 [loader](../../../../../openjiuwen/agent_teams/workflow/engine/loader.py) · [facade](../../../../../openjiuwen/agent_teams/workflow/engine/facade.py) · [延迟导入用例](../../../../../tests/unit_tests/agent_teams/workflow/test_engine.py) · [预绑定用例](../../../../../tests/unit_tests/agent_teams/workflow/test_loader_preinject.py)

### 4.3 接口与数据模型

**swarmflow 工具参数（`workflow/tool_swarmflow.py`）与真实执行状态**

| 参数 | 执行状态 | 证据 |
|---|---|---|
| `script_path` | **真能用** | 调 `run_swarmflow(script_path, ...)` |
| `script`（内联） | 可执行 | 按运行保存源码快照后复用磁盘脚本入口 |
| `name`（具名） | 接口就位、执行推进中 | invoke 返回 "not supported yet" |
| `resume_id`（已有运行） | 配合脚本重启，或配合 `action` 控制 | 单独传入时不能作为启动来源 |
| `action`（运行控制） | `pause` / `resume` / `stop` | 与 `resume_id` 一起使用 |
| `args` | 磁盘和内联脚本共用 | 传给 `run_swarmflow(args=...)` |

**`agent()` 原语（真实签名 + 选项白名单）**

```python
async def agent(prompt, *, label=None, phase=None, schema=None, options=None) -> Any
# isolation / agent_type 走 options 字典，不在显式签名里
_ENGINE_OPTIONS = frozenset({"label", "phase", "schema", "model", "timeout", "isolation", "agent_type", "builtin_model", "effort"})
```

> **现行 `agent_type` 入口。** `agent()` 和 `agent_session().send()` 通过 `options` 传入该选项。合并后的值缺省或为空字符串时采用原生路径，`None` 在选项合并时被移除。`"claude"` 和 `"codex"` 须通过三方准入校验。路由与缓存签名见[三方 Agent 接入 D §4.3.2](../D_20260918_swarmflow-tool-search-and-agent-type/design.md#432-agent-core-侧接口变更)。下方的 `agent_type` 占位描述记录脚本接口初版。

> **诚实边界（纠正 F_42 文档的过时表述）：**
> - `isolation='worktree'` —— **已真正实现**，不是占位。引擎校验 `None`/`"worktree"` 后透传，
>   `TeamWorkerBackend` 会调 `create_owner_worktree(slug)` 真实创建 git worktree、worker 在其中跑、
>   完成后按变更情况收尾（干净则删、有改动则保留给后续集成）。F_42 称它"执行层未实现"已过时。
> - `agent_type` —— **已接通执行**：缺省走原生路径，非空值在资源创建前校验 SDK 注册表及团队声明；准入、派发和缓存签名统一见上方三方 Agent 接入 D §4.3.2。
> - **隔离选项与缓存**：`call_signature` 仅在指定 `isolation` 时将它纳入签名。缺省或显式为 `None`
>   时保留旧签名。从无隔离切换为 `worktree` 会使该调用的旧缓存失配，重新执行并应用隔离。

**单次扇出上限（`workflow/engine/primitives.py`）**

现行异常类型为 `EngineError`：一次 `parallel` 或 `pipeline` 超过 4096 项即在入口拒绝。下方示意及测试条件使用当前名称；本轮替换前的原句保留于文末。

```python
_MAX_FANOUT = 4096
# parallel(thunks) / pipeline(items) 入口校验 len > _MAX_FANOUT 即 raise EngineError
```

4096 通过、4097 抛错；显式报错而非静默截断（对齐 CC）。

**子工作流调用与深度守卫。** `workflow(name_or_path, args=None)` 读取指定脚本文件，在父 run 的运行时内调用子脚本的异步 `run(args)` 或 `run()`，直接返回执行结果。子流沿用父 run 的账本和预算，使用独立的调用路径段。引擎以 `phase_type="child"` 声明子流，携带展示名称和外层阶段供 Monitor 建卡。子流声明本身不改作者用 `phase()` 设置的当前阶段。

深度由 `ContextVar` 按执行路径维护，上限为一层子流。`parallel()` 和 `pipeline()` 的分支各自继承创建时的深度，因此顶层同层分支可以并发调用子流。已进入子流的路径再次调用 `workflow()` 时，即使通过新分支发起，也会在加载脚本前发出 `LOG` 进度事件并返回 `None`。退出时在 `finally` 恢复深度、调用路径、父级序号容器、父阶段关联和子流展示名。子脚本显式调用 `phase()` 仍按该原语更新当前作者阶段。单次扇出上限单独约束一次调用的分支数。 [原语实现](../../../../../openjiuwen/agent_teams/workflow/engine/primitives.py) · [SDD-0004 §5.1 原设计取舍](../D_20260616_swarmflow-nested-workflow-guards/design.md#51-嵌套深度守卫改-per-task-contextvar)

**预算（`Runtime`）**

> **现行脚本接口。** `budget.total`、`budget.spent()` 和 `budget.remaining()` 读取当前顶层 run 的工作流账本。该账本由顶层脚本的 `META.workflow_token_limit` 配置上限。无上限时 `budget.total` 和 `budget.remaining()` 都返回 `None`，`budget.spent()` 仍累计用量。有上限时 `remaining()` 最低返回 `0`。内联子流沿用父 run 的工作流账本和会话账本，子脚本的 `META.workflow_token_limit` 不会另建额度。检查顺序见[双层 Budget D §4.4.1](../D_20260814_swarmflow-dual-layer-budget/design.md#441-入口-gatesession-优先)，子流计量见[§4.4.4](../D_20260814_swarmflow-dual-layer-budget/design.md#444-嵌套-workflow-复用父-workflow_budget)。本文原设计中的软计数与脚本自检描述记录当时的实现。

现行 `agent()` / session `send()` 在新执行入口检查预算，先会话账本、后工作流账本；缓存用量、后端执行中限制及计费边界由[双层 Budget D §4.4](../D_20260814_swarmflow-dual-layer-budget/design.md#44-关键流程)统一维护。耗尽后的 pause、seal 与原 ID 续跑边界见[中断恢复 D §4.6](../D_20260608_swarmflow-durable-run-recovery/design.md#46-恢复入口与运行记录)。`spawn_limit`（默认 1000）约束 agent 总次数，单次扇出和并发另有限制，不与 token 预算混为同一机制。

### 4.4 关键流程

- **提示词集中化**：删除 `leader_swarmflow.md`（cn/en）及其 section 装配链（`TeamSectionName.
  SWARMFLOW` / `build_team_swarmflow_section` / 仅为该 section 传递的 `enable_swarmflow`）。已确认全仓
  无 `leader_swarmflow.md` 文件、`sections.py` 无 swarmflow 匹配。全部指引重组进工具描述，逐节对标
  CC（共 16 个 `##` 小节：何时用/工作流形态/行为契约/脚本来源/脚本结构/原语 API/worker 能跑什么/
  pipeline vs parallel/确定性约束/并发上限/schema/budget/resume/模式库/代码骨架）。
- **现行可用性（初版占位描述见历史摘录）**：
  - `script_path`（**当前可用**）：磁盘脚本路径，优先级最高。
  - `script` 可直接执行。具名 `name` 仍待接通，`resume_id` 的重启和控制用法见 §4.2。
  - `agent_type` 已执行，具体准入与派发限制见 §4.3 的专题设计入口；原描述中的占位状态仅属初版历史。
- **工具描述加载不经模板格式化**：描述经 `translator("swarmflow")` 原样加载（不传 kwargs 即不过
  `PromptTemplate.format`），代码块里的花括号完整保留。

### 4.5 配置与开关

| 配置 | 值 | 说明 |
|---|---|---|
| `enable_swarmflow` | 配置字段（保留） | 工具注入 gate；仅 Leader + 开启时建 worker 模型解析器 |
| `_MAX_FANOUT` | 4096 | 单次 `parallel`/`pipeline` 上限 |
| `_ENGINE_OPTIONS` | 9 键 | 包含 `builtin_model` / `effort`；另合并 backend 的 `KNOWN_OPTIONS`（TeamWorkerBackend 声明 `agent_template`），未知键 fail-fast |
| `spawn_limit` | 1000 | agent 总次数上限（≠ token 预算） |
| 单 run 并发上限 | 显式 `cap` / `cap_override` 优先，否则采用默认公式 | 显式值按 `max(1, value)` 下限钳制；缺省为 `max(1, min(16, (os.cpu_count() or 4)-2))`。16 只是默认公式的上界，不限制显式值；团队全局并发准入另行约束。见[并发上限解析](../../../../../openjiuwen/agent_teams/workflow/engine/cap.py)和[Runner 传参](../../../../../openjiuwen/agent_teams/workflow/engine/runner.py) |

## 5. 关键决策与权衡 (ADR)

### 5.1 提示词集中进工具描述
- **选择：** 删 section，全部指引重组进工具描述，对齐 CC「内嵌 description」。
- **为什么：** 两处提示词（section + 描述）语义重叠、维护双份；CC 模式更内聚。

### 5.2 接口全面对齐 + 执行分档 + Availability 标注
- **选择：** 表面对齐 CC，未接通能力诚实标注 + `invoke` 明确报错。
- **为什么：** 纯按 CC 写但不标注状态，会让模型调用未接通能力却静默失败；标注 + 明确报错既对齐
  表面（脚本可针对完整 API 编写）又诚实。

### 5.3 单次扇出显式报错（不静默截断）
- **选择：** `parallel`/`pipeline` 超 4096 抛 `EngineError`。
- **为什么：** 对齐 CC「显式报错而非静默截断」，避免"看似覆盖全部其实丢了一截"。

### 5.4 被否决的备选与取舍理由
- **保留 section、只补工具描述**：违背"全放工具描述、对齐 CC"，且两处语义重叠维护双份。
- **纯按 CC 写描述、不标注实现状态**：会让模型调用未接通能力却静默失败。
- **删除 `enable_swarmflow` 字段**：它仍是工具注入开关，删除破坏用户 API；只清 section 路径的死
  传递。
- **（针对 agent_type/budget）把执行也一并做掉**：涉及 backend 与团队装配的较大改动，超出"接口 +
  提示词就位"的本轮范围。这是初版取舍记录；后续已实现范围见 §4.3，当前不再以此判定能力缺失。

## 6. 影响面与兼容性

- **改动**：`workflow/engine/{facade,primitives,seam,provider}.py`（`agent()` 加 isolation/agent_type
  + 扇出校验 + options bag）、`workflow/tool_swarmflow.py`（参数、脚本来源校验与运行控制）、`tools/locales/
  {cn,en}.py`（参数串）、`tools/locales/descs/{cn,en}/swarmflow.md`（重写）。
- **删除**：`prompts/{cn,en}/leader_swarmflow.md`、`prompts/sections.py` 的 swarmflow section、
  `rails/{team_policy_rail,elements}.py` + `agent/agent_configurator.py` 的 section 传递链。
- **兼容性**：`enable_swarmflow` 与工具注入链保留。未指定 `isolation` 的调用沿用旧签名，显式启用隔离的调用重新校验缓存（见 §4.3）。

## 7. 测试与验证

- 引擎：`agent(..., isolation='worktree', agent_type='Explore')` 经 MockBackend 跑通（参数被接受、
  不报错）；`parallel`/`pipeline` 传 4097 抛 `EngineError`，4096 通过。
- 工具回归：覆盖磁盘和内联脚本启动、同名内联脚本按运行隔离、续跑复用脚本快照，以及具名来源和单独续跑标识的错误提示。
- 缓存回归：覆盖无隔离的签名兼容性、显式隔离改变签名及同一运行续跑时重新执行已改调用。
- 描述：cn/en 经 `translator("swarmflow")` 原样加载，含 isolation/resume_id/4096 等关键节；
  cn ~6097 / en ~10433 字符。
- section 移除：`build_team_static_sections(LEADER)` 产出 `[team_role, team_workflow, team_lifecycle]`
  （无 swarmflow），装配不报错。
- 合计：`workflow/` 83 passed + prompts/rails/agent 单测 63 passed。

## 8. 可观测性

- 工具描述字符数（cn ~6097 / en ~10433）作为内容完整性回归基线。
- `invoke` 对未接通来源的 "not supported yet" 报错可从日志区分"未实现"与"真失败"。
- 扇出超限的 `EngineError` 计数（显式报错而非静默截断）。

## 9. 风险与回滚

- **工具描述变长**增加 Leader 上下文 token，以换取编排指引内聚（符合 CC 取向）。
- **isolation 不入签名的正确性缺口**（见 §4.3）：当前若用 `isolation='worktree'` 且发生 resume
  命中，会跳过 worktree 创建——已记录为待修复项。
- **回滚**：接口为加法（保留 `script_path`/`args`），可逐项回退；section 删除可恢复但不建议（双份
  维护）。

## 10. 开放问题 (Open Questions)

- [x] 保留 section 还是全放工具描述？→ 全放工具描述，删 section。
- [x] 未接通能力如何处理？→ 表面对齐 + Availability 标注 + invoke 明确报错。
- [x] 显式启用的 `isolation` 纳入 `call_signature`，缺省时兼容旧缓存。
- [x] 内联 `script` 接通工具执行。
- [ ] 具名 `name` 工具层执行何时接通？
- [x] 预算入口拦截已实现；执行中限制、检查顺序及耗尽行为以 §4.3 的专题设计入口为准。原待实现问题保留于历史摘录，不补写完成日期。

## 11. 评审记录 (Iteration Log)

| 轮次 | 日期 | 版本 | 评审人 | 结论 | 主要修改/讨论 |
|---|---|---|---|---|---|
| 1 | 2026-06-24 | 1 | @arch-team | approved | 回溯归档；内容以当前 HEAD 代码为准，纠正 F_42 关于 isolation 的过时表述并标注 call_signature 缺口 |

## 12. 实现记录与偏差

### 实际实现
工具描述重写并对标 CC 逐节（16 节，cn ~6097 / en ~10433 字符），删除 `leader_swarmflow.md` section
及其装配链；首批加入 `script`/`name`/`resume_id` 参数，后续接通内联脚本与运行控制（见 §4.2）；`agent()`
加 `isolation`/`agent_type`（经 options 白名单）；`parallel`/`pipeline` 单次扇出 ≤4096 显式报错；
会话原语调优参数收进 options bag。

### 与设计的偏差
- **与 F_42 文档不一致（以代码为准）**：F_42 称 `isolation='worktree'` 执行层未实现，**代码里它已
  真正创建/收尾 git worktree**。`agent_type` 与预算的未实现判断属于初版；当前执行边界见 §4.3 及其专题设计链接。
- **隔离缓存缺口已修复**：原签名未区分 worktree 隔离，恢复时可能复用未隔离结果。后续实施已区分显式隔离调用，并保留无隔离缓存的兼容性。
- options bag 收口作为独立 `refactor(swarm)`（`c5fa41c2`）落地。

### 链接
- [F_20261107_1732_agent-teams-swarmflow-agent-worktree-isolation](../../../features/agent_teams/F_39_swarmflow-agent-worktree-isolation.md) 对应 SwarmFlow agent() 的 worktree 隔离及其生命周期；通用成员 worktree 能力为依赖。
- [F_48 内联脚本执行（F_20261107_1732_agent-teams-swarmflow-inline-script-execution）](../../../features/agent_teams/F_48_swarmflow-inline-script-execution.md) 是 §4.2 内联脚本入口的直接实施记录，覆盖源码落盘、磁盘加载复用和启动回执。F 保留当时的 `script.py` 路径，现行快照按 `run_id` 分开保存。
- [F_34 脚本导入别名](../../../features/agent_teams/F_34_swarmflow-import-alias-simplification.md) 对应 §4.2 的进程级别名注册与脚本导入。
- [F_96「决策」第 3 项](../../../features/agent_teams/F_96_swarmflow-worker-name-stability-and-isolation-sig.md#决策) 记录隔离选项进入调用签名的缓存修复。Worker 命名与 worktree 复用作为[中断恢复 D §4.6](../D_20260608_swarmflow-durable-run-recovery/design.md#46-恢复入口与运行记录)的背景。
- 原始特性记录：`agent-core` 仓 [F_20261107_1732_agent-teams-swarmflow-tool-claude-code-alignment](../../../features/agent_teams/F_42_swarmflow-tool-claude-code-alignment.md)，规约 `S_18`（CC 对齐
  参数、单次扇出上限段）。本特性 footer 用 `Refs: #1047`。
- 关键代码：`workflow/tool_swarmflow.py`（参数 + invoke）、`workflow/engine/primitives.py`
  （`_ENGINE_OPTIONS`/`_MAX_FANOUT`）、`workflow/backends/team_worker_backend.py` + `worktree.py`
  （isolation 真实实现）、`tools/locales/descs/{cn,en}/swarmflow.md`（描述）。
- commits 见 frontmatter `implementation.commits`。

### 遗留与后续
- 具名 `name` 仍未接通脚本执行。
- `agent_type` 的现行准入、原生与外部 CLI 派发以及缓存签名见[三方 Agent 接入 D §4.3.2](../D_20260918_swarmflow-tool-search-and-agent-type/design.md#432-agent-core-侧接口变更)。原未实现判断保留为历史摘录。
- 两层预算的现行检查顺序、用量与缓存重计量见[双层 Budget D](../D_20260814_swarmflow-dual-layer-budget/design.md)；耗尽后的 pause、seal 和续跑边界见[中断恢复 D §4.6](../D_20260608_swarmflow-durable-run-recovery/design.md#46-恢复入口与运行记录)。
- 原语 docstring 未逐一补全（工具描述已自包含核心）。

## 13. 参考与关联设计

- SDD-0002（有状态会话）：会话 options 白名单同源。
- SDD-0003（中断恢复）：journal 续跑和 `META["name"]` 规则的设计依据。当前工具入口见 §4.2。
- SDD-0004（嵌套加固）：`parallel`/`pipeline` 扇出上限、嵌套 `workflow()`。
- SDD-0006（异步工具管控框架）：脚本启动和 `resume_id` 运行控制依赖异步工具执行框架。
- 原始特性记录：`agent-core` 仓 `F_42` / `S_18`。

### 关联设计补充

- [SwarmFlow 编排与单次 Worker 执行](../D_orchestration-and-worker/design.md)。

## 历史正文摘录（2026-11-19 校准前）

以下逐段保留本次替换前的正文，供追溯原方案及当时的代码判断。现行规则见前文；原有评审、提交及验证记录沿用原位置。

<details>
<summary>查看替换前原文</summary>

`````markdown
- `agent_type` 执行层未实现（backend 不读）。
`````

`````markdown
- 预算硬天花板未实现（当前软计数 + 脚本自检）。
`````

</details>


## 本轮校准前正文摘录（2026-11-19）

以下保留本轮替换前的原句及代码示意；其时间、异常名称和实现判断属于原设计基线。现行行为以前文校准说明及所链接代码为准，原评审与验证记录保持原位。

<details>
<summary>查看本轮替换前原文</summary>

`````markdown
# parallel(thunks) / pipeline(items) 入口校验 len > _MAX_FANOUT 即 raise WorkflowError
`````

`````markdown
- **选择：** `parallel`/`pipeline` 超 4096 抛 `WorkflowError`。
`````

`````markdown
  不报错）；`parallel`/`pipeline` 传 4097 抛 `WorkflowError`，4096 通过。
`````

`````markdown
- 扇出超限的 `WorkflowError` 计数（显式报错而非静默截断）。
`````

</details>


## 历史原文：P1 现行规则校准前

<details>
<summary>查看校准前原文</summary>

以下按原行保留本次校准涉及的旧表述，记录当时的方案与资料状态；现行规则见上文。原有实施、评审和验证记录保持原样，不补写审批或验收事实。

原文片段 1：

`````markdown
**非目标**
`````

原文片段 2：

`````markdown
- 首批对齐仅接通 `script_path`。内联 `script` 及运行控制由后续迭代接入，现状见 §4.2；具名 `name` 仍未接通。
- 不实现 `agent_type` 的执行（参数接受但 backend 不读）。
- 不实现预算的引擎硬拦截（描述按硬天花板写，执行仍是软计数 + 脚本自检）。
`````

原文片段 3：

`````markdown
提示词从三处收敛到一处；接口表面对齐 CC、但执行能力分"真接通"和"占位"两档：
`````

原文片段 4：

`````markdown
_ENGINE_OPTIONS = frozenset({"label", "phase", "schema", "model", "timeout", "isolation", "agent_type"})
`````

原文片段 5：

`````markdown
> - `agent_type` —— **仍是占位**：进白名单、不报错，但 backend 从不读取，对执行零影响。
`````

原文片段 6：

`````markdown
`budget_total` 字段存在、`tokens_spent` 在每次 agent 调用后累加，`budget.spent()/remaining()` 读数
正确——但 `agent()` 执行路径里**没有**"超预算就 raise"的硬拦截。它是**软计数 + 脚本自检**。描述里
诚实写了：`（注：调用前硬拦截实现推进中，当前为计数 + 脚本自检。）`。另有 `spawn_limit`（默认
1000）是 agent 总次数上限，与 token 预算是两个独立机制。并发上限是 `max(1, min(16, CPU核数-2))`。
`````

原文片段 7：

`````markdown
  - `agent_type`（接口就位、执行推进中）。
`````

原文片段 8：

`````markdown
| `_ENGINE_OPTIONS` | 7 键 | + backend `KNOWN_OPTIONS`；未知键 fail-fast |
`````

原文片段 9：

`````markdown
  提示词就位"的本轮范围。
`````

原文片段 10：

`````markdown
- [ ] 预算硬拦截何时实现？
`````

原文片段 11：

`````markdown
  真正创建/收尾 git worktree**；仅 `agent_type` 仍是占位、`budget` 仍是软计数。
`````

</details>


## 历史原文：P1 复核前的并发与可用性表述

<details>
<summary>查看本次复核前原文</summary>

以下原句保留历史表述，现行含义以上文为准。

`````markdown
- **Availability 标注（描述原文片段）**：
`````

`````markdown
| 并发上限 | `max(1, min(16, CPU-2))` | 同时在跑的 agent 数 |
`````

</details>
