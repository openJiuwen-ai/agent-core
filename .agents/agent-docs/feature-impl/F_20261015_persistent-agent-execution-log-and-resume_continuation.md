---
title: F_20 Persistent Agent 崩溃续做与非确认暂停后继续：实施与决策记录
id: F_20261107_1732_persistent-agent-continuation
type: F
author: LasVie
author_note: 按 Git 最早可追溯的文档创建提交署名；保留正文原责任人、确认及验证记录，不代表代码 owner
modules:
- persistent-agent
legacy_module_refs:
- openjiuwen/harness/persistent_agent
files:
- openjiuwen/harness/persistent_agent/execution/continuation.py
- openjiuwen/harness/persistent_agent/execution/seams.py
- openjiuwen/harness/persistent_agent/execution/entries.py
- tests/unit_tests/harness/persistent_agent/test_continuation.py
designs:
- D-20261106-1713-persistent-agent-execution-log-and-continuation
design_note: 当前按独立目标归属本专题，首次归并标识及拆分沿革见正文；本次从本记录原文显式提取目标方案并建立当前整理关联；不表示原阶段已有该 D 或获得整体审批，原关联保存在
  legacy_designs / legacy_design_note
legacy_title: 崩溃续做与非确认暂停后继续设计方案
legacy_filename: F_20_continuation.md
legacy_designs: null
legacy_design_note: 历史设计关联待核实，不等同于没有关联设计；保留正文原架构及计划引用
legacy_files: []
legacy_id: F_20_continuation
legacy_number: F_20
renamed_at: '2026-11-07T17:32:37+08:00'
id_time_basis: normalization
path_topic: persistent-agent-execution-log-and-resume_continuation
legacy_path: openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md
migration_source: openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md
migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
migration_blob: 8e19420aef6d44c9251dacf2711bc84c23ed1b5c
migration_sha256: caeeb04f4927f4803fa6d5d2cf3b2cf783c5078c122f12b63ae3572750eb8d59
path_date: '2026-10-15'
path_date_note: 原稿 openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
---

# 崩溃续做与非确认暂停后继续设计方案

## 1. 元信息

| 项 | 值 |
| --- | --- |
| 建档日期 | 2026-10-15 |
| 最近修订日期 | 2026-10-22 |
| 范围 | agent-core `openjiuwen/harness/persistent_agent`：带 `recovery_ref` 的续做；加载最新会话状态记录后处理过期中断现场；沿执行链读取日志快照（复用 PA-17）；追加续做执行头、续做材料、续做规则、原任务输入与继续指示；续做时的参与判断与文件登记范围；日志预览与按事件查询；最终请求接缝与预算准入时点；续做开放条件。PA-18 的容量检查与正式入口的容量配置校验已于 2026-10-19 移除。不含 AgentServer 的触发、调度、前序关系的保存与恢复引用选择，不含按 execution_id 查询归档（PA-12），不含自动换窗（PA-11），不含正常确认恢复适配（PA-09） |
| 方案成熟度 | 已确认：Q-01～Q-09、D-06、D-08、D-09 与 D-10 方案 A；开发者 2026-10-16 明确三项决定：装配阶段暂不单独计数、每页固定 6000 字符、新任务与正常确认恢复也必须配置容量检查。开发者 2026-10-19 决定移除 PA-18 的容量检查：Q-06、D-09 的容量部分及第一、第三项决定撤销，D-09 的 core 接缝与预算准入时点保留。开发者 2026-10-21 确认 D-08 改为日志快照、事件预览与按事件分页，替代分层摘要与游标分页 |
| 计划条目 | [开发计划](../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) PA-18 |
| 负责人 | Song Haoran |
| 状态 | 进行中：续做组件已实现并通过组件验证；2026-10-19 按开发者决定移除 PA-18 的容量检查与正式入口的容量配置要求，已有组件验证。正式入口按 D-10 继续拒绝续做（等待 PA-12 按 execution_id 查询归档）；core 接缝（现用于换窗处理与预算准入）待 core 维护者评审；AgentServer 联调与 M2c 未做 |
| 设计依据 | [架构设计](../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-architecture.md) §3.4 第 9、13 条，§4.4 窗口组装表，§5.2.4，§8.3；[S_05](../../../openjiuwen/harness/persistent_agent/docs/specs/S_05_confirmation-and-continuation.md) 第 4.4、5.3 节；[S_02](../../../openjiuwen/harness/persistent_agent/docs/specs/S_02_events-and-result-handoff.md) 第 4.3 节；[S_03](../../../openjiuwen/harness/persistent_agent/docs/specs/S_03_context-and-windows.md) |
| 关联 feature | [F_05](F_20261008_persistent-agent-execution-and-confirmation_execution-entries.md)（入口）；[F_06](F_20261009_persistent-agent-execution-context_window-assembly.md)（窗口组装）；[F_07](F_20261009_persistent-agent-group-participation_group-participation.md)（参与判断）；[F_15](F_20261010_persistent-agent-workspace-and-tool-effects_tool-intent-before-side-effect.md)（意图记账）；[F_17](F_20261013_persistent-agent-execution-context_session-state-record.md)（会话状态记录与补位）；[F_18](F_20261014_persistent-agent-result-handoff_output-handoff.md)（文件登记，D-12 按本文 Q-03 修订）；[F_19](F_20261015_persistent-agent-execution-log-and-resume_execution-log-record.md)（执行日志快照，PA-17） |
| 验证摘要 | 最新项目工作区落地：859 passed；扩大回归 8535 passed / 128 skipped；make check 通过；Swarm 基线与补丁的 158 项结果一致（3 项既有失败），详见第 8.2.6 节。以下保留历史：2026-10-22 第三轮审阅修复：PA 包与 core 接缝 857 passed；扩大回归 8533 passed / 128 skipped；18 项变异均被发现，见第 8.2.5 节。2026-10-21 日志快照与按事件查询：PA 包与 core 接缝 848 passed；扩大回归 8524 passed / 128 skipped；13 项变异均被发现；改动文件的 Ruff、格式、codespell 通过，Pylint / mypy 无新增诊断，见第 8.2.4 节。2026-10-19 最新主仓适配：PA 包与 core 接缝 862 passed；扩大回归 8538 passed / 128 skipped；旧构造门槛反例 4 项先红后绿；改动文件的 Ruff、格式、codespell 通过，Pylint / mypy 无新增诊断，348 处本地链接与 15 段 Mermaid 语法检查通过，见第 8.2.3 节。第 8.2.2 节及此前验证保留各自历史基线，不替代当前验证；真实宿主联调与完整验收未完成 |
| Refs | 未关联 issue / PR |

## 2. 背景、目标与范围

### 2.1 背景与问题

崩溃、入口异常中断（架构 §3.4 第 13 条）及非确认暂停（stopped、budget_denied、context_unfit、error）之后，原 Request 只能靠“最新窗口 + 执行日志 + 续做规则”继续。PA-17 提供单次执行的日志快照 `read_snapshot(context, execution_id)`（2026-10-21 起，替代原整理接口），本特性负责把它接到续做流程中，并在连续中断时沿执行链找回更早执行的未决写操作。

### 2.2 目标与关键场景

| 场景 / 触发条件 | 之前 | 目标行为 |
| --- | --- | --- |
| 服务端以原 Request、新 execution_id 和 `recovery_ref` 调用执行入口 | 拒绝 | 组件：加载最新记录，沿执行链读日志，追加续做材料，由模型判断进度后决定查证、询问、结束或继续；正式入口在 D-10 的条件满足前仍拒绝 |
| 最新记录是本 Request 的等待确认现场（确认恢复后崩溃） | 拒绝 | 为悬空调用补 PA-10 默认补位，清除中断状态，保留会话授权；原生不会重放旧调用 |
| 最新记录是另一 Request 的等待确认现场 | 拒绝 | 仍拒绝，不清除别人的现场 |
| 连续中断（续做本身又中断） | 不支持 | 沿 AgentServer 保存的前序关系追溯，按因果顺序列出各次执行，找回更早的未决写操作 |
| 前序关系读不到、不合规或达到追溯上限 | 不支持 | 停止追溯并写明更早执行未知或未查完，已读到的日志照常使用 |
| 日志读不到或为空 | 拒绝 | 照常续做，材料中写明记录缺失；是否询问发起人由模型判断 |
| 有继续指示 | 拒绝 | 追加在原任务输入之后 |
| 群消息 Request 续做 | 拒绝 | 不重新做参与判断 |
| 续做前登记过、尚未交出的文件 | — | 不自动交出，只作依据；续做中重新登记的文件照常交出 |
| `recovery_ref` 不是合法标识 | 拒绝 | 在任何事件之前校验拒绝 |

### 2.3 本次范围与非目标

- 本次包含：入口参数校验与开放门禁、过期现场处理、执行链追溯、日志快照接入、续做执行头 / 续做材料 / 规则 / 任务输入、续做中的参与判断与文件登记范围；日志预览与按事件查询工具（D-08）、最终请求接缝与预算准入时点（D-09；容量检查 2026-10-19 移除）。
- 本次不包含：模型容量检查（2026-10-19 移除，见 D-09）；服务端的续做触发、调度、停止事实、前序关系的保存与恢复引用选择（AgentServer）；按 execution_id 查询归档（PA-12）；自动换窗（PA-11）；正常确认恢复（PA-09）；群消息读取（PA-23）与知识导航（PA-13）的接入。

## 3. 设计约束、假设与待决问题

- **已确认约束：**
  - 续做沿用原 Request、原 Spec 与原任务输入，新的 execution_id，`recovery_ref` 指向该任务最近一次待接续的 Execution；不新增 continuation 字段（架构 §5.2.4、计划 PA-18）。
  - 加载 Session 最新会话状态记录；中间执行过其他任务时也加载最新的，不回退旧窗口。
  - 补位只修复上下文，不记成 `tool.completed`，不代表工具成功或失败。正常确认恢复保留中断现场，不做续做清理。
  - 所有续做都读日志，即使窗口保存成功。
  - 续做执行头沿用 F_06 格式：`类型：续做`，增加 `recovery_ref：<execution_id>` 字段。
  - 校验拒绝即使晚于 `execution.started`，服务端也不续做；运行异常会被当作崩溃中断再次续做（架构 §3.4 第 13 条、F_06）。
- **已确认的问题（开发者 2026-10-16）：**
  - **Q-01 执行链：** AgentServer 创建 Execution 时、派发前可靠保存前序关系，覆盖确认恢复、崩溃续做与非确认暂停后继续，限于同一 Session、同一 Request。PA-18 沿前序关系追溯，逐次核对归属，调用 PA-17 整理日志；关联断裂、日志缺失或查询未完成时明确标注未知，不推断操作未执行，不宣称取得了完整进度。前序关系是执行元数据，不能只依赖允许缺失的 `execution.started`。接口与约束见 D-06。
  - **Q-02：** 续做跳过群消息参与判断，沿用已受理的原任务。发起续做不意味着必须继续操作，由模型判断任务是否已结束、是否需要查证或询问、是否还需执行操作。
  - **Q-03：** 文件登记从“最后一个结束标记或执行头之后”扫描。新任务、崩溃续做及非确认暂停后继续开启新的登记范围，旧登记只作参考；正常确认恢复沿用本确认链的有效登记；换窗须保留本确认链的有效登记，并确保它们仍位于扫描范围内。
  - **Q-04：** 程序自动提供关键进度、已有成果、所有未决写操作的必要信息，以及记录缺失或不完整的提示；模型需要核实细节时，通过受控工具读取详细日志，仅限当前 Session、当前 Request。续做规则与进度摘要放入临时背景，结束时删除；先处理旧中断现场，再追加续做材料。
  - **Q-05：** 采用 D-10 方案 A。
  - **Q-06 容量（2026-10-19 撤销）：** 原方向为 PA-06、PA-11、PA-18 共用计数与判断规则，每次模型调用在最终请求装配后、预算准入前检查容量，超限或容量未知时阻断调用。开发者 2026-10-19 决定移除 PA-18 的容量检查：应用端使用不同模型，context window 各不相同，部分模型的上限未知，无法为所有正式执行配置。PA-18 不再计数或按容量阻断；模型容量只由启用 window_management 的 PA-11 使用。见 D-09。
  - **Q-07：** 复用 `patch_stopped_calls(messages)`，默认文案“结果未取得，实际效果需核实”与 `stopped_tool_placeholder` 标记；不增加 `text` 参数。
  - **Q-08：** 加载记录并核对等待现场归属（属于其他 Request 即拒绝）→ 补位 → 写回消息、清除 `__react_agent_interruption__`、清空 waiting，保留会话授权与群消息游标 → 追加续做材料。
  - **Q-09：** 不设“日志缺失就必须先询问”的程序门禁；是否询问由模型判断，但未决写操作仍须先查证、不能盲目重做。
- **实现中发现的问题与处理（开发者 2026-10-16 审阅）：**
  - **装配阶段暂不单独计数（2026-10-16 确认，2026-10-19 随容量检查移除失效）：** PA-18 不再计数。
  - **每页字符上限（已确认）：** 保留 `PAGE_MAX_CHARS = 6000`，暂不新增配置。它是 `read_execution_record` 完整返回 JSON 的字符上限，不是 token 容量保证。以后有实际需求再支持更小的页。
  - **计数正确性（已修复；2026-10-19 起只适用于 PA-11 使用的 `capacity.py`）：** 审阅复现两点：计数器自报 `estimated=True` 的结果仍被接受；实际的 `TiktokenCounter("gpt-4")` 把普通文本中的长 data URL 替换为短占位后计数（32 tokens，未替换时 63030 tokens），而模型收到的是原文。修复见 D-09“计数可靠性”。
- **三项决定的实施状态（开发者 2026-10-16 确认，2026-10-19 部分撤销）：**
  - **装配阶段：** 2026-10-19 随容量检查移除失效。
  - **分页：** 保持完整返回 JSON 上限 6000 字符，暂不增加配置；字符上限不是 token 容量保证。
  - **正式入口容量配置：** 2026-10-19 撤销。正式 execute / resume 不再要求容量配置；入口门禁与对应拒绝用例已删除，改为验证没有容量配置时新任务与续做都能执行（PA-18-V-30）。
  - 实现与实际验证见第 8.2 节，真实宿主与 M2c 验收仍未完成。

## 4. 总体方案与设计取舍

### 4.1 方案概览

```mermaid
flowchart TD
    A["execute_persistent_request<br/>带 recovery_ref"] --> V{"recovery_ref 是合法标识？"}
    V -- "否" --> X["校验拒绝，不记任何事件"]
    V -- "是" --> O{"续做已开放？<br/>接入条件、read_execution_link、追溯上限"}
    O -- "否" --> Y["配置拒绝，不记任何事件"]
    O -- "是" --> S["execution.started<br/>（群消息不做参与判断）"]
    S --> L["加载最新会话状态记录"]
    L --> W{"等待确认现场？"}
    W -- "属于其他 Request" --> R["校验拒绝"]
    W -- "属于本 Request" --> C["PA-10 默认补位、清除中断状态<br/>清空 waiting，保留会话授权与游标"]
    W -- "无" --> G
    C --> G["沿前序关系追溯执行链<br/>逐次核对归属并读取日志（PA-17）"]
    G --> H["追加：续做执行头 → 群消息背景 → 续做材料与规则 → 原任务输入（含继续指示）"]
    H --> N["原生调用：模型判断进度后决定查证、询问、结束或继续"]
    N --> F["收尾：交出候选（续做执行头之后的登记）→ 保存记录（删除临时背景）→ 结束事件"]
```

### 4.2 关键决策

#### D-01 入口接受续做的参数校验（已实现）

- `recovery_ref` 按协议 `Identifier` 严格校验（字符串、1～512 字符、不含空白与控制字符），不合法时在任何事件之前抛 `DEEPAGENT_CONTEXT_PARAM_ERROR`。`ExecutionContext` 本身只检查非空字符串，PA-17 对非标识会抛参数错误；放到运行中才发现，会在 `execution.started` 之后抛出，服务端可能按崩溃再次续做。
- `continue_instruction` 仍只能随 `recovery_ref` 出现。
- 群消息、知识导航的接入门禁不变。正式入口是否开放见 D-10。

#### D-02 过期中断现场（Q-07、Q-08，已实现）

- 加载记录后，等待现场所属 Request 与本次不同则校验拒绝，不改窗口、不保存；相同则用 `patch_stopped_calls(messages)` 为缺结果的调用补位，已有真实结果不变；把补齐后的消息写回 Session，`__react_agent_interruption__` 置空（与原生 `_clear_interruption_state` 写法相同），返回不带 waiting 的加载结果；`__interrupt_auto_confirm__` 与群消息游标保留。
- 补位不产生 `tool.completed`。之后窗口组装的兜底检查（等待现场、未配对调用）照常执行。
- 非等待记录不需要处理：PA-10 加载时已为 stopped / cancelled / error 结局补位，其他结局有未配对调用即为无效记录。

#### D-03 执行日志与记录缺失（Q-09，已实现；2026-10-21 改用快照）

- 每个被追溯的执行调用一次 `read_snapshot(context, execution_id)`（F_19），快照存入本次执行的 `ExecutionControl.log_snapshots`，其预览放进续做材料（D-08）。
- 快照不可用时照常续做；记录说明写明 `usable: false` 与原因，续做规则 6 说明不能据此认为操作没有执行。不另加“必须先询问”的规则。
- `window.switched` 原样出现在预览中（F_19 D-06）；按 execution_id 查询归档待 PA-12（D-10）。

#### D-04 窗口组装与续做规则（Q-02、Q-04、Q-08，已实现）

- 执行头：`【本次执行】类型：续做；request_id：…；execution_id：…；recovery_ref：<id>；来源：…`，其余字段与新任务相同。结束时保留。
- 临时背景：先放最近群消息（与新任务相同），再放续做材料与续做规则，一条消息，标记为临时背景，结束时删除。续做材料依次为：说明行、执行链（如“execution-0（首次执行） → execution-1（确认恢复） → execution-2（续做） → execution-3（本次续做）”）、追溯停止的说明（如有）、按因果顺序的各次日志预览。
- 任务输入：原任务正文；有继续指示时追加“\n\n【继续指示】<指示>”。任务输入放在最后，不加标记，结束时保留。
- 续做规则：

```text
【续做规则】
1. 续做不等于必须继续操作。先根据窗口、上面的执行记录和归档判断原任务是否已经完成，再决定查证、询问、结束还是继续必要的工作；期间可能执行过其他任务，文件和外部状态可能已经变化。
2. 记录中已成功的步骤不要重做；只读步骤不确定时可以重新读取。
3. 写操作先看 tool.intent，再按 operation_id 与 tool_call_id 找对应的 tool.completed。没有对应结果、结果的 status 为 unknown 或 failed、同一 operation_id 有多条意图，或结果的 tool_call_id、tool_name 与意图不一致时，都不能认定已经完成：先查证实际效果（读取文件状态、查询外部系统），不能直接重做；查不清时可以询问发起人。
4. 工具结果为“结果未取得，实际效果需核实”的调用，是执行中途结束或中断后补上的说明，不代表成功或失败；结合执行记录和实际状态查证，不能认定操作失败，也不能直接重做。
5. 已经产出最终结果的，直接整理交出，不重新生成。以前登记的待交出文件不会自动交出；确认仍需交付时重新登记。结束记录（execution.paused、execution.final）的 output_refs 引用的候选由服务端负责投递，引用不代表已经送达；未被结束记录引用的候选不会投递。
6. 记录说明中 usable 为 false，或有 missing_seq_ranges、skipped 时，记录缺失或不完整；ending_seqs 为空表示没有结束记录，无法据此判断执行是否已经结束；即使序号连续且有结束记录，也不代表日志完整。如实说明，不能据此认为操作没有执行，也不能当作已经掌握完整进度。
7. 上面是预览：counted_only 中的 model.completed 与 reply.delta 只给条数（reply.delta 是流式回复片段，记录不代表用户已经收到），truncated 列出的字段只保留了开头，不是完整的参数、结果或正文。需要完整内容时，用 read_execution_record 按执行 ID 读取完整记录。
```

- 各次执行用 D-08 的日志预览：先一行记录说明，再按 local_seq 逐行列出事件 JSON。规则 3 说明怎样核对写操作，规则 5 说明候选引用，规则 6、7 说明怎样理解不可用、缺口、结束记录、跳过、只计数与截断（2026-10-21 修订）。

#### D-05 续做中的参与判断与收尾（Q-02，已实现）

- 群消息续做不做参与判断：`execution.started` 不带 `decision_event_id`。
- 收尾与新任务相同：交出候选 → 保存记录 → 结束事件。临时背景在保存时删除；执行头、补位结果与任务输入保留。

#### D-06 执行链追溯（Q-01，已实现）

- **接口：** `CommitPort` 上的可选方法 `read_execution_link(execution, execution_id) -> ExecutionLink`（协议 `ExecutionLinkPort`），只读，同一 Session、同一 Request，失败抛异常。`ExecutionLink` 含四项归属（namespace_id、agent_id、session_id、request_id）、`execution_id`、`predecessor_id`（可为空）与 `relation`（`first` / `confirmation_resume` / `continuation`）。模型校验：`first` 必须没有前序，其他关系必须有前序；不能以自身为前序。AgentServer 在派发前保存，不从事件推出。
- **可用性：** 构造时不检查该方法，既有宿主、新任务和构造路径不受影响；续做开放时（D-10）在任何事件之前检查宿主提供了它，否则配置拒绝。
- **追溯：** 从 `recovery_ref` 开始，每一步先读该执行的日志，再读它的链接：核对四项归属与目标 execution_id；沿 `predecessor_id` 继续，直到没有前序。
  - 链接读取失败、不合规或归属不符：只停止继续追溯，已读到的日志照常使用（包括该执行自己的日志），写明“无法确认 X 之前是否还有执行（类别），更早的执行未读取”。
  - 前序指向本次执行或已读过的执行（循环）：停止追溯，写明“停止追溯；更早的执行无法确认”。
  - 某次日志缺失而链接有效：写明该次记录缺失，继续向前。
  - 达到追溯上限：写明“更早执行未查完：已读取 N 次执行（追溯上限），Y 及更早的执行未读取”，不当作链首。
- **展示：** 按执行链的因果顺序（最早的在前）排列，不依赖时间戳；执行链行列出每次执行与前一次的关系。
- **追溯上限：** `PersistentAgentSpec.continuation_chain_limit`（正整数，默认 `None`）。具体数值由运行环境配置，不写死；续做开放时未配置即配置拒绝。新增字段改变 Spec 指纹，与 PA-08 新增 `share_file_max_bytes` 时相同。
- **诊断：** 只记类别与定位身份；链接读取失败记 warning，不合规或归属不符记 error。
- **待联调：** AgentServer 的保存与查询须真实联调验证。

#### D-07 续做后的文件登记范围（Q-03，已实现）

- `handoff.rebuild_registrations` 扫描最后一个结束标记或执行头之后的消息。新任务的执行头紧跟在结束标记之后，范围不变；确认恢复不追加执行头，仍沿用本确认链的登记；续做从续做执行头开始，此前的登记只作依据。续做之后再等待确认、再恢复时，范围仍从续做执行头开始。
- 换窗（PA-11）须把本确认链的有效登记依据（调用与成功结果）放在新窗中最后一个结束标记或执行头之后，否则收尾会漏交；已写入计划 PA-11 验收，需告知 PA-11 负责人。
- 同步修订 F_18 D-12 与 S_04。

#### D-08 日志快照、预览与按事件查询（2026-10-21 修订，已实现）

- **快照：** 续做开始时，每个被追溯的执行只读一次日志、逐条校验后形成快照（F_19 D-02），存入本次执行的 `ExecutionControl.log_snapshots`；自动注入的预览与查询工具共用这些快照，翻页时不重新读取，执行结束随控制状态释放。快照不含之后才落盘的事件；普通事件可能迟到（S_02 第 4.3 节），之后的续做会重新读取。
- **自动注入：** 各次执行的预览（F_19 D-05）：记录说明后逐行列出事件；`model.completed` 与 `reply.delta` 只计数，超过 2000 字的字符串只保留开头并在 `truncated` 中列出 JSON 路径。工具意图与结果、候选、结局、结论与换窗事件都在预览中，模型不会因为没翻页而误以为没有结果。
- **工具声明：** `read_execution_record` 在配置了 `continuation_chain_limit` 的 Spec 下为每个 Execution 声明（新任务、确认恢复与续做都一样），工具定义由 Spec 固定、所有 Execution 相同（架构 §4.4.3）。只回答本次续做建立了快照的执行；不是续做时返回“不可用”。已在 PA-15 只读名单中。
- **分页契约（2026-10-22 按审阅修订）：**
  1. 完整记录是若干行：记录说明为第 0 行，其后为各条事件（local_seq 从 1 起），由 F_19 的 `record_lines` 给出。
  2. 参数只有 `execution_id`、可选的 `after_seq` 与 `offset`；声明为 `additionalProperties: false`。其他参数（包括旧的 `cursor`）与显式 `null` 都按 `invalid_arguments` 拒绝，不当作缺省，避免悄悄返回首页。
  3. `after_seq` 是最后一行已经完整读完的序号：不填表示从记录说明开始，填 0 表示记录说明已读完。`offset` 大于 0 时，表示正在读取下一行 JSON 的字符位置；`offset` 超出下一行长度、或后面已没有行却给了 `offset`，返回 `cursor_position`。
  4. 记录说明整行放在 `log` 中，事件整行放在 `events` 中，按 local_seq 排列。任何一行超过一页时（包括记录说明：缺口很多或身份字段很长时可能超过一页），放在 `part` 中并独占这一页：`local_seq`（记录说明为 0）、`from`、`to`、`length` 与 `text`，同一行的各段按 `from` 顺序拼接即为它的 JSON。
  5. 每页都带 `execution_id` 与 `encoding`。`next` 为下一页位置：还没读完记录说明时只有 `offset`，之后为 `after_seq` 与 `offset`，读完时为空；调用方原样回传。每页都会前进，不返回空页卡住；`after_seq` 超过最后一行且没有 `offset` 时返回空的 `events` 与空的 `next`。
  6. 页大小按返回 JSON 的总长计算（记录说明、事件、分段、位置与其他字段都计入，含转义），位置按本快照可能的最长值预留，上限 `PAGE_MAX_CHARS = 6000`；连一段都放不下时返回 `page_too_small`。
- **替代的旧契约：** 2026-10-16 的 `detail="brief"` 分层摘要、`record_blocks`、按条目与字符偏移的不透明游标、版本校验值与 `reset`，以及 `ExecutionControl.verified_chain`，均由本条替代。

#### D-09 最终请求接缝与预算准入（容量检查 2026-10-19 移除）

- **撤销（开发者 2026-10-19）：** 移除 PA-18 的容量检查。原因：应用端使用不同模型，context window 各不相同，部分模型的上限未知，无法为所有正式执行配置容量。删除：`PersistentModelCallRail` 对最终请求的计数及 `paused(context_unfit)` / `paused(error)` 暂停；正式 execute / resume 的容量配置要求（`_require_supported_modes`）；续做开放条件中的容量检查；模型 Rail 的 `spec` 参数。请求能否放下由模型服务判断，PA-18 不预先阻断。原配置、可用输入与计数可靠性规则见第 10 节的历史记录。
- **保留的 core 接缝（`react_agent.py`）：** `ReActAgent.set_final_request_check(check)` 按实例注入，默认 `None`、行为不变。`_railed_model_call` 在最终系统提示、窗口消息与工具定义写入 `ctx.inputs` 之后、调用模型之前调用 `check(ctx)`：返回 `None` 放行；返回结果字典即以该结果结束本轮（与 force-finish 结果相同的通道），不是异常，不进入 Rail 重试或 `_recover_from_model_exception`。PA-11 在其上增加了重建最终请求的能力。core 只提供通用的“允许调用 / 提前结束”，不引入 Persistent 的类型或暂停原因；取消照常传播。需 core 维护者评审。
- **保留的 Persistent 最终检查（`PersistentModelCallRail.check_final_request`）：** 在 `before_invoke` 为本实例注入；顺序为最终请求 → 换窗处理（启用 `window_management` 时，PA-11）→ 预算准入 → 模型调用。预算准入在这里，`before_model_call` 只保留停止检查；准入拒绝返回 `paused(budget_denied)`，不调用模型。
- **计数复用与兼容字段：** PA-11 通过 `execution/capacity.py::count_request` 复用上下文引擎压缩器的用量感知计数和估算回退；窗口阈值使用 `floor(context_window × 80%)`，见 [F_11](F_20261013_persistent-agent-execution-context_window-management.md)。`capacity_limits`、`CapacityLimits` 仅保留为内部兼容辅助，不再由正式入口或构造调用。Spec 的 `model_input_limit_tokens`、`capacity_safety_margin_tokens` 默认 `None`，可选保留旧值及指纹，不参与执行准入或换窗判断；启用 `window_management` 也不要求旧四项容量配置。`context_engine_config` 的类型还原与 tokenizer 配置保留（PA-18-V-27）。
- **对 PA-11 的影响：** 首次模型调用没有已完成的 ReAct 轮次，不触发容量兜底；之后在完整工具批次和逐轮 checkpoint 的安全边界上，对下一次最终请求按上下文引擎策略计数并比较 80% 阈值。换窗提交仍只在安全边界进行。具体计数与估算回退规则见 [F_11](F_20261013_persistent-agent-execution-context_window-management.md)。

#### D-10 开放范围（方案 A，已实现）

- 正式入口继续拒绝带 `recovery_ref` 的执行：`seams.continuation_support(context)` 在 PA-12 按 execution_id 查询归档接入前抛 `DEEPAGENT_CONFIG_PARAM_ERROR`，在任何事件之前。执行链（D-06）已接入，开放后入口还在任何事件之前检查宿主提供 `read_execution_link`、Spec 配置了 `continuation_chain_limit`。
- 组件通过内部接缝打开门禁，用替身验证；在 M2c 与其他条件一起放行。这些是新增条件，不替代 M2c 原有的确认恢复、生命周期、记账和宿主验收要求。
- 不选方案 B（PA-11 换窗接入前先开放）：需要额外维护“换窗能力变化后自动关闭续做”的联动状态，收益不足。

### 4.3 替代方案与排除理由

| 候选 / 关联决策 | 候选目的与关键差异 | 拒绝或暂缓原因 | 重新评估条件 |
| --- | --- | --- | --- |
| R-01 / D-02 让原生按中断状态恢复旧调用 | 少一步处理 | 会话已记住的授权可能让旧写调用直接放行，日志中的“先查证”来不及生效（架构 §5.2.4） | 无 |
| R-02 / D-02 续做时只清中断状态，不补位 | 改动更少 | 工具调用没有结果就追加消息，模型 API 会拒绝 | 无 |
| R-03 / D-02 续做专用补位文案（加 `text` 参数） | 文案直接指向执行日志 | 开发者确认复用 PA-10 默认文案与标记，由续做规则说明怎样理解补位（Q-07） | 无 |
| R-04 / D-04 续做规则写入系统提示词 | 与架构“写入提示词”字面一致 | 规则只对续做有用；改系统提示词会破坏缓存前缀（Q-04） | 无 |
| R-05 / D-05 续做时重新做参与判断 | 与新群消息一致 | 原 Execution 已受理任务，重新判断可能忽略进行中的任务（Q-02） | 无 |
| R-06 / D-03 日志缺失时要求先询问发起人 | 避免在缺少依据时继续 | 开发者确认不设程序门禁，是否询问由模型判断（Q-09） | 无 |
| R-07 / D-06 用 `execution.started` 记录接续关系并沿事件追溯 | 不需要新端口 | 开始事件是普通事件，允许缺失；前序关系须是可靠的执行元数据（Q-01） | 无 |
| R-08 / D-06 无限追溯 | 不会漏掉更早执行 | 材料容量检查控制不了此前的查询次数、耗时与内存；改为可配置上限并写明未查完 | 无 |
| R-09 / D-06 把 `read_execution_link` 列为必需端口 | 构造时即可发现缺失 | 让不使用续做的宿主、新任务和构造路径也失败；改为续做开放时检查 | 无 |
| R-10 / D-08 按序号范围分页（`start_seq`、`limit`） | 参数直观 | 先切页再关联会把页外结果误判为无结果；序号缺口可能让分页停滞；单项超长无法继续读取 | 无 |
| R-13 / D-08 只在续做执行中注册查询工具 | 非续做执行不暴露工具 | 同一 Request 从首次执行到续做时工具定义会变化，与“工具定义由 Spec 固定、所有 Execution 相同”冲突 | 无 |
| R-14 / D-09 用普通异常阻断模型调用 | 不改 core 返回通道 | 异常会进入 Rail 重试与 `_recover_from_model_exception`，可能把阻断重新放行 | 无 |
| R-11 / D-09 在 `BEFORE_MODEL_CALL` Rail 中做最终检查 | 不改 core | 该回调之后原生才生成最终请求，检查的可能不是实际输入；Rail 异常还可能被模型错误重试放行 | 无 |
| R-12 / D-10 换窗接入前先开放续做（方案 B） | 尽早可用 | 需维护换窗能力变化后自动关闭续做的联动状态 | 无 |

## 5. 详细设计

### 5.1 模块责任与关键不变量

- **CI-1 不重放：** 续做进入原生调用前，Session 中没有中断状态；旧的被拦截调用不会被原生自动执行。
- **CI-2 不伪造结果：** 补位不产生 `tool.completed`，说明只表示结果未取得、需核实。
- **CI-3 不碰别人的现场：** 等待现场属于其他 Request 时拒绝，不改窗口、不保存。
- **CI-4 先判断再行动：** 续做材料与规则在任务输入之前；记录缺失不等于没有执行；续做不等于必须继续操作。
- **CI-5 只追加：** 续做内容追加在已加载窗口之后，系统提示词与工具定义不变。
- **CI-6 不自动交出旧登记：** 续做执行头之前的登记只作依据。
- **CI-7 不冒充链首：** 追溯停止或达到上限时写明原因，不当作已经到达首次执行。

### 5.2 关键类与函数

| 名称 | 位置与变更 | 职责 |
| --- | --- | --- |
| `ReActAgent.set_final_request_check(check)`、`FinalRequestCheck` | core `single_agent/agents/react_agent.py`，新增 | 按实例注入的最终请求检查；默认关闭 |
| `ExecutionLink` | `schema/port_results.py`，新增 | 宿主保存的前序关系，校验首次执行与前序的对应 |
| `ExecutionLinkPort` | `ports.py`，新增（可选协议） | `read_execution_link(execution, execution_id)` |
| `PersistentAgentSpec` 的 `continuation_chain_limit`、`model_input_limit_tokens`、`capacity_safety_margin_tokens` | `schema/spec.py`，新增 | 追溯上限与旧容量兼容字段，默认 `None`；旧字段只保留序列化与指纹，不参与运行判断 |
| `capacity_limits`、`CapacityLimits`、`count_request` | `execution/capacity.py`，新增 | `count_request` 由 PA-11 复用；容量解析与旧上限对象只保留内部兼容，正式入口与构造不调用 |
| `PersistentModelCallRail.check_final_request` | `execution/model_rail.py`，修改 | 换窗处理后预算准入；`before_model_call` 只保留停止检查 |
| `read_snapshot`、`header`、`event_lines`、`preview` | `execution/execution_log.py`，2026-10-21 替代 `summarize_execution` / `record_blocks` | 日志快照、无损记录与注入预览（F_19） |
| `ExecutionRecordTool`、`ExecutionRecordRail`、`page` | `execution/record_tool.py`，新增；2026-10-21 改为按事件分页 | `read_execution_record` 工具、声明与分页 |
| `ExecutionControl.log_snapshots` | `execution/control.py`，2026-10-21 替代 `verified_chain` | 本次续做已核验执行的日志快照 |
| `continuation_support(context)` | `execution/seams.py`，新增 | 续做开放门禁 |
| `_require_continuation(spec, context)` | `execution/entries.py`，新增 | 续做门禁、`read_execution_link` 与追溯上限 |
| `require_recovery_ref`、`clear_stale_scene`、`continuation_background`、`continued_query` | `execution/continuation.py`，新增 | 续做步骤 |
| `ExecutionWindowAssembler(reader, *, chain_limit)`、`window_assembler(context, *, chain_limit=None)` | `execution/window_assembly.py`、`execution/seams.py`，修改 | 续做分支 |
| `rebuild_registrations` | `execution/handoff.py`，修改 | 扫描范围从最后一个结束标记或执行头开始（D-07） |
| `READ_ONLY_TOOL_ALLOWLIST` | `tools/effect_policy.py`，修改 | 加入 `read_execution_record` |

## 6. 影响面与实施设计

| 实施项 | 模块 / 文件 | 内容 | 状态 | 验证 |
| --- | --- | --- | --- | --- |
| I-01 | `execution/continuation.py`（新增） | D-01～D-04、D-06 的续做步骤 | 已实现 | PA-18-V-01～V-07、V-11～V-14 |
| I-02 | `execution/entries.py`、`execution/seams.py` | 续做门禁与入口检查；参与判断跳过（容量配置的入口校验 2026-10-19 删除） | 已实现 | V-02、V-07、V-10、V-30 |
| I-03 | `execution/window_assembly.py` | 续做分支 | 已实现 | V-01、V-03～V-06 |
| I-04 | `execution/handoff.py` | 登记扫描范围 | 已实现 | V-04、V-09、V-15 |
| I-05 | `schema/port_results.py`、`ports.py`、`schema/spec.py` | 执行链接口、追溯上限与容量字段（容量字段仅兼容保留） | 已实现 | V-10～V-13、V-27 |
| I-06 | `execution/execution_log.py`、`execution/record_tool.py`、`execution/control.py`、`tools/effect_policy.py` | 日志快照与预览（2026-10-21 替代分层摘要）、查询工具与按事件分页、只读名单 | 已实现 | V-20～V-23；F_19 PA-17-V-01～V-24 |
| I-07 | core `react_agent.py`、`execution/model_rail.py` | 最终请求检查接缝与预算准入（容量检查 2026-10-19 删除，`capacity.py` 转由 PA-11 使用） | 已实现，core 待评审 | V-18、V-24、V-25、V-30 |
| I-08 | 文档 | 本文；F_19 日志快照、无损记录与注入预览；F_18 D-12；S_01、S_02、S_03、S_04、S_05、S_07、S_08；F_05、F_06、F_15；既有架构草稿、设计概览及计划的联动内容 | 2026-10-16 已将实现、测试与配套文档同步到项目工作区；保留原有计划修改，PA-18 负责人为 Song Haoran，不新增架构决策；2026-10-19 同步移除容量检查：架构的实现状态、§5.1、§5.2.2、§6.1、§9.3 与附录 C，计划，S_01、S_03、S_05、S_07，F_05、F_06、F_11、F_19；2026-10-21 同步日志快照方案：F_19、S_02 第 4.3 节、S_03、S_05 第 5.3 节、架构的实现状态、§3.5、§5.2.4、§8.1、§8.3.3 与附录 C，计划，F_05、F_06、F_15 | 本轮文档检查见第 8.2 节 |

## 7. 兼容与迁移

已持久化的事件、会话状态记录格式与版本不变。2026-10-21 的日志快照方案改变内部读取 / 渲染接口，并改变 `read_execution_record` 的参数与返回结构：旧 `cursor` 由 `after_seq`、`offset` 替代，返回记录说明、完整事件或单行分段；旧参数被拒绝。首次省略 `after_seq` 才从记录说明开始，显式 `after_seq=0` 表示跳过说明，尚未读完说明时 `next` 仅有 `offset`；完整契约见 D-08。正式续做入口仍关闭，不涉及已开放的正式续做调用方迁移。

新增的 `ExecutionLinkPort` 是可选协议，构造不检查；新增的 Spec 字段默认 `None`；2026-10-19 起正式 execute / resume 不再要求容量配置，两个旧容量字段仅为兼容保留，仍参与指纹，但不参与运行判断；字段会改变 Spec 指纹（与 PA-08 新增 `share_file_max_bytes` 时相同）。core 接缝默认关闭，未注入时原生行为不变。Persistent 的预算准入从 `before_model_call` 移到最终请求检查，准入次数与结果不变，时点移到最终请求装配之后。配置了 `continuation_chain_limit` 的 Spec 多声明一个只读工具。新任务与确认恢复的登记范围不变。正式入口对续做仍拒绝。

## 8. 验证设计、执行记录与结论

### 8.1 验证设计与通过条件

| 验证 ID | 场景 | 通过条件 |
| --- | --- | --- |
| PA-18-V-01 | 私聊任务续做，日志有已登记无结果的写意图 | 窗口依次为已加载窗口、续做执行头、续做材料与规则、原任务输入；保存时删除续做材料，保留执行头 |
| PA-18-V-02 | `recovery_ref` 非法（含空格、换行、NUL、513 字符） | 校验拒绝，不记任何事件，不读日志 |
| PA-18-V-03 | 有继续指示 | 追加在原任务正文之后 |
| PA-18-V-04 | 最新记录是本 Request 的等待现场，等待前还登记过文件 | PA-10 默认补位，真实结果不变，中断状态清除，会话授权保留；被拦截的工具没有执行，没有 `tool.completed`；规则说明补位含义；重建登记为空，回答照常交出 |
| PA-18-V-05 | 最新记录是另一 Request 的等待现场 | 校验拒绝；窗口与记录不变 |
| PA-18-V-06 | 日志读取失败 | 照常续做；该执行的记录说明为不可用（`read_failed`），没有“必须先询问”的门禁 |
| PA-18-V-07 | 群消息 Request 续做 | 不做参与判断；顺序为执行头、群消息、续做材料、任务输入 |
| PA-18-V-08 | 新任务仍拒绝等待现场；正常确认恢复不清除现场 | 现有用例不变 |
| PA-18-V-09 | 登记扫描范围（`test_handoff.py`） | 新任务与确认恢复的范围不变；续做执行头之后重新开始 |
| PA-18-V-10 | 正式入口门禁；宿主没有 `read_execution_link`；Spec 没有追溯上限 | 均配置拒绝，不记任何事件，不读日志 |
| PA-18-V-11 | 三次执行组成的链 | 依次读取三次日志；按因果顺序展示，执行链行写明关系；最早执行的未决写意图出现在材料中 |
| PA-18-V-12 | 追溯上限小于链长 | 只读上限次数；写明更早执行未查完；不出现“首次执行” |
| PA-18-V-13 | 链接读取失败、以自身为前序、循环、指向本次执行、归属不符、返回其他执行的链接、首次执行带前序、确认恢复没有前序 | 停止追溯并写明原因；已读到的日志（含该执行自己的）照常使用 |
| PA-18-V-14 | 中间一次日志缺失而链接有效 | 该次记录说明为不可用，继续读取更早执行 |
| PA-18-V-15 | 启用 `workspace_read` 的真实文件交接：等待前登记了文件，续做中重新登记另一个文件 | 只交出回答与续做中登记的文件，等待前的登记不交出；结束事件引用一致 |
| PA-18-V-16 | （2026-10-19 撤销）最终请求超过可用输入 | 容量检查已移除，用例删除 |
| PA-18-V-17 | （2026-10-19 撤销）计数只是估算；计数器无法取得 | 容量检查已移除，用例删除 |
| PA-18-V-18 | 普通请求；预算拒绝 | 每次模型调用准入一次；准入拒绝为 `paused(budget_denied)`，模型不被调用 |
| PA-18-V-19 | （2026-10-19 撤销）容量配置不完整或不可能成立 | 正式入口不再校验容量配置，用例删除；启用 window_management 也不再要求旧字段，V-31 验证构造与入口 |
| PA-18-V-20 | 同一 Spec 的新任务与续做；不配置追溯上限的 Spec | 前两者声明的工具相同且含 `read_execution_record`；后者不声明 |
| PA-18-V-21 | 续做中读取链内执行与链外执行 | 链内返回完整记录（不是预览），链外拒绝；不产生 `tool.intent`；只读本次续做的快照，该执行的日志只读一次（2026-10-21 修订） |
| PA-18-V-22 | 新任务中调用 `read_execution_record` | 返回不可用，不读取日志 |
| PA-18-V-23 | 分页契约（`test_record_tool.py`，2026-10-21 修订） | 多页无损还原、每页不超过上限且不为空、只有第一页带记录说明、超长事件分段且独占一页、`after_seq` / `offset` 含义、越界的 `offset` 拒绝、读过末尾返回空、不可用快照只有记录说明、容量不足以返回分段时报错；工具只回答本次快照内的执行，参数非法时拒绝。2026-10-22 补充：超过一页的记录说明分段读取且 `next` 只有 `offset`；`after_seq=0` 跳过记录说明；旧 `cursor`、未声明的参数与显式 `null` 均拒绝 |
| PA-18-V-24 | PA-18 移除前的历史计数策略与旧容量解析兼容（历史测试记录；PA-11 当前策略见 F_11） | 当时未配置不检查；可用输入取较紧者；不完整或不可能的配置拒绝；精确计数求和；估算、降级、计数失败与非文本内容被视为未知。该测试记录的是 PA-18 旧容量检查方案，不代表当前 PA-11 对估算值的处理 |
| PA-18-V-25 | core 接缝（`test_final_request_check.py`） | 默认关闭时行为不变；放行时检查看到最终请求再调用模型；阻断时模型、Rail 异常回调与恢复都不发生；Rail 重试与恢复重试都再次检查；取消传播；流式调用同样检查；移除后恢复原行为 |
| PA-18-V-26 | （2026-10-21 撤销）分层摘要与分页数据源 | 分层摘要与 `record_blocks` 已移除；快照、记录与预览由 F_19 PA-17-V-01～V-24 覆盖 |
| PA-18-V-27 | 真实本地 tokenizer 的正式新任务入口（对象 / 字典配置，tokenizer_spec / registry） | 最终请求时原生上下文给出 `NativeTokenizerCounter`，执行完成；发布 JSON 与指纹不变；去掉快照后的类型还原时失败 |
| PA-18-V-28 | （2026-10-19 撤销）缺失 / 损坏 artifact 及计数器异常 | 容量检查已移除，用例删除 |
| PA-18-V-29 | 实际续做材料的查证与询问措辞（2026-10-21 调整） | 先查证、不能直接重做；查不清时可以询问、由模型判断，只写在续做规则中一次；PA-18-V-06 的用例核对材料不含强制询问措辞 |
| PA-18-V-30 | 模型请求配置不给 `context_window`、`max_tokens`，Spec 不配置容量的新任务与续做；配置了很小的容量上限但未启用 window_management 的新任务 | 均正常完成，每次模型调用准入一次；加回入口容量门禁或最终请求容量检查时失败 |
| PA-18-V-31 | 启用 window_management 时，未配旧字段、仅配一项或旧值组合不适用；模型未配置 max_tokens | 真实公共构造成功，旧字段值与 Spec 指纹往返保持；未配置容量的正式执行也能完成；恢复旧构造门槛时反例失败。与 F_11-V-17 共用此验收范围 |

### 8.2 实际执行与证据

- **固定基线：** jiuwenmate 提交 dd648886 的源码快照（树哈希与仓库 dd648886 一致），依次应用 PA-17 补丁与本特性补丁。
- **工作目录：** 上述快照的根目录，位于开发者本机仓库外的草稿区，不是仓库工作区。
- **环境与版本：** macOS；`$PY` 为项目 `.venv/bin/python`（Python 3.11）；Ruff 0.15.4、Pylint 4.0.5、mypy 1.19.1、codespell 2.4.3（单独安装，以 `PYTHONPATH=<codespell 安装目录> $PY -m codespell_lib` 调用）；设 `PYTHONDONTWRITEBYTECODE=1`；mypy 使用新建的缓存目录。
- **配置：** Ruff、Pylint、mypy 读取快照根目录的 `pyproject.toml`（Pylint 的 `ignore-paths` 排除 `tests/`）；仓库没有 codespell 配置。
- **静态检查的文件范围：** `<源码>` = `execution/` 下的 `continuation.py`、`entries.py`、`window_assembly.py`、`handoff.py`、`seams.py`、`capacity.py`、`model_rail.py`、`record_tool.py`、`execution_log.py`、`control.py`，以及 `schema/port_results.py`、`ports.py`、`schema/spec.py`、`tools/effect_policy.py`（均在 `openjiuwen/harness/persistent_agent/` 下）；`<core>` = `openjiuwen/core/single_agent/agents/react_agent.py`；`<测试>` = `tests/unit_tests/harness/persistent_agent/` 下的 `test_continuation.py`、`test_entries.py`、`test_window_assembly.py`、`test_handoff.py`、`test_capacity.py`、`test_record_tool.py`、`test_execution_log.py`，以及 `tests/unit_tests/core/single_agent/test_final_request_check.py`；`<文档>` = 本文、F_19、F_18、S_02、S_04、S_05、S_08、开发计划、架构、设计概览。静态检查只覆盖这些文件，不代表全仓检查；未执行 `make check` / `make type-check`。完整命令与输出见交付记录中的 `pa18-static-checks.log`。

| 执行日期 / 范围 | 命令 | 结果 | 未覆盖 |
| --- | --- | --- | --- |
| 2026-10-16 / 本特性用例 | `PYTHONPATH=. $PY -m pytest <测试中除 test_entries.py、test_window_assembly.py 外的 6 个文件> -q -p no:cacheprovider -o addopts=` | 165 passed，退出码 0 | — |
| 2026-10-16 / PA 包 | `PYTHONPATH=. $PY -m pytest tests/unit_tests/harness/persistent_agent -q -p no:cacheprovider -o addopts=` | 738 passed，退出码 0 | — |
| 2026-10-16 / 回归 | `PYTHONPATH=. $PY -m pytest tests/unit_tests/harness tests/unit_tests/core/session tests/unit_tests/core/single_agent tests/unit_tests/core/context_engine -q -p no:cacheprovider -o addopts=` | 7044 passed、39 skipped，退出码 0 | 跳过项为既有用例；core 其他目录未运行 |
| 2026-10-16 / Ruff（源码与测试） | `$PY -m ruff check --select I <源码> <测试>`；`$PY -m ruff format --check <源码> <测试>`；`$PY -m ruff check --show-fixes <源码> <测试>` | All checks passed；22 files already formatted；All checks passed；退出码均为 0 | — |
| 2026-10-16 / Ruff（core） | `$PY -m ruff check <core>`；`$PY -m ruff format --diff <core>` 与改动前对照 | 3 条 I001 与整文件格式问题改动前就存在；格式建议与改动前逐行相同，新增代码没有引入格式问题 | 既有问题按“不顺手修改”保留 |
| 2026-10-16 / Pylint | `PYTHONPATH=. $PY -m pylint --rcfile=pyproject.toml <源码>`；对 `<core>` 单独执行并与改动前对照 | 源码 9.95/10，退出码 12：`ports.py` 8 条 W2301 与 `schema/spec.py` 1 条 R0914（17/15），与改动前相同。core：诊断条目与改动前相同，`_railed_model_call` 原有的 R0912 / R0914 / R0915 计数分别由 26 / 36 / 116 增至 27 / 37 / 118，模块行数 3394 增至 3426 | 测试目录按配置不检查 |
| 2026-10-16 / mypy | `MYPYPATH=. $PY -m mypy --config-file pyproject.toml --follow-imports=silent <源码>`；对 4 个新测试文件单独执行；对 `<core>` 单独执行并与改动前对照 | 源码 5 条，退出码 1：`record_tool.py` 4 条 `invoke` / `stream` 覆盖签名诊断，与 `share_file.py`（PA-08）同因；`schema/spec.py` 1 条 `build` 覆盖签名，改动前就存在。新测试：Success，退出码 0。core：诊断条目与改动前相同（仅一条诊断引用的行号随插入的代码变化） | 不报告被导入模块的诊断 |
| 2026-10-16 / codespell | `PYTHONPATH=<codespell 安装目录> $PY -m codespell_lib <源码> <测试> <core> <文档>` | 无输出，退出码 0 | — |
| 2026-10-16 / PA-18 变异检查 | `$PY mutate.py <快照根> $PY`（SHA-256 `8f37b8c3045a43d238b5e643865449965a1f17b4529d663a110a304708a862d3`），每项改写一段唯一原文后运行 PA 包与 core 接缝测试，再恢复原文 | 57/57 被发现，退出码 0；源码差异不变；输出见 `pa18-mutation.log` | 脚本与日志未入库 |
| 2026-10-16 / PA-17 变异检查（在本特性代码上） | `$PY mutate_pa17.py <快照根> $PY`（SHA-256 `d93a8831eb63291de80cdec0fe718ab37da9a062a13639babde9544f940db052`） | 41/41 被发现，退出码 0；输出见 `pa18-mutation-pa17-on-pa18.log` | 同上 |

上表为 Claude 原型阶段的历史记录，不能直接作为最新接管副本的验证结论：后续已修复容量计数可靠性，原 pa18.patch 未更新，变异脚本也有后续版本。Codex 已保留当前仓库的办公空间读取实现、测试与 PA-15 文档更新，再进行接管复核；当前证据如下。

| 2026-10-16 接管复核 | 实际结果与边界 |
| --- | --- |
| PA 包与 core 最终请求接缝 | 752 passed、3 warnings；命令为 `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. $PY -m pytest tests/unit_tests/harness/persistent_agent tests/unit_tests/core/single_agent/test_final_request_check.py -q -p no:cacheprovider -o addopts=` |
| harness、core Session / single_agent / context_engine | 7050 passed、39 skipped、89 warnings、4 subtests passed；未运行其他 core 目录和真实宿主联调 |
| 静态检查 | PA 源码与测试 Ruff 及 22 个文件格式检查通过；core 仍有既有 3 条 I001 及整文件格式问题。PA Pylint 9 条既有诊断；core 25 条既有诊断，体量和复杂度计数增加。定向 mypy 有 record_tool.py 4 条新增覆盖诊断及 spec.build 1 条既有诊断。codespell 通过 |
| 文档与差异 | 接管复核时：254 个本地链接无失效，Mermaid 12.2.0 对 14 段图语法解析通过，33 个候选文件差异空白检查通过。2026-10-16 本轮补齐文档后：Python heredoc 校验 16 份关联文档的 469 个本地链接，无失效目标或锚点；Node ESM 加载 jsdom / Mermaid 12.2.0，逐段 await mermaid.parse，19 段语法全部通过；均未做图形渲染。`PYTHONPATH=<codespell 安装目录> $PY -m codespell_lib <16 份文档> <根仓库计划>` 通过；8 份修改文档逐文件 `git diff --no-index --check` 及根仓库 `git diff --check` 通过。负责人核对确认根计划只改 PA-18 单元格，源码和测试哈希未变；本轮未重跑运行测试。过程脚本与输出留在仓外接管目录，不属于仓库交付文件 |
| 生命周期反例 | 使用真实 AbilityManager 替换同名日志工具后，ExecutionRecordRail.uninit 会误删宿主工具；违反 rails/AGENTS.md 的 Card 身份检查要求，待修复，本轮只同步文档 |

以上接管复核表为落仓前的历史记录；其中新增诊断、工具卸载和公开导出问题已在后续收尾修复，最终工作区验证见下表。未覆盖：全仓静态检查、core 维护者评审、AgentServer 联调（M2c）；本轮未重跑原型变异脚本。

#### 2026-10-16 项目工作区收尾验证

本轮在项目工作区执行，基于已包含 PA-17 的 jiuwenmate 当前 HEAD；未重复应用 PA-17 补丁。按文件清单移入 PA-18，并三方合并开发计划、保留原有未提交修改。以下 `$PY` 为项目 `.venv/bin/python`（Python 3.11），工具配置为项目 `pyproject.toml`。实际范围为 16 个源码（含包级导出和 core 接缝）、10 个测试文件（含 conftest）、17 份文档；不将历史检查算作本轮结果。日志与清单保存在仓外接管目录，不加入提交。

| 检查 / 实际命令 | 结果与边界 |
| --- | --- |
| PA 包与 core 接缝：`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. $PY -m pytest tests/unit_tests/harness/persistent_agent tests/unit_tests/core/single_agent/test_final_request_check.py -q -p no:cacheprovider -o addopts=` | 759 passed、2 warnings；覆盖新任务与确认恢复缺容量配置的前置拒绝、低层构造兼容、既有执行 / 恢复、Card 身份保护与幂等卸载、公开导出、日志工具流式查询。日志 `fix-pa-suite-final.log` |
| 扩大回归：同一 pytest 参数，目录为 `tests/unit_tests/harness tests/unit_tests/core/session tests/unit_tests/core/single_agent tests/unit_tests/core/context_engine` | 7057 passed、39 skipped、88 warnings、4 subtests passed；日志 `fix-final-regression.log`。随后仅增加包级 TYPE_CHECKING 导入及非法入参测试的 Any 注解，PA 包与 core 接缝已重跑通过，未再次重跑扩大集 |
| 正式入口反例：进程内临时绕过缺失容量配置的拒绝，仅运行新增 execute / resume 两例 | 两例均失败：新任务不再抛错、确认恢复到达了后续 PA-09 门禁，证明用例能发现旧的容量跳过行为。随后正常实现两例及公开导出共 4 例通过。未修改磁盘源码；日志 `fix-capacity-legacy-probe.log`、`fix-final-exports-and-entries.log` |
| Ruff：`$PY -m ruff check --show-fixes <25 个非 core Python 文件>`、`$PY -m ruff format --check <同一范围>`；core 单独 check / format diff 并对照 HEAD | 非 core 全部通过；core 的 3 条 I001 与整文件格式建议为既有问题，未扩大改动。日志 `fix-final-ruff-pa.log`、`fix-final-format-pa.log`、`fix-final-ruff-core.log`、`fix-final-format-core.log` |
| Pylint：`PYTHONPATH=. $PY -m pylint --rcfile=pyproject.toml <15 个 PA 源码>`；core 单独检查并对照 HEAD | PA 53 条诊断与基线相同：包级懒导出 44 条既有 E0603、ports.py 8 条 W2301、spec.py 1 条 R0914；新导出的两符号提供 TYPE_CHECKING 导入。core 25 条既有诊断，模块行数和原函数复杂度计数增加。测试目录按配置跳过；不报告为零诊断 |
| mypy：`MYPYPATH=. $PY -m mypy --config-file pyproject.toml --cache-dir <独立缓存> --follow-imports=silent <各组文件>`，HEAD 基线用 `--shadow-file` 对照 | 15 个 PA 源码仅 spec.build 的 1 条既有 override；5 个新增测试 / conftest 无诊断；5 个既有修改测试 46 条，基线 48 条（两处 ModelClientConfig 字典问题已消除）；core 157 条，基线 157 条，仅一条正文内行号随插入变化。日志工具 4 条新增覆盖诊断已消除；非法 detail 用例显式标为动态坏输入，新增诊断已消除。日志 `fix-final-mypy-*.log`；不报告为全仓类型通过 |
| 文档、拼写与差异 | 最终 17 份文档的 518 个本地链接 / 锚点有效；20 段 Mermaid 经 jsdom 与 Mermaid 12.2.0 逐段 parse 通过（未做图形渲染）。全部 43 个文件的 codespell 与空白检查、git diff --check 通过。spec 日期为 2026-10-16，F/S 编号无冲突；PA-18 负责人 Song Haoran，其他 PA 负责人及原有计划修改保留。记录 `fix-final-doc-checks.json`、`fix-final-mermaid-results.json`、`fix-final-codespell.log`、`fix-final-delivery.json` |

未执行真实模型、AgentServer 前序关系保存 / 查询联调、PA-12 归档接入与 M2c 验收；非估算计数器的部署可用性未验证。未执行全仓 make test；make check / make type-check 默认只看暂存区，本轮保持未暂存，改为显式文件范围执行对应检查。没有提交、推送、创建分支或 PR。

#### 2026-10-16 计数器接入与 Q-09 修复验证

本表是后续修复的当前结果，上述 759 / 7057 等数字保留为当时历史。项目工作区的 43 个文件范围、Python 和工具版本及 pyproject 配置沿用前表；源码本轮只改 PA 内部装配、计数器接入和日志提示，没有进一步修改 core。

| 实际检查 / 命令 | 结果与边界 |
| --- | --- |
| 修复前反例：pytest 选取 native_tokenizer_configuration、unusable_native_artifacts、log_material_leaves | 15 个用例失败：12 个入口用例先暴露 JSON 快照后配置仍是 dict 的构造故障，3 个提示用例发现旧措辞；见 repair2-red.log。不能把全部失败归因于计数器选择 |
| 修正装配后，在独立 pytest 进程中临时恢复旧计数器选择路径，只运行 8 个真实配置用例 | 8 个全部失败，见 repair2-old-selector-probe.log；证明原选择路径忽略配置会使合规和超限都变成未知。仅进程内替换，不改磁盘源码 |
| `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. $PY -m pytest tests/unit_tests/harness/persistent_agent tests/unit_tests/core/single_agent/test_final_request_check.py -q -p no:cacheprovider -o addopts=` | 779 passed、2 warnings；新增 20 个用例。首次扩大回归后只给 8 个配置用例增加发布 JSON / 指纹不变的断言，本组已再次通过；见 repair2-pa-suite.log |
| `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. $PY -m coverage run --data-file=<仓外>/repair2.coverage --source=openjiuwen/harness/persistent_agent,openjiuwen/core/single_agent/agents -m pytest tests/unit_tests/harness tests/unit_tests/core/session tests/unit_tests/core/single_agent tests/unit_tests/core/context_engine -q -p no:cacheprovider -o addopts=` | 7077 passed、39 skipped、88 warnings、4 subtests passed；见 repair2-regression.log。未运行其他 core 目录或真实模型 / 宿主 |
| `$PY -m coverage json --data-file=<仓外>/repair2.coverage -o <仓外>/repair2-coverage.json`，结合 git diff 的新增可执行行核对 | PA 包 3701/3946 行，93.79%；本批源码变更 434/440 行，98.64%；capacity.py 与配置还原新增行全部覆盖，既有 core 接缝新增行 12/12。ReActAgent 整文件仍约 67.9%，本次局部结果不证明全 core / harness 的 80% 门槛已通过 |
| Ruff / format、Pylint、mypy | 25 个非 core Python 文件的 Ruff / 格式通过；PA Pylint 53 条、core 25 条与已记录基线一致，core 既有复杂度增量保留；PA 源码 mypy 仅 spec.build 的 1 条既有 override，5 个新增测试 / conftest 无诊断，5 个既有修改测试 46 条（基线 48），core 157 条与基线相同。日志 repair2-static-*.log；未声称静态全绿 |
| 文档与差异 | 17 份文档、518 个本地链接 / 锚点和 20 段 Mermaid 语法通过（未渲染）；43 个文件 codespell、差异空白检查通过；日期、编号、PA-18 负责人及其他负责人保持一致。检查脚本留在仓外接管目录 |

这些是真实本地 tokenizer 与正式入口的组件集成证据，模型和宿主仍为替身，不等于真实服务端或模型提供方集成。没有重跑原型变异脚本；core 维护者评审、PA-12、AgentServer 前序关系联调、M2c、部署计数器与全仓覆盖率门槛仍未验收。三项容量 / 分页决定不变，续做入口继续关闭。

### 8.2.1 2026-10-16 v0.1.20 基线重放验证

- **基线与范围：** 按开发者要求，仅将 PA-18 的源码、测试、文档三个提交重放到主仓 `jiuwenmate_v0.1.20` 的 `4b0384c57`；PA-17 与此前迁移修复由新基线提供，不重复重放。保留新 core 的 `_build_model_context_window`、工具用量与事实保留流程；最终请求检查仍在该函数装配完 `ctx.inputs.messages/tools` 后、预算准入与模型调用前执行。
- **冲突处理：** core 合并双方需要的类型导入；F_05 合并修订日期，F_19 保留归档日期、旧基线证据与修正后的范围表述；计划保留 v0.1.20 迁移修复和 PA-18 两组历史，不覆盖其他 PA 的负责人、状态或进展。本地既有未提交计划修改先保存到独立文件、补丁和 Git stash，不混入文档提交。
- **环境与命令：** macOS、项目 `.venv/bin/python`（Python 3.11）；`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. $PY -m pytest <范围> -q -p no:cacheprovider -o addopts=`。定向范围为 `tests/unit_tests/harness/persistent_agent` 与 `tests/unit_tests/core/single_agent/test_final_request_check.py`；扩大范围为 `tests/unit_tests/harness`、`tests/unit_tests/core/session`、`tests/unit_tests/core/single_agent`、`tests/unit_tests/core/context_engine`。

| 检查 | 本轮实际结果及边界 |
| --- | --- |
| PA 包与 core 最终检查接缝 | 781 passed、2 warnings |
| 扩大回归 | 8456 passed、128 skipped、93 warnings、4 subtests passed；未扩展为全仓测试或真实宿主联调 |
| Ruff / format | 显式检查本批 26 个 Python 文件，全部通过；新 core 基线已消除旧 I001 / 整文件格式差异 |
| Pylint | PA 源码仍有 53 条既有诊断；core 对照新基线由 27 条变为 28 条：`_railed_model_call` 增加提前返回分支后触发 R0912（26/25）；既有模块长度、局部变量及语句数诊断的计数随接缝增加，不为压低计数重构调用流程 |
| mypy | PA 源码保留 `spec.build` 的 1 条既有覆盖签名诊断；5 个新增测试 / fixture 无诊断；core 实际模块路径下 189 条，基线对照未发现新增类型诊断（隔离副本额外的模块身份诊断不计入运行模块比较，引用行号随插入代码变化） |
| `make check` | 对上述 26 个文件执行；Ruff / format 通过，Pylint 非零；spelling 调用 `python -m codespell` 找不到模块。Makefile 忽略检查器失败，未将退出 0 解释为全部通过 |
| 拼写及差异空白 | 使用已安装的 `codespell_lib` 对本批源码、测试、文档逐一补查通过；`git diff --check` 通过 |
| 文档链接及 Mermaid | 本批 17 份文档的本地链接 / 锚点核对通过；20 个 Mermaid 图语法解析通过，未渲染 |

本轮未重跑变异、覆盖率采集、全仓测试或真实模型联调，不把旧基线覆盖率直接计为新基线结果；PA-12、AgentServer 前序关联、部署 tokenizer、core 维护者评审及 M2c 仍未验收，正式续做门禁与已确认设计保持不变。

### 8.2.2 2026-10-19 移除 PA-18 容量检查验证

- **基线与范围：** 以 `jiuwenmate` 的 `4519018ed` 导出 scratch 快照（`git archive`），只改 PA-18 容量检查相关的代码、测试与文档；未修改 core 与 PA-11 的代码，F_11 仅修正规则归属与失效引用，未改变换窗方案。根目录 checkout 未改动。
- **环境与命令：** macOS、项目 `.venv/bin/python`，工作目录为快照根。定向：`$PY -m pytest tests/unit_tests/harness/persistent_agent tests/unit_tests/core/single_agent/test_final_request_check.py -q -p no:cacheprovider -o addopts=`；扩大：`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. $PY -m pytest tests/unit_tests/harness tests/unit_tests/core/session tests/unit_tests/core/single_agent tests/unit_tests/core/context_engine -q -p no:cacheprovider -o addopts=`。基线用同一命令在未改动的快照上运行。

| 检查 | 本轮实际结果及边界 |
| --- | --- |
| PA 包与 core 接缝 | 854 passed、2 warnings；基线 875 passed。测试函数 494 → 485：删除 10 个容量用例函数，V-18 改名、V-27 改写为新函数，新增 V-30 |
| 扩大回归 | 8530 passed、128 skipped、93 warnings、4 subtests passed；基线快照同范围 8551 passed、128 skipped；差额 21 与定向范围一致，均为删除的容量用例；未扩展为全仓测试 |
| 变异 | 3 项均被发现：加回正式入口容量门禁，V-30 两例失败；恢复原 Rail 与 Spec 的最终请求容量检查，V-30 `limits_left_to_windows` 失败；去掉 `context_engine_config` 类型还原，V-27 四例失败。脚本为 scratch 的 `pa18cap/mutate.py`，未入库 |
| Ruff / format / codespell | 改动的 8 个 Python 文件 `ruff check`、`ruff format --check`、`codespell_lib` 均通过 |
| Pylint | 4 个改动的源码文件：基线 3 条，本次 2 条，减少的是 `model_rail.py` 的 R0911，未新增 |
| mypy | 4 个改动的源码文件（`--follow-imports=silent`）：4 条与基线相同的既有诊断，未新增 |
| 文档 | 改动的 11 份文档：初查发现 F_11 第 415 行有一处既有失效链接，接管复核已将其改为指向 F_11 的设计演进章节；346 处本地链接与锚点全部有效，没有新增重复标题，`codespell_lib` 与差异空白检查通过；Node ESM 加载 jsdom / Mermaid 12.2.0，15 段图语法全部解析通过，未做图形渲染 |

移除实现阶段未跑全仓测试、`make check`、覆盖率或真实模型联调。接管复核另对同一代码快照的 8 个变更 Python 文件执行 `make check`：Ruff、格式与拼写检查通过，Pylint 的 2 项诊断与基线一致；mypy 检查这 8 个文件时的 24 项诊断也与基线一致，无新增。本次修正失效引用只改文档，未重跑运行测试；PA-12、AgentServer 前序关联、core 维护者评审及 M2c 仍未验收。

### 8.2.3 2026-10-19 主仓 2975fe761 适配与旧构造门槛修复

- **范围与确认：** 以主仓 `jiuwenmate_v0.1.20@2975fe761` 的 `git archive` 快照验证。开发者确认保留 PA-11 的有效 context_window 80% 规则，合并 PA-18 容量检查移除，并删除旧四项配置门槛，暂保留两个字段兼容。
- **设计与实现进展：** 架构、计划、F_11、S_03 的三方文本冲突已按两项已确认决策处理；F_20、S_07 与字段注释同步兼容边界。`window_management.py`、其测试及设计概览逐字节保持主仓内容；4 个源码、5 个测试与 11 份文档组成三个顺序补丁。PA-18 / M2c 状态与其他 PA 负责人不变。
- **环境与命令：** macOS、项目 `.venv/bin/python`，工作目录为 scratch 快照。定向执行 `make test UV=no PYTHON=$PY TESTFLAGS="tests/unit_tests/harness/persistent_agent tests/unit_tests/core/single_agent/test_final_request_check.py -q -p no:cacheprovider -o addopts="`；扩大执行 `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. $PY -m pytest tests/unit_tests/harness tests/unit_tests/core/session tests/unit_tests/core/single_agent tests/unit_tests/core/context_engine -q -p no:cacheprovider -o addopts=`。

| 检查 | 本轮实际结果及边界 |
| --- | --- |
| V-31 反例 | 3 个公共构造参数场景及 1 个正式入口场景：保留旧构造门槛时 4 failed，删除门槛后 4 passed；覆盖未配置、部分配置及旧值组合不适用，验证序列化与指纹保持 |
| PA 包与 core 接缝 | 862 passed、2 warnings；实际执行仓库 `make test` 入口，未把旧基线结果作为当前通过数 |
| 扩大回归 | 8538 passed、128 skipped、93 warnings、4 subtests passed；未扩展为全仓测试或真实宿主联调 |
| `make check` / Ruff / format / codespell | 用 `CHANGES_RAW` 显式列出 9 个变更 Python 文件，未暂存根 checkout；Ruff、格式与拼写通过；Makefile 忽略 Pylint 非零，因此不把退出 0 解释为全部无诊断 |
| Pylint | 2 条既有诊断：`spec.resolve_parts` 的 R0914（基线 27/15，本次 26/15）与 R0915（基线 79/50，本次 75/50）；无新增，分数 9.96 → 9.97 |
| mypy | 对相同 9 个 Python 文件和相同导入范围分别检查干净主仓与候选；均为 4 个文件 26 条既有诊断，逐项归一化比较无新增或删除 |
| 文档 | 11 份受影响文档的 348 处本地链接 / 锚点有效，拼写、结尾换行及重复标题检查通过；15 段 Mermaid 语法解析通过，未做图形渲染 |
| 补丁与差异 | 三个顺序补丁在干净主仓快照实际应用后与候选逐字节一致；合并补丁对干净主仓和保留原计划修改的根 checkout 均通过 `git apply --check`；差异空白检查通过 |

本轮只更新 scratch，不修改根 checkout，不提交、推送、建分支或 PR。未重跑此前三项变异脚本、覆盖率、全仓测试或真实模型联调；本轮新增反例的先红后绿单独记录。core 维护者评审、AgentServer 前序关系联调、PA-12 接入与 M2c 仍未验收。PA-11 首次调用 / checkpoint 后重试检查范围与 PA-06 容量验收仍待各自决策，不在本次扩大范围。

### 8.2.4 2026-10-21 日志快照与按事件查询

- **基线与范围：** 以 `jiuwenmate` 的 `c6c24c44a` 导出 scratch 快照，只改 PA-17（`execution_log.py`）与 PA-18 的消费方（`continuation.py`、`record_tool.py`、`control.py`）及其测试和文档；根目录 checkout 未改动。PA-17 自身的检查与实测见 [F_19](F_20261015_persistent-agent-execution-log-and-resume_execution-log-record.md) 第 8.2 节。
- **环境与命令：** 同 F_19 第 8.2 节；基线用同一命令在未改动的快照上运行。

| 检查 | 本轮实际结果及边界 |
| --- | --- |
| 续做与分页用例 | `test_continuation.py` 37 passed（日志断言改为解析预览中的 JSON），`test_record_tool.py` 22 passed |
| PA 包与 core 接缝 | 848 passed；基线 858 passed。测试函数 492 → 492：`test_execution_log.py` 删 20 加 18、`test_record_tool.py` 删 9 加 11，差额来自参数化实例减少 |
| 扩大回归 | 8524 passed、128 skipped；基线 8534 passed、128 skipped，差额 10 与 PA 包一致 |
| 变异 | 13/13 被发现，其中 PA-18 侧 4 项：续做不保存快照、部分读取时推进 `after_seq`、分段与整条事件同页、工具重新读取日志；其余 9 项见 F_19 |
| 静态检查 | 改动的 4 个源码与 3 个测试文件：Ruff、格式、codespell 通过；Pylint 0 条（基线 0）；mypy 3 条既有诊断（基线 4），无新增 |

未覆盖：全仓测试、`make check`、覆盖率、Mermaid 语法解析（本机没有解析工具；本轮只改了图中节点文字）、真实宿主与 M2c 联调。

### 8.2.5 2026-10-22 第三轮审阅修复

- **范围：** 同第 8.2.4 节的 scratch 快照；只改查询工具的记录说明分页与参数校验、续做规则 7 的措辞，以及对应测试和文档。

| 检查 | 实际结果及边界 |
| --- | --- |
| 审阅复现场景 | 500 条事件（序号 1、3、5……999）、499 个缺口：14 页读完，每页不超过 6000 字符（最大 5985），首页是记录说明的分段，拼接后与完整记录一致 |
| 定向用例 | `test_execution_log.py` 35 passed，`test_record_tool.py` 30 passed，`test_continuation.py` 38 passed |
| PA 包与 core 接缝 | 857 passed；基线 858 passed |
| 扩大回归 | 8533 passed、128 skipped；基线 8534 passed、128 skipped |
| 变异 | 18/18 被发现；新增 5 项：记录说明不能分段、显式 null 当作缺省、忽略旧 cursor 等未声明参数、读记录说明中途的 next 带 after_seq、规则把日志写成送达 |
| 静态检查 | 改动的 4 个源码与 3 个测试文件：Ruff、格式、codespell 通过；Pylint 0 条（修复中一度出现的 R0914 已消除）；mypy 3 条既有诊断，无新增 |

未覆盖：同第 8.2.4 节。

### 8.2.6 2026-10-22 最新主仓基线落地与 Swarm 兼容复核

- **基线与范围：** 项目工作区先从 `c6c24c44a` 快进到主仓 `jiuwenmate_v0.1.20` 的 `9d2ee2704`（含 PA-07 运行时提示补充），再应用 PA-17 日志快照方案及第 8.2.5 节修复。范围为 4 个内部源码、3 个测试和 10 份文档；没有修改 core、宿主事件 / 端口、PA-11 窗口算法或能力门禁。原有未提交计划修改已单独备份，排除在本次交付提交之外。
- **环境与入口：** macOS，项目 `.venv/bin/python`（Python 3.11，以下 `$PY`）；`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.`，测试使用 `-q -p no:cacheprovider -o addopts=`。工具读取项目 `pyproject.toml`，输出与缓存留在仓外；下文 `<仓外>` 为本次检查目录。源码范围为 `execution/{continuation,control,execution_log,record_tool}.py`，测试范围为 `test_{continuation,execution_log,record_tool}.py`。

| 实际检查 / 入口 | 结果与适用边界 |
| --- | --- |
| PA 包与 core 接缝：`$PY -m coverage run --data-file=<仓外>/coverage --source=<上述 4 个源码模块> -m pytest tests/unit_tests/harness/persistent_agent tests/unit_tests/core/single_agent/test_final_request_check.py -q -p no:cacheprovider -o addopts=` | 859 passed、2 warnings；源码与测试落地后在项目工作区执行 |
| 扩大回归：`$PY -m pytest tests/unit_tests/harness tests/unit_tests/core/session tests/unit_tests/core/single_agent tests/unit_tests/core/context_engine -q -p no:cacheprovider -o addopts=` | 8535 passed、128 skipped、93 warnings、4 subtests passed；未运行其他 core 目录或全仓测试 |
| 覆盖率：`$PY -m coverage report --data-file=<仓外>/coverage` | 本次 4 个源码模块 425/426 可执行行，约 99%；日志渲染与分页模块各 100%。这是局部覆盖率，不代替全 core / harness 覆盖率门槛 |
| 仓库入口：`PATH=<项目 .venv/bin>:$PATH PYLINTHOME=<仓外>/pylint-cache make check UV=no RUN_CMD=env PYTHON=$PY` | 从实际暂存区选出上述 7 个 Python 文件；Ruff、格式、codespell 全部通过，Pylint 10.00/10。只调整调用环境以使用已有工具，没有修改 Makefile 或依赖配置 |
| 定向类型检查：`$PY -m mypy --config-file pyproject.toml --follow-imports=silent --cache-dir <仓外>/mypy-cache <上述 7 个文件>` | 源码无诊断；测试有 3 条既有诊断（同一主仓基线为 4 条，无新增）：辅助函数的 `**fields` 类型 2 条、故意传入错误上下文 1 条。没有报告为 mypy 全部通过 |
| Swarm 定向回归：服务端 `tests/unit_tests/server/jiuwenmate/test_{commit_port,core_contract,recovery_service,session_scheduler,window_backend,execution_control_service}.py`、`tests/unit_tests/channel/test_web_channel_jiuwenmate_stream.py` 与 `tests/integration_tests/jiuwenmate` | 同一应用版本、同一环境，对照未改动的主仓基线与本次落地源码：两边均 154 passed、3 failed、1 skipped；158 项用例逐项结果一致，无新增失败。失败原因见下文，不宣称全套 Swarm 通过 |
| 真实宿主日志组件验证（仓外探针） | 实际调用 Swarm 的 ExecutionRepository、CommitQueue、HostCommitPort 和本次 ExecutionRecordTool；4 条事件分页 4 次无损读回，宿主日志读取 1 次，序号缺口与预览截断元数据正确，读取前后数据库事件的 proposal_digest 不变；模型未调用 |
| 文档与差异 | 10 份文档的 345 处本地链接 / 锚点有效，14 段 Mermaid 经 jsdom / Mermaid 逐段 parse 通过（未渲染）；结尾换行、差异空白及编号 / 日期检查通过。历史决策和旧基线证据保留，旧中文整理描述已标明被替代 |

**Swarm 对照的版本与命令：** 应用侧使用 `huenrui_/jiuwenswarm` 的 `jiuwenmate_0.2.8`、`4daf6047b` 仓外源码快照；没有修改本地 Swarm checkout、依赖锁或应用配置。将 `PYTHONPATH` 指向各自 core 源码和仓外补齐的 Swarm 依赖，以 `$PY -m pytest <上表 Swarm 文件范围> -q -p no:cacheprovider -o addopts= --asyncio-mode=auto --junitxml=<仓外>/swarm.xml` 分别执行。三个既有失败为：`test_published_agent_can_execute_bash_in_its_office` 的测试脚本位于 Agent 根目录、实际 Bash 在 Session 子目录执行，找不到脚本；`test_write_intent_is_persisted_before_tool_side_effect_and_survives_restart` 与 `test_failed_tool_intent_persistence_prevents_tool_side_effect` 的发布替身不接受新 `knowledge_root` 参数，执行前即失败。本次没有顺带修改这些应用测试。

**接口影响判断：** Swarm 的 `HostCommitPort.read_execution_log` 仍返回 `tuple[AgentEvent, ...]`，数据库仍保存原始事件；应用侧没有调用被替换的 PA-17 内部整理函数，也不直接消费 `read_execution_record` 的分页协议。同步主仓后支持应用已传入的 `PersistentBuildContext.system_prompt_addendum`。上述检查支持本次范围内未发现应用回归，不能代替部署后验证或所有 Swarm 功能验收。

**剩余项：** 未重跑原型变异脚本、全仓 `make test` / `make type-check` 或真实模型与渠道投递；PA-12 按 execution_id 查询归档、前序关系完整业务联调、续做换窗后保留规则与查证上下文、整体容量压力及 M2c 均未验收，正式续做入口继续关闭。

### 8.3 验证结论

D-01～D-10 的已实现范围有组件证据。此前收尾已修复工具卸载的身份保护和日志工具 4 条新增类型诊断，补齐公开导出，并曾落实所有正式 execute / resume 的容量配置校验（2026-10-19 已撤销），并将当时的实现、测试与文档落到项目工作区。推送复查发现并修复了计数器选择配置丢失与实际日志提示未同步 Q-09；真实入口进一步暴露的上下文配置类型丢失也已修复。core 接缝未经 core 维护者评审；AgentServer 的前序关系保存与查询未联调；正式入口按 D-10 在 PA-12 接入前仍拒绝续做。当前静态诊断与未完成项见第 8.2 节。2026-10-19 按开发者决定移除 PA-18 的容量检查与正式入口容量配置要求，移除验证见第 8.2.2 节，适配最新主仓的验证见第 8.2.3 节。PA-18 与 M2c 均不能标为完成。

## 9. 风险与已知遗留

| 风险 / 遗留 | 影响 | 应对 / 后续入口 |
| --- | --- | --- |
| 归档未按 execution_id 查询 | 换窗后崩溃时看不到当次归档 | D-10；PA-12 接入前续做不开放 |
| 快照不含之后才落盘的事件 | 迟到的普通事件本次续做看不到 | D-08 写明；之后的续做重新读取 |
| 预览总量没有上限 | 写操作、候选或嵌套字段很多时预览仍可能很大；2000 字只限单个字段 | 整体容量验收未关闭；补压力样例；不恢复已撤销的容量门禁 |
| 换窗后登记依据移出扫描范围 | 收尾漏交已登记文件 | D-07；PA-11 验收已注明 |
| 续做材料在换窗后未重新注入 | 当前续做预览与规则写入 `temporary_background`，PA-11 换窗会移除该类消息；本次执行的快照仍在，但模型可能失去查证规则与执行链说明 | 正式续做门禁保持关闭；PA-11 / PA-18 接入时验证“续做 → 分页 → 换窗 → 继续查证”，明确材料保留或重新注入方式后再验收；本次不改 PA-11 的窗口算法 |
| PA-18 不检查模型容量（2026-10-19） | 请求超过模型上限时，PA-18 不再预先暂停 | 开发者决定；启用 window_management 时由 PA-11 按配置换窗 |
| 启用 window_management 时文本中含图片 data URL 的请求 | 计数器会改写这类文本，PA-11 按容量未知处理，暂停为 `paused(error)` | 待按实际发送内容计数的方案；不改 core 计数器 |
| PA-11 的首次调用及 checkpoint 后重试未覆盖完整请求计数 | 每次调用刷新有效窗口，但完整请求的计数与阈值比较只在完整工具批次后的安全边界进行 | 待 PA-11 负责人确认是否扩展检查点（D-09）；本次不改安全边界 |
| 日志工具卸载身份保护（已修复） | 原型会误删宿主同名替换工具 | PA-18 ExecutionRecordRail 已按 Card 对象身份核对；真实 AbilityManager 的替换、正常清理和重复卸载用例通过，不改变 core 按名删除语义 |
| 日志工具新增类型诊断（已修复） | core Tool 的方法级类型变量与 stream 注解不表达本工具的具体边界 | invoke / stream 使用兼容的 Any 边界，内部 _read 返回 ToolOutput；定向 mypy 无新增诊断，不扩大为全局 Tool 泛型重构 |
| 执行链公开导出（已同步） | 宿主须能从包级 API 获取查询协议及 DTO | ExecutionLink / ExecutionLinkPort 已加入外层懒导出，并有导出身份测试 |
| core 接缝未评审 | 原生调用路径的改动可能需调整 | core 维护者评审 |
| AgentServer 未按约定保存前序关系 | 追溯在第一步就停止，更早执行未知 | 联调验证；入口只能检查方法存在 |
| 服务端调度错误（未阻塞 Session、未确认旧执行退出） | 可能出现两个执行者或现场被覆盖 | 架构 §3.4 第 1、2、13 条由 AgentServer 保证；联调验证 |

## 10. 设计演进与修订

### 2026-10-19 适配主仓 PA-11 80% 换窗规则与兼容字段

- 确认依据：开发者在主仓更新冲突复核后要求修复；保留主仓 PA-11 的 80% 阈值、当时的计数策略、安全边界和归档 / 状态提交规则，继续移除 PA-18 的容量检查。
- 采用方案：删除 `PersistentAgentSpec.resolve_parts` 对 `window_management` 的旧四项容量配置门槛；`model_input_limit_tokens`、`capacity_safety_margin_tokens` 暂保留为可选兼容字段，仍参与 Spec 指纹，但不控制执行准入或换窗阈值。
- 复用边界：当时 PA-11 调用 `capacity.count_request` 做准确计数；该计数策略已由 F_11 后续修订替换为与上下文引擎压缩器共享的用量感知策略。`capacity_limits` 与 `CapacityLimits` 仅保留内部兼容，不再由正式入口或构造调用。有效窗口由当前 `ModelContext.context_window_tokens()` 解析；本次不增加模型超限后的换窗重试，也不扩展首次调用的安全边界。
- 验证计划：新增真实构造和正式入口用例，覆盖未配置旧字段、部分配置和旧值组合不适用；先确认旧门槛使反例失败，再删除门槛并运行 Persistent / core 接缝及相关回归。实施与最新结果另记，不预写通过。


### 2026-10-16 按开发者决策记录修订

- 原结论与适用范围：Q-01～Q-08 均为建议；补位用续做专用文案并给 `patch_stopped_calls` 加 `text` 参数；日志缺失时要求先向发起人确认；连续中断建议用 `execution.started` 记录接续关系；容量建议本轮不检查；建议先开放续做。
- 新证据与原因：开发者 2026-10-16 的 PA-18 决策记录。
- 最终变化：Q-02、Q-03、Q-04、Q-07、Q-08、Q-09 确认并按此实现（复用 PA-10 默认补位，撤回 `text` 参数；去掉“必须先询问”的规则；规则改为“续做不等于必须继续操作”、说明补位含义；登记扫描范围从执行头开始，同步 F_18、S_04 与计划 PA-11）。Q-01 改为由 AgentServer 可靠保存前序关系、PA-18 沿链追溯；Q-06 改为共享容量判断与最终检查。
- 旧结论的效力：上一版的 Q-01 建议方案（开始事件记录接续关系）、Q-05 建议（先开放续做）、Q-06 建议（本轮不检查）、Q-07 建议（续做专用文案）作废。

### 2026-10-16 按审阅意见修订

- 原结论与适用范围：D-06 建议不设追溯上限；D-08 建议按 `start_seq`、`limit` 分页；D-09 建议在 `PersistentModelCallRail` 预算准入前检查，新增四个容量字段；D-10 待定，原型的正式入口接受续做；Q-03 的入口用例未启用文件交接；新增测试有 1 条 mypy 诊断。
- 新证据与原因：开发者转交的审阅意见。D-06 无限追溯无法控制查询次数、耗时与内存；序号分页会先切页再关联，且处理不了单项超长；`BEFORE_MODEL_CALL` 之后原生才生成最终请求（`react_agent.py` 第 1501 行起）；把扫描规则退回旧行为后，原入口用例仍通过。
- 最终变化：实现 D-06（可选端口 `read_execution_link`、`ExecutionLink` 校验、逐步核对、按因果顺序展示、可配置上限 `continuation_chain_limit`、读取失败只停止追溯）；实现 D-10 方案 A（门禁接缝，正式入口继续拒绝）；D-08 改为按整理条目与字符偏移的游标分页建议；D-09 改为在 core 原生调用路径中注入最终请求检查，并复用 `context_window`、`max_tokens`；新增启用 `workspace_read` 的真实文件交接入口用例（V-15），退回旧扫描规则时该用例失败；新增测试改用 `ModelClientConfig` 对象，消除 mypy 诊断。
- 旧结论的效力：上一条中 D-06 的“建议边界：不设固定次数上限”、D-08 的 `start_seq` / `limit` 建议、D-09 的“在 `PersistentModelCallRail` 预算准入之前检查”与四个新增字段的建议作废。
- 验证：第 8.2 节。

### 2026-10-16 按 D-08、D-09 与架构同步的确认实现

- 原结论与适用范围：D-08、D-09 为方案；查询工具建议只在续做执行中注册；架构文档未同步。
- 新证据与原因：开发者 2026-10-16 确认 D-08 的分页契约与要求（游标绑定执行、版本与位置，变化重置并提示，非法游标拒绝，无损分段，按总长计页）、D-09 的 core 接缝范围与配置，并补正：架构规定工具定义由 Spec 固定、所有 Execution 相同（§4.4.3），工具应始终声明、只在合法续做中回答；同意同步架构文档。
- 最终变化：实现 core 的 `set_final_request_check` 接缝、共用容量模块与 Persistent 最终检查（预算准入移入其中）；实现 `detail="brief"`、`record_blocks`、`read_execution_record` 与分页；工具在配置了追溯上限的 Spec 下始终声明，只读名单加入该工具；续做改用分层摘要并记录已核验执行链；续做门禁只等待 PA-12。同步架构 §3.4 第 5、9 条，§3.5、§4.4、§5.2.2、§5.2.4、§6.1.2、§8.3.3、§9.3 与附录 C，设计概览，S_02、S_05、S_08，F_19，计划 PA-11、PA-15、PA-17、PA-18 与 M2c。架构 §5.2.4 第 3 步的补位文案改为与 Q-07 一致，第 4 步按 Q-09 去掉“由 Agent 向发起人确认”。
- 旧结论的效力：“只在续做执行中注册”作废。
- 验证：第 8.2 节。

### 2026-10-16 按审阅意见修正计数可靠性

- 原结论与适用范围：容量计数只按来源名称（`native_tokenizer`、`tiktoken`）与降级原因判断可靠性；第 3 节三点待确认。
- 新证据与原因：开发者审阅复现：自报 `estimated=True` 的原生来源结果被接受；`TiktokenCounter("gpt-4")` 把文本中的长 data URL 替换为短占位后计数，32 tokens 对比原文 63030 tokens。来源名称不能保证计数可靠。审阅同时确认装配阶段暂不单独计数、保留每页字符上限。
- 最终变化：可靠计数须自报非估算、无降级原因、来源不是已知降级来源，且内容不会被计数器改写，否则容量未知；不修改 core 计数器。补真实 `NativeTokenizerCounter` 与 `TiktokenCounter` 用例。装配阶段记为“本阶段暂不设置装配计数”，不把三个检查点标为全部完成。“续做门禁只差 PA-12”改为：门禁等待 PA-12，放行还需部署的模型有非估算计数器。
- 旧结论的效力：D-09 中“只认 `native_tokenizer` 与 `tiktoken` 两种精确来源”作废。
- 验证：第 8.2 节。

### 2026-10-16 补齐接管副本的关联文档

- 开发者要求：补齐推送前审阅指出的文档遗漏，计划第 4.1 节 PA-18 负责人改为 Song Haoran；询问工具卸载问题归属。本轮只修改文档，不修改卸载代码。
- 同步内容：S_01 的续做参与判断与最终容量 / 预算顺序；S_03 的续做背景、容量阶段和登记扫描范围；S_07 的 Spec 字段与装配；F_05 的共享接缝和门禁；F_06 的组件续做分支与容量接入；F_15 的四项只读名单；F_19 的 detail / record_blocks 接口、full / brief 规则和流程图。更新日期、引用与历史替代说明，不新增架构决策，不改变其他 PA 负责人。
- 落地范围：以上同步在接管副本中，项目根仓库仅修改计划的 PA-18 负责人单元格，保留原有未提交计划改动；原型代码及配套文档尚未应用到根仓库。
- 验证与遗留：本轮文档检查见第 8.2 节。ExecutionRecordRail 的卸载身份检查是 PA-18 新增实现的遗漏，4 条新增 mypy 诊断、ExecutionLink 导出仍待处理；容量配置强制范围在本条修订时待确认，随后由下一条明确决定，入口实现仍待完成。不得将文档同步描述为可推送或 M2c 验收完成。

### 2026-10-16 明确三项容量与分页决定

- 开发者确认：装配时暂不另算容量；每页固定 6000 字符、不增加配置；新任务和正常确认恢复也必须配置容量检查。
- 当前契约：所有正式 execute / resume 都要求完整容量配置，缺失时在任何事件和构造之前拒绝；低层构造与通用 core 默认行为保持原范围，不擅自选取部署数值。
- 实施边界：前两项沿用原型；第三项从待决转为已确认待实现，入口代码和测试未在此次确认中修改。相关 spec、feature 与计划的当前描述已同步；旧修订记录中的待确认状态只保留为当时历史。

### 2026-10-16 收尾修复实施依据

- 开发者已要求修复推送前问题并落仓：统一 execute / resume 的容量前置校验、日志 Rail 卸载身份保护、执行链公开导出、日志工具的新增类型诊断，以及最终仓库差异验证。
- 实现范围：共用入口校验拒绝缺失容量配置；卸载只删除本 Rail 仍拥有的 Card；外层懒导出 ExecutionLink / ExecutionLinkPort。core Tool 当前使用方法级 Input / Output 类型变量且 stream 基类签名不表达异步生成器，本工具入口采用兼容的动态边界，内部 _read 明确返回 ToolOutput，不改共享 Tool 泛型或运行时行为。
- 验证计划：先确认新增反例在修复前失败，再覆盖正式 execute / resume 的无事件拒绝、独立构造兼容、正常执行与确认恢复、宿主替换工具保护及重复卸载，运行 PA 与受影响 core 回归、定向静态检查、文档链接和 Mermaid。最终结果在第 8.2 节补充，当前不预写通过。

### 2026-10-16 收尾修复落仓与验证

- 实现：按上述依据完成四项修复并移入项目工作区；正式入口容量校验在 execute / resume 共用前置路径，缺配置时没有事件和实例构造。包级新增导出保持懒加载；未改 core Tool 泛型或 AbilityManager 按名删除的语义。
- 文档：将当前状态更新为已实现并有组件验证，保留此前待确认、文档单独修改与待实施的历史记录；同步 F_04、F_06、S_01、S_02、S_07、S_08、概览、架构和计划中遗漏的已确认规则。架构时序图补齐前序链、归属保护及最终容量检查；没有新增设计决定。
- 实际验证：PA 包与 core 接缝 759 passed；扩大回归 7057 passed、39 skipped，完整命令与静态基线见第 8.2 节。PA-18 保持进行中，正式续做入口仍关闭，core 维护者评审、PA-12 与真实宿主联调继续列为未完成。

### 2026-10-16 推送审查后两项修复依据

- 开发者确认修复 P1、P2：正式容量检查忽略已发布的 tokenizer 配置，且 PA-17 缺失提示 / 页脚仍含强制询问措辞。此前“仅待部署验证”的判断不足：已用真实本地 tokenizer 复现 core 可靠计数为 38 tokens、PA 路径退回估算并暂停。
- 实施方案：复用当前 ModelContext 的公开 token_counter 接口，删除 PA-18 重复的选择函数与 Rail 缓存；计数可靠性、超限处理、预算顺序、Spec 字段及续做门禁保持已确认约束。统一 _MISSING、_FOOTER 与 F_19 示例，明确查不清时可以询问、由模型判断，不能盲目重做。
- 验证计划：先用真实本地 tokenizer 的正式入口反例与提示用例确认修复前失败；覆盖对象 / 字典配置、直接 tokenizer_spec / registry、超限、缺失或损坏 artifact、估算、获取及计数异常、计数器更新与取消。普通受控测试在 ModelContext 边界注入，不替换选择工厂。测试、静态检查与文档检查结果完成后登记，不预写通过。

- 入口验证补充：真实配置测试暴露 Spec JSON 快照把 context_engine_config 变成字典，通用 DeepAgent 直接赋值后 core 读取 model_copy 会失败。按已有对象 / 字典发布契约，在 Persistent resolve_parts 的运行配置中还原为 ContextEngineConfig，保留 Spec 快照与指纹，不修改通用 DeepAgent/core。此项属于本次计数器接入所需的装配修正。

- 完成结果：当前 ModelContext 计数器接入、配置快照类型还原和日志措辞已落地；779 个 PA / core 接缝用例及 7077 个扩大回归用例通过。F_19 示例、F_15 联动规则、S_07 与计划同步，当前验证及未完成项见第 8.2 节最新表。未提交、推送、创建分支或 PR。

### 2026-10-16 重放至 v0.1.20 基线

- 开发者要求在旧 `jiuwenmate` 的 [PR #82](https://gitcode.com/huenrui_/agent-core/pull/82) 合入后，将 PA-18 rebase 到 `jiuwenmate_v0.1.20`。本轮仅重放 PA-18 的三个提交，保留新基线的 PA-17、core 能力与迁移修复记录；不改动占用该目标分支的另一工作树。
- core 最终检查接缝适配新基线的最终窗口构建位置，功能和职责边界不变；计划、F_05、F_19 的冲突按双方有效记录合并。新基线验证及新增复杂度诊断见第 8.2.1 节；本轮未开放续做或扩大验收结论。

### 2026-10-19 按开发者决定移除容量检查

- 原结论与适用范围：Q-06 与 D-09 规定每次模型调用在最终请求装配后、预算准入前检查容量，超限暂停为 `context_unfit`，容量未知暂停为 `error`；2026-10-16 起所有正式 execute / resume 必须完整配置容量，续做开放条件包含容量检查。
- 新证据与原因：开发者 2026-10-19 决定移除：应用端使用不同模型，context window 各不相同，部分模型的上限未知，无法为所有正式执行配置容量。
- 最终变化：删除 Rail 的最终请求计数与两种容量暂停、正式入口容量门禁、模型 Rail 的 `spec` 参数及对应用例（V-16、V-17、V-19、V-28 与 V-10 中的容量部分）；V-27 改为直接验证 tokenizer 设置传到原生上下文；新增 V-30。保留 core 接缝、预算准入时点、`capacity.py` 与两个容量字段（只由 PA-11 使用）及 `context_engine_config` 类型还原。同步架构、计划、S_01、S_03、S_05、S_07、F_05、F_06、F_19，F_11 与 S_03 的容量规则改记为 `execution/capacity.py`（PA-11 使用），F_06 已知遗留中已解决的 `context_engine_config` 一项同步更正；未修改 PA-11 的代码。
- 旧结论的效力：Q-06、D-09 的容量部分，第 3 节三项决定中的“装配阶段暂不单独计数”和“正式入口容量配置”，以及“放行还需部署的模型有非估算计数器”作废；本节此前记录中的容量内容只保留为历史。
- 遗留：PA-06 的容量验收如何关闭；PA-11 是否检查每个 Execution 的首次模型调用（D-09）。
- 验证：第 8.2.2 节。

- 同日后续替代：主仓 80% 适配条目已取消将旧容量字段作为 PA-11 配置要求的过渡安排；两个字段仅兼容保留。PA-11 当前计数策略以 F_11 的后续修订为准。以第 8.2.3 节和 D-09 为 PA-18 当前接入边界。

### 2026-10-21 日志快照、预览与按事件查询

- 原结论与适用范围：D-03 用 `summarize_execution` 的整理文本；D-08 的 `detail="brief"` 分层摘要、`record_blocks`、带版本校验值的不透明游标与 `reset`，每次翻页重新读取并整份校验；`ExecutionControl.verified_chain`；续做规则 3、6、7 针对中文摘要。
- 新证据与原因：PA-17 改为逐条校验的快照与无损 JSON（F_19 第 10 节）。审阅指出：普通事件可能迟到，整数游标需要固定快照；单条事件可达 256 KiB，超过一页时必须分段；只注入首页会让模型误以为后面的结果不存在。
- 最终变化：续做每次执行只读一次日志，快照存入 `log_snapshots`，预览与查询工具共用；查询工具改为 `after_seq` / `offset` 按事件分页，超长事件分段并独占一页；续做规则 3 写明怎样核对写操作，规则 6、7 说明记录说明中的不可用、缺口、跳过、只计数与截断。同步 F_19、S_02、S_03、S_05、架构、计划、F_05、F_06、F_15。
- 旧结论的效力：D-08 的分层规则、游标、`reset` 与“每次调用都重新读取日志”，V-26 及 V-21 的“每次读取都重新读取日志”作废。
- 验证：第 8.2.4 节。

### 2026-10-22 按第三轮审阅修复查询工具与规则措辞

- 原结论与适用范围：D-08 分页契约中记录说明只在首页整条返回；`after_seq` 默认 0 表示从头读；未声明的参数被忽略，显式 null 视为缺省；续做规则 7 称 reply.delta 是“已经流式发给用户的回复片段”。
- 新证据与原因：第三轮审阅（只读复测）指出三处：缺口很多或身份字段很长时，记录说明超过一页，固定放在首页且不能分段，首页返回 page_too_small（500 条事件、499 个缺口即可复现）；续做规则把 reply.delta 写成“已经流式发给用户”，而 emitter 只记账并放入输出队列，没有送达确认；查询工具忽略未声明的参数（旧 cursor 会悄悄返回首页）并把显式 null 当作缺省。
- 最终变化：记录说明为第 0 行，与事件一样按行分页、超长时分段；`after_seq` 不填表示从记录说明开始，0 表示记录说明已读完，读记录说明中途 `next` 只有 `offset`；参数声明为 `additionalProperties: false`，旧 `cursor`、其他未声明参数与显式 null 均拒绝；规则 7 改为“reply.delta 是流式回复片段，记录不代表用户已经收到”。同步 F_19 与架构 §8.3.3。
- 旧结论的效力：上述旧契约与措辞作废；V-23 按 2026-10-22 补充的条件验收。
- 验证：第 8.2.5 节。

## 关联导航（文档迁移补充）

- [D-20261106-1713-persistent-agent-execution-log-and-continuation](../designs/archive/D_20261106_1713_persistent-agent-execution-log-and-resume/design.md)
