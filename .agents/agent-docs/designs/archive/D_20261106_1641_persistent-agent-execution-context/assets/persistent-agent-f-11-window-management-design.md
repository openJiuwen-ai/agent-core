---
title: Persistent Agent F_11 历史设计输入
type: reference
author: yan_zj
author_email: yanzhijun5@huawei.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_11_window-management
---

# Persistent Agent F_11 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 上下文、窗口与会话历史。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_11_window-management](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_11_window-management.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

> 2026-11-06 适用范围核对：主动换窗与 new_context 属于历史设计输入；当前 ACTIVE_WINDOW_SWITCH_ENABLED=False，主动路径关闭，window_management 启用时容量兜底保留。当前使用条件见所属 D 第 5.5、7、8 节及原 F 的 2026-10-29 策略。

## 2. 背景、目标与范围

### 2.1 背景与问题


当前实现遵循以下方向：Agent 主动请求是主路径；若 Agent 没有请求，下一次完整模型请求按上下文引擎策略计算出的 token 数超过 `floor(context_window × 80%)` 时触发保护性换窗。计数优先使用最近一次有效模型 `total_tokens` 并估算其后的新增消息；没有有效用量基线时，使用当前上下文引擎计数器，缺失或失败则按清理后的文本长度估算。80% 是换窗阈值，不是 provider hard limit 或生成输出长度的保证。两种触发都执行同一条归档、状态提交和上下文替换流水线。本文记录设计与组件实现；真实宿主和 provider 行为尚未完成联调验收。

### 2.2 目标与关键场景


### 2.3 本次范围与非目标

- 本次包含：PA-11 内部控制动作、容量兜底判定、窗口换窗安全边界、窗口种子、近期成组上下文、Session 私有归档、切换状态检查点、失败处置和对账验证。
- 本次不包含：PA-12 面向 Agent 的历史检索工具；新的长期记忆服务；自动生成长篇摘要的独立模型调用；跨进程执行权接管；改变用户 Request、Session 或 Execution 的身份关系；将归档放进 Agent 可读写的办公空间。
- 本次不新增第二种换窗算法，也不引入 replacement_history。切换来源只有主动请求或容量兜底，之后使用同一事务流程。
- 本次不把 Codex 的私有 history / notes 工具、provider 的 opaque compaction item 或 Codex 内部数据结构复制成 agent-core 公共接口。

## 4. 总体方案与设计取舍

### 4.1 什么时候换窗、怎么换窗

PA-11 有两个触发入口，但只有一套换窗流程：

- **Agent 主动请求是主路径。** Agent 判断当前阶段适合交接时，通过内部 `new_context` 控制动作提交交接要点（handoff，例如当前目标、已完成进度和下一步）。它不是用户调用的业务工具，也不直接改写存储。
- **新用户请求有一次入口判断。** 接受消息并加载私有历史后，模型用有界可见材料选择继续或真正调用 `new_context`；工具接收申请后在正式回答前完成换窗，不再接受 switch+seed 文本协议。首次、恢复、定时与 Bot 内部请求跳过，判断失败继续原窗。
- **Persistent Agent 容量检查是兜底。** 如果 Agent 没请求，Persistent Agent 按上下文引擎策略计算下一次完整模型请求；若 `next_request_tokens > floor(context_window × 80%)`，触发同一条换窗流程，并根据已保存的任务目标、执行事实和最近完整交互整理最小交接要点。正好等于阈值时不换窗。计数采用上下文引擎既有策略，不因估算或计数器缺失 / 失败单独暂停。`context_window` 来自当前运行中 `ModelContext.context_window_tokens()` 解析出的有效窗口，每次模型调用前刷新。
- **只在安全边界切换。** 新请求入口判断使用独立 `request_start` 边界，尚无已完成 ReAct 轮次（序号 0）。执行中工具主动或容量兜底仍只在完整 ReAct 迭代之间切换：模型回复、整批工具和结果全部收敛后，在下一次模型调用前提交；不允许在工具批次中途切换。


图中的容量检查由 Persistent Agent 的窗口管理组件执行，是系统的换窗策略，不是模型要使用的预算工具。它按上下文引擎的用量感知策略计算完整请求，触发检查与 80% 比较，新窗口检查与 40% 比较。两种触发只影响交接要点的来源；从“准备新窗口启动内容”开始，后续归档、状态保存和运行时切换完全共用一条流程。新窗口到底包含什么见第 4.2 节；保存失败后的处置见第 4.3 节。

### 4.2 新窗口里有什么，旧窗口保存在哪里


换窗时要区分三样东西：**新窗口启动内容、旧窗口完整归档、任务当前状态记录**。它们用途不同：模型只收到新窗口启动内容；旧窗口归档保留完整历史；任务当前状态记录说明系统现在应从哪个窗口继续。

- **新窗口启动内容（模型会看到）：** 当前用户任务的原始输入（Request）、系统指令和工具定义、经过校验的交接要点（WindowSeed，即目标、进度和下一步），以及按容量预算选出的近期完整消息组。工具调用和它的结果必须成组保留。容量兜底时由 Persistent Agent 的窗口管理组件生成最小交接要点；不调用额外模型生成摘要，也不把旧窗口全文塞进新窗口。
- **旧窗口归档（模型不会自动看到）：** 被换出窗口的完整规范化对话历史、工具调用及结果、必要来源引用，以及用于恢复切换的少量元数据。Persistent Agent 的 WindowStore 按 Session（一次持续任务的会话）组织并写入 AgentServer 提供的 BaseKVStore；AgentServer 保证不同 Session 的存储隔离。归档不因换窗而删除，也不代表 Agent 已获得搜索它的能力。PA-12 的历史检索是后续独立能力。
- **任务当前状态记录（Session state）：** 可以把它理解成 Persistent Agent 保存的“当前任务接续卡”。它记录最近一次完整 ReAct 轮次提交后的当前窗口；换窗时记录切换后的窗口、唯一编号、窗口序号和最近一次切换检查点。底层持久化由 AgentServer 提供的 BaseKVStore 承载。它不是旧窗口全文，也不是给模型自动追加的摘要；恢复时以它判断哪个窗口是当前有效窗口。


因此，“旧窗口已保存”不等于“旧内容进入新窗口”；而“任务状态记录”只维护当前有效窗口及最近切换信息，不再复制一份完整历史。PA-11 不新增 `replacement_history`。

例如从窗口 1 切到窗口 2：归档保存窗口 1 的完整对话和所有工具结果；窗口 2 只装原始任务、交接要点、系统指令 / 工具定义，以及预算内选取的近期完整对话；任务当前状态记录则标明当前窗口编号为 2，并保存窗口 2 的内容。

### 4.3 存储提交与中断后恢复

旧窗口归档与任务当前状态记录是两次分别提交的写入，不能假定它们要么一起成功、要么一起失败。可能出现的中间状态是：旧窗口已经保存，但当前状态记录仍指向旧窗口。顺序是**先归档旧窗口，再保存新窗口状态，最后切换运行时上下文**。如果进程中途退出，恢复时先读取任务当前状态记录，再用归档里的切换信息核对是否有未完成的换窗。


图中的虚线表示进程可能在写入之间中断。无论中断发生在旧窗口归档后，还是新状态写入后、运行时切换前，恢复时都先读取任务当前状态记录：若记录已经指向新窗口，就加载该窗口继续；若仍指向旧窗口，再核对归档中的切换信息。

对账时使用稳定的归档标识和转换元数据，保证重试重建的是同一个新窗口，不覆盖不同内容。这里的“幂等”是指同一次切换重复执行仍复用同一份归档和同一个新窗口，不会多造一份或覆盖成另一份内容。若归档、Session 身份或原 Request / Spec 无法精确匹配，就失败关闭：保留最后一次确认的状态，不在未提交的新窗口继续调用模型，并通过执行日志核查。普通 `window.switched` 事件可能缺失，但不影响判断当前窗口；它不是恢复依据。

### 4.4 关键决策

#### D-01 主动换窗为主、容量兜底为辅

- **选择与依据：** Agent 知道阶段目标、剩余工作和适合交接的时点；Persistent Agent 的窗口管理组件依据 AgentServer 提供的模型容量信息兜底。两种触发汇入一个窗口转换流水线，避免两套行为和恢复逻辑。
- **代价与成立条件：** Agent 可能忘记主动请求，因此仍需在下一次模型调用前做容量检查；用量基线后的新增消息及无基线时的完整请求可能使用字符估算，80% 是策略阈值而非 provider hard limit。
- **实现体现：** 内部 new_context 控制请求和 token-budget fallback 仅决定 trigger_kind，不分别实现摘要、存储或恢复逻辑。
- **相关候选：** R-01 固定阈值单主路径；R-02 纯 Agent 主动、无兜底；R-03 两种触发各自一套流水线。
- **确认依据：** 用户已明确要求主动换窗优先、容量阈值兜底；正式契约已于 2026-10-15 同步到 S_03、详细架构和设计概览。精确预算仍需结合模型能力与真实请求校准。

#### D-02 只保留一份旧窗归档和一份当前状态

- **选择与依据：** 完整旧规范化历史作为不可变 Archive；当前活动窗口及 PA-10 的逐轮检查点、最近一次切换信息写入同一条 Session 状态记录。检查点是当前状态记录的元数据，不是另一份历史、队列或恢复数据库。
- **代价与成立条件：** Archive 与 Session 状态是两个单键写入，不能假定跨键事务；使用稳定 archive_ref、幂等归档和加载时对账处理部分成功。状态记录是唯一当前窗口指针。
- **实现体现：** 不创建 replacement_history；不另建独立 WindowTransition 存储表；沿用 window.switched 事件，不扩充其 payload。
- **相关候选：** R-04 把所有转换过程写入另一套 replacement_history；R-05 只依赖普通事件恢复当前窗口。

#### D-03 handoff 是有界交接，不是“上一个窗口摘要”

- **选择与依据：** 新窗携带本任务必须继续的目标、已完成与下一步、约束和未决事项，以及近期完整的工具交互组。旧窗全量历史留在归档，不默认复制；按需回查属于 PA-12。
- **代价与成立条件：** handoff 可能遗漏细节；它不是事实权威，事实需由工具回执、持久状态或历史原文复核。容量不足时明确暂停。
- **实现体现：** WindowSeed 限定结构和大小；Persistent Agent 的窗口管理组件校验字段，并将当前 Request 原始输入加入新窗口；近期消息按 token 预算且按完整消息组保留。
- **相关候选：** R-06 每次为旧窗口再调用一个模型生成独立长摘要；R-07 将完整旧历史全部带到新窗。

### 4.5 替代方案与排除理由

| 候选 / 关联决策 | 候选目的与关键差异 | 拒绝或暂缓原因 | 重新评估条件 |
| --- | --- | --- | --- |
| R-01 / D-01 固定 70% 自动切窗 | 仅按固定比例触发自动切窗 | Agent 无法按任务阶段主动交接；固定值不适配不同模型与输出预留。原规则标记为被替代，见第 10 节 | 新的产品数据表明固定比例更可靠，且仍满足主动交接需求时 |
| R-02 / D-01 只允许 Agent 主动请求 | 没有容量兜底 | Agent 忘记或延迟请求时可能撞 hard limit | 经真实任务证明可可靠自主触发，且 provider 有足够硬保护时 |
| R-03 / D-01 两条独立换窗流水线 | 主动路径与阈值路径分别压缩 / 保存 | 增加两份异常、状态、恢复和测试逻辑；不符合统一行为 | 无；仅当两者行为本质不同且有独立契约时重新立项 |
| R-04 / D-02 replacement_history | 复制一份压缩后的替换记录并兼容多种 compaction item | 与 Archive、Session state、事件并存会形成多份权威，恢复和清理更复杂 | provider 明确要求 opaque replacement item 且另行评审其事实归属时 |
| R-05 / D-02 仅依靠 window.switched 事件定位当前窗口 | 不增加状态记录字段 | 该事件是普通事件，可能缺失；S_02 明确它不能代替 Session 状态提交 | 不采用 |
| R-06 / D-03 额外调用模型生成摘要 | 可把长对话压成自然语言摘要 | 增加模型预算、调用失败面和摘要幻觉；主动 Agent 已可提交 handoff | 实测证明特定任务必须额外摘要且有独立预算与验证时 |
| R-07 / D-03 把完整旧历史带入新窗 | 信息表面上最完整 | 不释放窗口容量，无法解决 hard limit；违背换窗目的 | 仅作为受 token 预算约束的近期完整消息组，不作为全量策略 |

#### 同类产品的公开做法对比

说明：下面保留产品和代码中的关键英文名词，并在后面用括号补充直观例子。这里的 token 是模型计量输入长度的单位（有些汉字或英文词可能会拆成多个 token）；它不是按汉字数一对一计算的。


##### Codex：模型主动请求，Codex 执行循环在安全边界重建

1. **发起方式。** 在提供该能力的会话中，Codex 向模型提供无参数的 `new_context`（“请开始一个新上下文窗口”）控制工具。工具说明表示新窗口不会清理、重置或改变环境状态；handler（接收工具调用并登记换窗请求的函数）收到调用后登记换窗请求，响应也告知模型将开始新窗口。此调用本身不让模型直接改写 Session（一次持续任务的会话状态）历史或持久化数据。[Codex 工具定义](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/tools/handlers/new_context_window_spec.rs#L6-L15)；[Codex 工具处理代码](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/tools/handlers/new_context_window.rs#L13-L42)
2. **何时执行。** Turn loop（模型和工具交替运行的一轮执行循环）在一次模型响应及其工具调用处理结束后，判断是否还要继续、是否有待处理输入以及 token 使用量。执行中的 rollover 条件是“仍需 follow-up（例如工具刚返回结果，模型还要继续处理）”且“收到 `new_context` 请求或达到 token limit（上下文容量上限）”。此外，如果下一次模型调用前已经达到容量限制，turn loop 会先做 pre-turn compaction（下一轮模型调用前的上下文处理）。因此换窗可以发生在同一项用户任务仍在执行时，不必等用户请求整体结束；触发检查则位于模型响应处理的边界，不会把尚未完成的模型响应或工具调用截断。[执行中触发与容量检查](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/session/turn.rs#L527-L598)；[下一次模型调用前检查](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/session/turn.rs#L1200-L1229)
3. **TokenBudget 到底是什么。** 源码里要区分三个名字：`Feature::TokenBudget` 是功能开关；`TokenBudgetConfig` 是提醒与兜底提示 / 缓冲额度等配置；实际容量边界来自自动压缩 token 限制及模型完整上下文窗口。因此 TokenBudget 不是模型主动调用 `new_context` 的替代品，也不是单独一个固定 token 数。功能开启时，Codex 才注册 `new_context` 和 `get_context_remaining` 工具，让模型主动发起换窗或查询剩余额度。这里的 Codex 功能不等同于本方案第 5 节的 token budget：PA-11 将后者定义为 Persistent Agent 侧的容量测算与兜底触发，不复制 Codex 的功能开关或整套调度路径。[工具注册](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/tools/spec_plan.rs#L1206-L1208)；[剩余额度工具](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/tools/handlers/get_context_remaining.rs#L1-L76)；[TokenBudget 配置](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/config/mod.rs#L1143-L1255)
4. **主动请求与容量兜底如何配合。** 若配置了 `auto_compact_fallback_prompt`（自动压缩前交给模型的兜底提示），当基础额度耗尽时 Codex 会先把提示追加给模型；配置的 `auto_compact_fallback_buffer_tokens`（额外缓冲 token）留给 Agent 保存必要进度或主动调用 `new_context`。缓冲耗尽，或模型完整上下文上限到达时，Codex 执行循环根据 token limit 强制进入 rollover，不再依赖模型是否想起调用工具。这里的自动限制是保护机制，主动请求仍是独立触发入口；具体阈值按模型和配置计算，不是固定比例。[容量计算](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/session/context_window.rs#L52-L119)；[提醒和 fallback 提示](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/session/token_budget.rs#L167-L218)
5. **根据配置选择重建策略。** Turn loop 将已触发的 rollover 交给统一的 `run_auto_compact`（自动处理上下文容量的分发入口）。启用 `Feature::TokenBudget` 时，该入口调用专用路径：跳过模型 / 服务端摘要，构造当前 WorldState（当前运行状态，例如环境和权限信息）并安装新窗口；关闭时则按 provider（模型服务方或接口类型）的能力选择本地或远端总结式 compaction（把一部分旧对话总结后再继续）。所以 `new_context` 是 Agent 的主动触发，token limit 是 Codex 执行循环的容量触发，TokenBudget 开关决定触发后走哪种重建策略——三者不是同一层决策。[路径分发](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/session/turn.rs#L1367-L1424)；[免摘要新窗实现](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/compact_token_budget.rs#L22-L90)
6. **新窗里有什么。** Codex 执行循环推进当前窗口编号 / ID（窗口的唯一标识，例如同一任务里的第 1 个、第 2 个窗口），根据当前任务配置构造新上下文，写入当前 WorldState，再替换活动历史。WorldState 按稳定的 section ID（状态分区标识）组织模型可见信息及其 snapshot（快照，即某一时点的状态）/增量（相对上次状态的变化），不是旧窗口 transcript（完整对话文本）的别名。特定 feature（功能开关）还可按配置保留 client-authored developer messages（客户端补充的开发者指令，例如产品额外注入的约束），所以不能概括成“新窗绝对只含 WorldState”。[Session 上下文重建](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/session/mod.rs#L4335-L4380)；[WorldState 中的窗口信息](https://github.com/openai/codex/blob/ea53c8d4f78e3f2c9ae2bafcb387d677f33d8b6a/codex-rs/core/src/session/world_state.rs#L122-L145)
7. **任务连续性不是换窗自动保证的。** `new_context` 本身没有 handoff（交接）参数；TokenBudget 新窗不会自动把旧窗口全文或一段对话摘要带入新窗口。若要跨窗延续具体任务，Agent 还需把必要进度保存在独立状态中，并在新窗中读取 / 恢复；这依赖额外可用的持久化与检索能力（例如先保存任务进度，再在新窗口读回），不能从 `new_context` 调用成功推导出来。
8. **旧窗口与 compaction 的边界。** “活动历史被替换”不等于旧 rollout（保存在会话记录里的历史输入、工具调用及结果）被删除，也不等于旧聊天全文重新注入新窗口。TokenBudget 新窗与总结式 compaction 使用不同的历史重建方式；对 PA-11 的核心借鉴是 Agent 发起、Persistent Agent 在安全边界处理换窗，以及通过显式窗口标识组织连续性，不是复制 Codex 的内部历史表示、压缩分发或存储结构。

##### Letta：把长期连续性放在持久记忆层


##### Manus：让文件成为可恢复的外部工作记忆

1. **降低上下文增长的代价。** Manus 公开文章描述其 agent loop（模型反复“看信息—做动作—看结果”的循环）会把 action 与 observation（动作和结果，例如点击网页后收到页面内容）追加进上下文，并强调稳定 prompt 前缀（每次请求开头尽量相同的指令）、确定性序列化（相同数据总按同样顺序组织，例如 JSON 字段顺序固定）和尽量 append-only（只追加新内容，不回头改写旧动作/结果），以改善 KV-cache（键值缓存：复用已经处理过的相同前缀，减少重复计算）命中率。这里的重点是让迭代上下文稳定、成本可控，并不是公开了某种独立换窗事务。[Manus 上下文管理文章](https://manus.im/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus)
2. **外置大材料且保留恢复入口。** 网页、PDF 等大段观察结果可写入文件系统，不必把完整正文一直放在模型上下文；若省略正文，保留 URL（网页地址）或 sandbox（隔离工作区，例如 Agent 专用的临时目录）内文件路径，Agent 之后仍可重新打开 / 读取。文章特别强调压缩 / 省略应可恢复，避免不可逆丢弃重要材料。[Manus 把文件系统用作外部上下文](https://manus.im/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus)
3. **把当前目标放回注意力范围。** 复杂任务中持续创建和更新 `todo.md`（一个普通文本任务清单文件，例如列出“已完成 / 正在做 / 下一步”），相当于将全局计划重新写到近期上下文中，帮助 Agent 不因长工具轨迹而偏离目标。Manus 还主张保留失败动作及错误结果，作为避免重复犯错的证据，而不是为了让轨迹“干净”就一律删除。[Manus 反复提示任务目标并保留失败记录](https://manus.im/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus)
4. **对 PA-11 的启示与边界。** WindowSeed（新窗口启动时交接的任务要点）可借鉴“目标、当前阶段、下一步、关键引用”的短小结构；旧窗归档可以保留证据与可恢复引用。但 PA-11 由 Persistent Agent 内部的 WindowStore（窗口归档与状态存储组件）管理归档与 Session（一次持续任务的会话）状态，不能把 Manus 的 Agent 可操作工作区等同于 PA-11 的权威持久化存储，也不能据此认为 Manus 公开实现了单独的窗口 ID（窗口唯一标识）或换窗 API（程序调用接口）。

## 5. 详细设计

### 5.1 模块责任与关键不变量

| 参与方 | 责任 | 不承担的责任 |
| --- | --- | --- |
| Agent 内部控制动作 | 在阶段边界提交受限 handoff；不自行写存储或决定提交成功 | 不能宣称未经工具回执确认的副作用已成功 |
| Turn loop / WindowSwitchManager（目标设计） | 在安全边界仲裁主动请求与容量兜底；构造候选、调用 Store、替换 ContextEngine | 不提供对任意 Session 的切换入口，不改变 Request / Execution 身份 |
| WindowStore（PA-10～PA-12） | 按 Session 隔离保存状态、旧窗归档、索引和最近切换检查点；提供幂等写入与恢复对账 | 不放在模型可访问的 SysOperation 或办公空间 |
| AgentServer | 提供持久 BaseKVStore、Session 间存储隔离、单 Session 单执行者，以及模型容量与计量信息、执行日志 | 不需要解析 Agent 的 handoff 正文来裁定事实 |
| EventEmitter | 在切换已提交后记录 window.switched | 普通事件不作为切换事务的提交屏障 |

关键不变量：

1. **一个 Session 一个当前窗口：** SessionState 中的 current_window_id 是唯一权威；归档和 event log 不能产生第二个活动指针。
2. **只在完整 ReAct 迭代之间换窗：** 当前模型响应结束，所有并行工具完成或取消收敛，工具调用与结果成组写入上下文；在下一次模型调用之前切换，不截断进行中的 tool call，也不必等整个 Agent 调用结束。
3. **先归档、再提交、后切换：** 归档失败不提交新窗口；状态保存失败不在候选窗继续调用模型。
4. **检查点内嵌状态记录：** 每次换窗提交当前上下文、窗口标识和 last_rollover 信息到 PA-10 的同一 Session state；不另建 replacement_history。
5. **事件是通知，不是权威：** window.switched 可以缺失；状态记录与归档负责恢复当前窗口。
6. **事实与 handoff 分离：** WindowSeed 是 Agent 提供的任务交接建议；工具结果、授权、已提交副作用和完成结论仍以既有状态、回执和日志为准。
7. **容量不足显式结束：** 不删除必要任务输入、工具调用结果或用户约束来“挤进”新窗。

### 5.2 关键类与函数设计


| 类 / 函数 | 目标职责 | 生命周期与边界 |
| --- | --- | --- |
| WindowSeed | 有界、结构化的任务交接载荷 | 由 Agent 控制动作提供；由 Persistent Agent 的窗口管理组件校验长度、字段数和引用格式；不含任意路径、凭证或可执行代码 |
| WindowSwitchManager | 统一编排主动请求和容量 fallback | 绑定一次 Execution；仅在安全边界调用；依赖 WindowStore、窗口 token 估算和 ContextEngine 替换能力 |
| RolloverCheckpoint | 记录最后一次已提交转换的 window id、archive_ref、trigger_kind 和 token usage | 嵌入 SessionState；不作为独立历史系统 |
| WindowStore.archive_and_record_transition(...) | 以稳定 archive_ref 幂等保存旧窗及转换元数据 | Session 私有持久化；返回已存在的相同归档时复用；冲突内容不得覆盖 |
| WindowStore.save_state(...) | 原子覆盖单条 Session 状态记录 | 当前新窗口与检查点一起保存；不保证与归档或事件跨键事务 |
| WindowSwitchManager.maybe_switch(...) | 判定安全边界、主动请求优先级、fallback 和提交结果 | 主动请求未出现时才检查容量；重复通知不得创建第二个窗口 |

建议的内部接口草案：

~~~python
async def switch_window(
    execution: ExecutionContext,
    request: WindowSwitchRequest,
) -> WindowSwitchResult:
    """在安全边界通过同一流水线替换当前 Session 的活动窗口。"""
~~~

WindowSwitchRequest 仅包含 trigger_kind（agent 或 capacity_fallback）、可选 WindowSeed、当前 request_id / execution_id，以及 Persistent Agent 窗口管理组件计算的 token usage / estimate。它不接受 Agent 自选 archive key、Session ID、window_seq 或物理存储路径。实现必须校验请求归属与当前 Session 匹配。函数抛出的存储、容量错误按 S_01 的暂停类型映射；签名只是实现草案，定稿契约应同步 S_03。

### 5.3 接口定义与消息契约

内部控制动作建议名为 new_context。它不是给用户调用的业务工具，也不是新的公共 Python API。模型输出该控制动作后，由原生 loop 转成内部 WindowSwitchRequest；不能把“模型生成了 tool call”直接等同于已换窗。


| 入口 / 消息 | 调用方 / 消费者 | 输入与成功结果 | 失败语义 |
| --- | --- | --- | --- |
| new_context(WindowSeed) | Agent → Persistent turn loop | 提交交接候选；只有归档及 Session 状态提交成功后才代表切换完成 | handoff 无效时拒绝该次请求；存储失败不换窗，不发成功事件 |
| capacity fallback | WindowSwitchManager 内部 | Agent 未请求且上下文引擎策略计算出的下一次完整请求 token 数大于 `floor(context_window × 80%)` 时触发同类 request | 新窗完整请求超过独立 40% 上限时暂停为 `context_unfit`；窗口无法解析或计数过程异常时暂停为 `error` |
| window.switched | EventEmitter → AgentServer 消费者 | 复用现有 WindowSwitchedPayload：archive_ref、window_seq | 普通事件记录失败只记诊断；不得回滚已持久化的状态 |

WindowSeed 的目标字段：

| 字段 | 类型 / 约束 | 语义 |
| --- | --- | --- |
| objective | 短文本，必填且有字符上限 | 当前 Request 的目标；Persistent Agent 仍从 Request 保留原始任务输入 |
| completed | 有界列表 | Agent 认为已完成的阶段；事实性结论需回查工具回执 |
| next_steps | 有界列表 | 建议的后续动作，不代表已授权 |
| constraints_and_decisions | 有界列表 | 继续任务所需的约束、已作决定及简短理由 |
| open_questions | 有界列表 | 尚未解决的问题与需确认事项 |
| pending_effects | 引用列表 | Persistent Agent 根据执行日志校验未确认副作用；Agent 不能将 unknown 改写为 succeeded |
| evidence_refs | 稳定来源引用列表 | 指向可重新读取的工具结果或授权来源；读取时仍按来源模块校验权限 |

Persistent Agent 的窗口管理组件在新上下文中加入当前系统指令、工具定义和本次原始 Request 输入；它们不由 WindowSeed 替代。WindowSeed 不是完整旧窗、不是持久事实数据库，也不要求叫 WorldState。



| 可信状态 | 新窗口处理 |
| --- | --- |
| 普通写操作的最终工具回执明确成功 | 完整调用组只留在旧窗归档，不再作为可选消息填回新窗；交接仅追加有界的完成线索和已脱敏参数短预览，不宣称业务验收成功 |
| 写操作失败、超时、中断、结果未知或缺少可信标记 | 保守保留完整调用组，交接标为待核实；失败不能证明没有副作用，不自动重做 |
| 后台任务仅启动 / 仍在运行 | 不视为操作已完成；工具调用的安全边界不代表后台工作已结束 |
| 当前确认链有效的 share_file 登记 | 继续完整保留调用与成功结果，沿用现有最终文件交接流程 |

由 [PersistentToolIntentRail](../../../../../../openjiuwen/harness/persistent_agent/execution/tool_intent_rail.py) 调用内部 [tool_outcome](../../../../../../openjiuwen/harness/persistent_agent/execution/tool_outcome.py)，在原生 ToolMessage 的 metadata 中记录完成依据，绑定调用身份 / 参数和结果正文指纹；只接受原始结构化 `success=True` 的终态结果，不能解析模型文字或工具正文里的“成功”充当依据。结果被其他 Rail 改写、身份 / 参数不符、缺标记或仅接受 / 启动均保守处理。Bash 的后台参数、返回中的 pid / started 状态，以及常见后台启动语法（单 `&`、nohup、start、Start-Process / Job 等）均不能作为完成依据；语法识别是保守的保留启发式，不是安全检查，也不能证明任意脚本没有隐藏异步工作。该标记随既有消息编解码保存，不修改公共事件、WindowSeed 或归档 schema；历史无标记记录不追认成功，不读取实时数据库补写。


### 5.4 配置与能力控制

- Persistent Session 显式启用 PA-11 时才接入换窗控制；普通 DeepAgent 和个人版默认路径不变。
- 2026-10-22 补充：构造时为启用 `window_management` 的 Persistent Agent 增加独立的 `persistent_context_management` 系统提示词分节，按现有 `cn/en` 语言选择规则渲染。策略说明在自然断点保留必要状态、主动判断换窗收益、交接后继续任务；不要求用户点名工具，也不强制每个阶段换窗。沿用已有提示词模式的分节过滤（`full` 展示本分节，`minimal/none` 仍按其原有规则过滤），不修改用户人设、已发布 Spec 或其指纹；不增加每轮动态注入。工具描述与 80% 阈值不变。组件测试只验证装配、语言选择与能力门控，模型自主调用效果须另外用不含换窗指令的任务验证。
- Spec 的 `model_input_limit_tokens`、`capacity_safety_margin_tokens` 为可选兼容字段，保留原值和指纹，但不参与执行准入或 80% 阈值判断；删除旧四项容量配置的构造门槛，不要求额外填写这两个字段或输出预留。
- 使用两个独立固定阈值：`rollover_threshold = floor(context_window × 80%)`。主动换窗仍优先；未主动换窗时，下一次完整请求按上下文引擎策略计算的 token 数超过该阈值才触发兜底；候选新窗口完整请求必须不超过 `new_window_limit = floor(context_window × 40%)`。
- 每次模型调用前，从当前 `ModelContext.context_window_tokens()` 读取有效窗口并重算 80% 触发线和 40% 新窗上限；不新增用户可调比例字段。PA-11 的 80% 阈值只负责提前换窗，不等同于模型 provider 的最终准入上限或未来输出 token 预测。
- PA-10 的持久 WindowStore 未接入、上下文引擎未能解析出正整数窗口或当前窗口不能安全读取时，PA-11 不得静默降级为无状态运行；窗口解析失败或不可恢复的计数异常时按 `paused(error)` 处理。上下文引擎本身的字符估算是有效回退，不因它是估算而暂停。

### 5.5 数据模型与事实归属

第 4.2 节用图说明了模型看到的新窗口、Persistent Agent 通过 WindowStore 保存的旧窗口归档和任务当前状态记录之间的关系。本节明确它们各自的权威位置与生命周期；恢复流程见第 4.3 节。

| 数据 | 语义与隔离范围 | 权威位置 | 创建、更新与释放 |
| --- | --- | --- | --- |
| ActiveWindow（当前模型窗口） | 当前一次模型调用可见的规范化消息序列 | 运行时 ContextEngine；跨 Execution 以任务当前状态记录中的窗口为准 | 新用户任务由 PA-06 组装；换窗时整体替换 |
| WindowArchive | 被换出的完整规范化旧窗、来源引用及一份精简转换元数据 | WindowStore 中 Session 私有归档，实际写入 AgentServer 提供的 BaseKVStore | 换窗前幂等写入；保留期与删除由 AgentServer 策略决定 |
| WindowSeed | 新窗的有界 handoff 信息 | 仅作为归档转换元数据及新活动上下文的一部分，不单独成为事实权威 | 主动请求由 Agent 提供；fallback 由 Persistent Agent 的窗口管理组件构造最小值 |
| RolloverCheckpoint | 最近一次成功切换的 old/new window id、archive_ref、触发类型、token usage | PA-10 Session state 单记录内的 last_rollover 字段 | 与新 ActiveWindow 同一次状态写入 |
| window.switched | 切换已提交后的通知 | 普通事件日志；非权威 | 状态写入和内存替换后记录，缺失不改变当前窗口 |
| retained context | 新窗中保留的近期完整消息组及 handoff | 新 ActiveWindow 的组成部分，不另建存储 | 按 token 预算选择；工具调用和结果必须成组 |

现有 S_03 的键空间为 Session state、archive 和 archive_index。目标方案沿用既有键空间，不新增 replacement_history 键。archive_ref 应由 WindowStore 根据 agent_id、session_id 和被替换窗口的稳定身份派生；优先以被换出窗口的 window_seq 派生，使一次旧窗只对应一个稳定归档，调用方不能指定任意 key。完整原文与来源引用按 S_03 及 PA-14 / PA-23 来源权限处理：可重新获取且权限可复核的外部内容存稳定引用；一次性模型输出、工具回执及无法重取内容保留原文。大对象仅在已有受控持久来源时引用，不把物理路径或凭证写入模型可见内容。

Archive 的转换元数据只需保存恢复同一个候选所需的信息：old/new window id 与序号、trigger_kind、WindowSeed、近期完整消息组在旧归档中的稳定 item 引用、token usage，以及 request_id / execution_id 和原 Spec 指纹。它不再保存第二份完整 transcript。这样在 archive 已提交而 Session state 写入结果未知时，WindowStore 可从旧归档和原 Spec 重建同一个新窗口候选，再幂等提交 Session state；若元数据不完整或身份不匹配，则失败关闭并通过执行日志查证。

### 5.6 状态机与生命周期

下表中的英文状态名是目标实现可采用的内部标签；括号内先用日常语言说明该状态下系统已经完成了什么。

| 当前状态 | 输入 / 条件与转移主体 | 下一状态 | 写入 / 事件顺序 | 非法或重复操作 |
| --- | --- | --- | --- | --- |
| 当前窗口正在使用（`active`） | Agent 提出有效交接，或 Persistent Agent 的窗口管理组件触发容量兜底 | 新窗口内容已准备、尚未提交（`rollover_candidate`） | 先准备内容；当前窗口编号不变 | 未到安全边界时延后，不拆开工具调用 |
| 新窗口内容已准备、尚未提交（`rollover_candidate`） | 旧窗口归档成功 | 旧窗口已保存、任务状态待提交（`archived_pending_commit`） | 归档写入带稳定标识及转换信息 | 已存在相同归档则复用；内容冲突时停止并报错 |
| 旧窗口已保存、任务状态待提交（`archived_pending_commit`） | Session 状态单记录成功 | 新窗口状态已持久化（`committed`） | 同一条记录保存新窗口内容与最近切换检查点 | 写入失败不在新窗口调用模型；下次加载对账 |
| 新窗口状态已持久化（`committed`） | 运行时上下文替换成功 | 新窗口正在使用（`active_new_window`） | 再尽力记录普通 `window.switched` 通知 | 通知缺失不回滚已提交状态 |
| 新窗口内容已准备或旧窗口已保存、任务状态待提交 | 校验、容量或持久化错误且无法恢复 | 暂停（`paused`） | 保持最后已提交窗口；按 S_01 产出暂停或错误 | 禁止静默按原窗口继续发送超限请求 |

### 5.7 正常执行流程

以下步骤展开执行中的模型主动申请与容量兜底；新请求入口的同工具申请及 request_start 边界见本文开头的 2026-10-25 修订。安全边界与新窗口内容的约束共用。


主动切换与容量兜底的区别只在步骤 2 的 trigger 和 seed 来源；步骤 3～6 完全共用。

### 5.8 异常、中断与重试处理

下表细化第 4.3 节恢复图中的失败分支，分别说明失败时已经保存了什么，以及后续是否允许继续。


幂等边界：一个 Session 的同一旧 window_id 最多提交一个后继窗口；archive_ref 与转换标识稳定。归档已存在时核对窗口身份和转换元数据，禁止用重试覆盖不同内容。WindowStore.load 以 Session state 的 current_window_id 为起点，并只完成能与该指针及 archive 元数据精确匹配的未完成转换。

### 5.9 并发与一致性

AgentServer 保证同一 Session 只有一个活动 Execution，这是 PA-11 的前置条件；PA-11 不在 agent-core 内增加分布式租约或跨进程围栏。每个完整 ReAct 轮次只允许一个 checkpoint 提交；WindowSwitchManager 对同一个 Execution 只允许一个进行中的 rollover，主动请求和 fallback 不能并行触发两次提交。若多工具并发，必须先等待它们都结束并写入完整结果。

每轮都覆盖写入完整 Session 状态记录，会增加后端写入次数、序列化开销和延迟；PA-11 需在真实 BaseKVStore 上测量，不得把“每轮 checkpoint”解释为每个 token 或工具执行中的实时写入。归档和状态写入是两个顺序单键操作，不是跨键原子事务。归档先成功而状态提交失败会产生“有归档但旧 state 仍为当前”的短暂窗口；稳定 archive_ref、归档内转换元数据和 load 对账用于收敛。普通 window.switched 事件更晚且可丢失，不参与事务原子性。

### 5.10 持久化与恢复

本节给出第 4.3 节恢复图所依据的权威规则：任务当前状态记录决定当前窗口；旧窗口归档及其中的切换信息只用于核对和重建未完成的转换。


进程崩溃后，从最近一次成功提交的完整轮次 checkpoint 加载；尚未完成的当前 ReAct 轮次不在窗口中，需结合执行日志核实已发生的工具副作用，不能仅凭 checkpoint 缺少调用结果就重做。


这不是精确的模型栈恢复，也不保证模型继续同一 token 位置。换窗后续做是从已保存的新活动窗口和执行事实继续工作；旧完整 transcript 仅作为归档证据，需 PA-12 检索时才重新进入模型上下文。

### 5.11 按需专项设计：token 兜底规则

`TokenBudgetPolicy` 是 PA-11 中由 Persistent Agent 执行的窗口切换规则，不是提供给模型使用的预算工具。它复用上下文引擎压缩器对下一次完整请求（消息、工具定义）的计数策略，覆盖已装配的系统指令、活动消息和工具定义。存在有效模型用量时，以最近一次 `total_tokens` 为基线并估算其后的新增消息；否则使用当前 ModelContext 计数器，计数器缺失或失败时以清理后的内容长度估算。这里的 token 是模型计量上下文长度的单位，不等于汉字或字符数；回退估算是策略的一部分，不代表精确 tokenizer 结果：

~~~text
rollover_threshold = floor(context_window × 80%)
new_window_limit = floor(context_window × 40%)
next_request_tokens = context_engine_count(final_messages, final_tool_schemas)
~~~

当 Agent 本回合没有主动请求且 `next_request_tokens > rollover_threshold` 时，在调用模型前触发 fallback；正好等于阈值时不换窗。新窗口的完整候选请求也必须满足 `candidate_tokens <= floor(context_window × 40%)`，否则暂停为 `context_unfit`。正常的用量缺失、计数器估算或回退估算均按上下文引擎策略得出可比较结果；有效窗口解析失败或计数过程异常时按 `paused(error)` 处理。80% 是 PA-11 的换窗阈值，不是 provider hard-limit 保证，也不表示系统能预知模型下次会生成多少 token。

候选新窗已重组消息前缀，保留消息上的旧 `total_tokens` 不能作为候选用量基线。候选预检查须在计数副本中使旧 usage 失效，再复用上下文引擎计数器及其回退策略计算系统指令、候选消息和工具定义；不得修改原消息、原用量或归档内容。当前活动窗口的正常追加仍沿用有效模型用量，候选装入后仍须重建并复核完整请求。本项不改变个人版压缩器、80% 阈值或暂停通知流程。

若工具结果自身已大于剩余窗口：

1. 如果现有工具已将完整结果持久化并能提供受控引用，可在消息中放入引用和必要短预览；必须保留真实状态、长度和来源，不得把引用包装成完整原文。
2. 若没有受控可读引用，不静默截断结果。尝试立即安全换窗；若必要结果和任务 seed 无法放入新窗，则 paused(context_unfit)，保留完整结果在已有执行日志或来源存储中的事实。
3. 受控结果外置能力不是本方案假定已经存在的通用能力，必须在 PA-14 / PA-16 与 AgentServer 的联调中验证。

## 6. 影响面与实施设计

### 6.1 修改点与实施顺序

| 实施项 | 模块 / 文件或符号 | 修改内容与责任 | 必要前置 / 独立验证产物 |
| --- | --- | --- | --- |
| I-01 | schema/integration.py、seams.py、execution/session_state.py、schema/session_record.py | 增加 PA-10 逐轮 checkpoint 协议；将未启用的记录格式直接定为 schema_version=1 最终结构，不提供旧结构映射；结束保存与 PA-11 换窗提交共用同一 Session state key | PA-10 既有终态保存；协议、编解码及旧结构拒绝测试 |
| I-02 | WindowStore（目标内部组件） | 归档、Session state 单记录更新、稳定 archive_ref、幂等与 load 对账 | 注入 BaseKVStore；故障注入测试 |
| I-03 | Persistent turn loop / WindowSwitchManager | 在完整 ReAct 轮次边界接入 checkpoint；接入内部 new_context、safe boundary、token fallback 和单一转换流水线；确保 checkpoint 成功后才开始下一次模型调用 | PA-04、PA-06、PA-10 checkpoint 接口；原生工具调用与安全边界测试 |
| I-04 | schema/events.py、EventEmitter 消费点（仅必要时） | 复用现有 WindowSwitchedPayload；不增加 payload 字段，验证普通事件失败不回滚 | S_02 现有事件协议；事件顺序测试 |
| I-05 | tests/unit_tests/harness/persistent_agent/ | 覆盖主动换窗、fallback、归档失败、状态写失败、load 对账、并发重复请求、context_unfit | fake store 与可控 token counter；后续真实后端联调另验 |
| I-06 | PA 文档 | 同步 S_03、架构设计、概览中旧阈值和 PA-11 开发计划；实现后补验证证据 | 架构更新按模块 AGENTS 确认规则执行 |

建议顺序：先定稿 S_03 状态 / archive / 检查点语义和 S_02 事件关系；再实现 WindowStore 幂等事务与对账；随后接入 turn loop 主动控制和 fallback；最后验证真实 BaseKVStore 与 AgentServer 单 Session 串行前提。PA-12 检索工具仍单独实现，不阻塞 PA-11 归档组件测试，但 PA-12 必须依赖 PA-11 归档契约。

### 6.2 文档同步

### 8.1 验证设计与通过条件

PA-11 的验收标准以[开发计划](../../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) PA-11 条目为唯一来源。以下场景验证技术细节，编号后续实现时可对应测试。


并发 / 故障测试应控制 archive、state、event 三处写入点并在每处重复运行；验证断言至少覆盖可见 current_window_id、归档条数 / 内容、模型调用次数、事件类型和暂停结果。Fake store 仅证明逻辑，不证明生产 KV 的持久性或单 Session 串行能力。

