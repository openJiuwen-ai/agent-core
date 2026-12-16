---
title: Persistent Agent F_20 历史设计输入
type: reference
author: LasVie
author_email: song.haoran@h-partners.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_20_continuation
---

# Persistent Agent F_20 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 执行日志与续做。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_20_continuation](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

> 2026-11-06 适用范围核对：此处保存组件设计与预期，不代表正式入口可续做；当前 continuation_support 仍拒绝 recovery_ref。正式门禁与组件验收的区别见所属 D 第 5.5、8 节。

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


- `recovery_ref` 按协议 `Identifier` 严格校验（字符串、1～512 字符、不含空白与控制字符），不合法时在任何事件之前抛 `DEEPAGENT_CONTEXT_PARAM_ERROR`。`ExecutionContext` 本身只检查非空字符串，PA-17 对非标识会抛参数错误；放到运行中才发现，会在 `execution.started` 之后抛出，服务端可能按崩溃再次续做。
- `continue_instruction` 仍只能随 `recovery_ref` 出现。
- 群消息、知识导航的接入门禁不变。正式入口是否开放见 D-10。


- 加载记录后，等待现场所属 Request 与本次不同则校验拒绝，不改窗口、不保存；相同则用 `patch_stopped_calls(messages)` 为缺结果的调用补位，已有真实结果不变；把补齐后的消息写回 Session，`__react_agent_interruption__` 置空（与原生 `_clear_interruption_state` 写法相同），返回不带 waiting 的加载结果；`__interrupt_auto_confirm__` 与群消息游标保留。
- 补位不产生 `tool.completed`。之后窗口组装的兜底检查（等待现场、未配对调用）照常执行。
- 非等待记录不需要处理：PA-10 加载时已为 stopped / cancelled / error 结局补位，其他结局有未配对调用即为无效记录。






- 各次执行用 D-08 的日志预览：先一行记录说明，再按 local_seq 逐行列出事件 JSON。规则 3 说明怎样核对写操作，规则 5 说明候选引用，规则 6、7 说明怎样理解不可用、缺口、结束记录、跳过、只计数与截断（2026-10-21 修订）。


- 群消息续做不做参与判断：`execution.started` 不带 `decision_event_id`。
- 收尾与新任务相同：交出候选 → 保存记录 → 结束事件。临时背景在保存时删除；执行头、补位结果与任务输入保留。




- `handoff.rebuild_registrations` 扫描最后一个结束标记或执行头之后的消息。新任务的执行头紧跟在结束标记之后，范围不变；确认恢复不追加执行头，仍沿用本确认链的登记；续做从续做执行头开始，此前的登记只作依据。续做之后再等待确认、再恢复时，范围仍从续做执行头开始。
- 换窗（PA-11）须把本确认链的有效登记依据（调用与成功结果）放在新窗中最后一个结束标记或执行头之后，否则收尾会漏交；已写入计划 PA-11 验收，需告知 PA-11 负责人。
- 同步修订 F_18 D-12 与 S_04。



#### D-09 最终请求接缝与预算准入（容量检查 2026-10-19 移除）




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

## 7. 兼容与迁移

已持久化的事件、会话状态记录格式与版本不变。2026-10-21 的日志快照方案改变内部读取 / 渲染接口，并改变 `read_execution_record` 的参数与返回结构：旧 `cursor` 由 `after_seq`、`offset` 替代，返回记录说明、完整事件或单行分段；旧参数被拒绝。首次省略 `after_seq` 才从记录说明开始，显式 `after_seq=0` 表示跳过说明，尚未读完说明时 `next` 仅有 `offset`；完整契约见 D-08。正式续做入口仍关闭，不涉及已开放的正式续做调用方迁移。

新增的 `ExecutionLinkPort` 是可选协议，构造不检查；新增的 Spec 字段默认 `None`；2026-10-19 起正式 execute / resume 不再要求容量配置，两个旧容量字段仅为兼容保留，仍参与指纹，但不参与运行判断；字段会改变 Spec 指纹（与 PA-08 新增 `share_file_max_bytes` 时相同）。core 接缝默认关闭，未注入时原生行为不变。Persistent 的预算准入从 `before_model_call` 移到最终请求检查，准入次数与结果不变，时点移到最终请求装配之后。配置了 `continuation_chain_limit` 的 Spec 多声明一个只读工具。新任务与确认恢复的登记范围不变。正式入口对续做仍拒绝。

