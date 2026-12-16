---
title: Persistent Agent F_07 历史设计输入
type: reference
author: cycong_1
author_email: changyucong1@huawei.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_07_group-participation
---

# Persistent Agent F_07 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 群消息参与判断。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_07_group-participation](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_07_group-participation.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

## 2. 特性定义与设计

### 2.1 背景、目标与范围

原执行入口在校验 RequestInput 时拒绝全部群消息。PA-07 将群消息分流为 `ignore / respond / intervene`，让无须参与的消息在正式 Agent 构造和窗口加载之前结束；需要参与的消息才进入已有执行路径。明确 @ 当前智能体时，模型不得把它判成忽略，结果仍记为 `respond` 并进入执行；同一判断给出 `effort`，只有 `extended` 才附带等待提示。未明确 @ 时，人类与其他 Agent 消息继续走同一判断流程。

本项包含独立模型调用、有限重试、预算消费、判断事件和终结分支，以及回应 / 插话与 `execution.started` 的关联。不包含群消息存储和检索适配（PA-23）、窗口组装与会话记录（PA-06、PA-10）、候选交接与发送（PA-08 / AgentServer），也不新增推理循环、前端页面或排队前判断入口。


### 2.2 总体方案

[execute_persistent_request](../../../../../../openjiuwen/harness/persistent_agent/execution/entries.py)先校验模式、上下文及 NoopCheckpointer、RequestInput、续做限制和群端口，再建立 emitter 并启动 runner。只有 `kind == group_message` 调用 [judge_participation](../../../../../../openjiuwen/harness/persistent_agent/execution/participation.py)。明确 @ 与其他群消息都读取 `GroupChatPort.recent_messages` 并做同一次轻量判断，不调用尚不可用的 `seams.group_message_reader`。明确 @ 的模型结论若不是 `respond`，仍改记 `respond`；判断尝试耗尽时也进入回复，且不附带等待提示。


图表示分支与调用顺序，成功模型调用的用量与事件顺序见第 2.5 节。基础校验失败直接抛异常；模型失败分支不一定立即终结，允许在三次尝试内重试。正式执行体的接入点当前仍拒绝，图中后半段是已有入口编排，不代表真实组件已经就绪。

### 2.3 关键决策与替代方案


| 原候选方案 | 拒绝或暂缓原因 | 重新评估条件 |
| --- | --- | --- |
| 在完整 DeepAgent 回合后用静默标记跳过回复 | 已经加载 / 写入窗口并消耗正式执行资源，违背 D-01 | 只有产品明确改变忽略与窗口边界时才重新讨论 |
| 通过 group_message_reader 读取最近消息 | getter 当前固定拒绝；会将 PA-23 错加为 PA-07 的开工硬前置 | PA-23 接入后可评估复用，但须重新验证独立判断边界 |
| 判断失败时记录 ignored | 混淆无法判断与主动不参与，宿主无法正确重试或报错 | 不适用于现有结局契约 |
| 增加不占 Session 队列的判断路径 | 本期每条群消息已受理为 Request；排队前判断属于架构附录 B 的后续扩展 | 明确服务端受理、身份、预算和事件归属后另行设计 |

### 2.4 输入、模型与输出契约

接口与完整 Schema 以 S_01、S_09 及 [request.py](../../../../../../openjiuwen/harness/persistent_agent/schema/request.py)、[context.py](../../../../../../openjiuwen/harness/persistent_agent/schema/context.py)为准。下表描述当前判断实际消费的子范围。


“最近 8 条”是请求端口的 limit，不是本地强制上限：实现仅排除触发消息，不再次切片；GroupMessagesResult 的 Schema 上限为 500。符合 limit 的宿主最多提供 8 条，排除触发消息后可能更少。当前不补足条数，也不保证所取页面涵盖全部历史。

“轻量”表示输入与职责有限、无工具且独立于正式执行；没有独立小模型、总 token 上限或本层超时保证。正常成功只调用一次模型，异常可能增加到三次，最近消息读取失败则可能一次模型也不调用。

输出解析先从响应提取文本：字符串直接使用；列表仅拼接字符串或字典中的 text。随后用 `_DECISION` 的贪婪 `{.*}` 匹配提取 JSON，再验证 decision / reason。`effort` 只有精确等于 `extended` 且 decision 为 respond 或 intervene 时，才表示需要等待提示；其他取值、缺省和 ignore 都不附带。effort 不合法不导致本次判断失败。因此可接受对象外的包裹文本，多个对象则可能解析失败；它不是严格的结构化输出 API，也不校验模型对象中的额外键。模型返回有效标签只证明决策可消费，不证明语义判断准确率。

#### 2.4.1 关键类、判断函数与接口定义

以下按 2026-10-12 当前实现补充，模块为 `openjiuwen.harness.persistent_agent.execution.participation`。本特性新增内部生产函数与结果载体，复用已有宿主 Protocol、RequestInput 和事件 DTO，不增加外层公共 API。

关键类是 [ParticipationOutcome](../../../../../../openjiuwen/harness/persistent_agent/execution/participation.py)，定义为 `@dataclass(frozen=True)`，生成构造器接受 `terminal: bool` 和 `event_id: str | None = None`。它无显式基类、运行资源句柄或自定义方法，生命周期限于一次前置判断；`terminal=True` 表示该分支已通过 emitter 处理 final / paused，`terminal=False` 携本次 participation.decided 的 ID，供 started 关联。字段在构造时确定，不作为持久状态、投递回执或模型判断准确率证据。


这些签名没有为未注解参数补造类型声明；完整定义与辅助格式化函数来源均为 [participation.py](../../../../../../openjiuwen/harness/persistent_agent/execution/participation.py)。`_duty(spec) -> str` 选择非空 system_prompt 或 Card 职责，`_current_block(source, agent_id: str) -> str` / `_recent_block(messages) -> str` 只构造判断文本，原始消息、排队背景及已撤回 / 正文暂缺 / 无正文的展示见第 2.4 节。它们不读取附件内容，也不向群发送消息。

| 复用接口及定义来源 | 实现方、注入与当前消费约束 |
| --- | --- |
| GroupChatPort / BudgetPort / CommitPort，完整方法见 [F_02 第 5.6 节](../../D_20261106_1713_persistent-agent-construction-and-isolation/assets/persistent-agent-f-02-execution-protocol-design.md#56-关键类方法与宿主接口定义) | 宿主通过 context.ports 注入；判断自行读取 recent_messages、admit / report，事件统一通过 emitter.emit → CommitPort.record 路径；不调用 search_messages，也不额外保存流中事件 |
| 发布模型 `spec.model.build()`，定义见[模型配置 Spec](../../../../../../openjiuwen/harness/schema/deep_agent_spec.py)；调用接口见 [Model.invoke](../../../../../../openjiuwen/core/foundation/llm/model.py) | build 返回既有模型对象；判断调用 invoke 的两条 system / user 消息且 tools=None，无正式 Agent Rails；不另建参与模型配置或工具接口 |
| `EventEmitter.emit`，完整签名见 [F_05 第 2.3.1 节](../../D_20261106_1713_persistent-agent-execution-and-confirmation/assets/persistent-agent-f-05-execution-entries-design.md#231-关键运行类函数与扩展接口定义) | 当前 Execution 专有 emitter 在 execute 的 `_start` 建立；决策普通记账、final / paused 关键记账，完成条件按第 2.5 节（2026-10-15 起 final / paused 改用 `emit_ending`，见 [F_18](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_18_output-handoff.md) D-07） |

参与模型调用和端口响应均 await，但本函数未定义独立超时或取消回滚机制；原生推理阶段的控制测试不能证明判断阶段已检查 stop / cancel。重试不是跨 Execution 去重，已有预算和事件不会被撤销，边界见第 2.6 节。

### 2.5 正常流程、预算与事件交接


[ParticipationPayload](../../../../../../openjiuwen/harness/persistent_agent/schema/events.py)已有 DTO；本项新增的是生产者接入。participation.decided 和 model.completed 默认 visibility=private，属于普通事件；不能直接当作群公开回复。final 和 paused 属于关键事件，失败不得伪装成终结成功。


“整理窗口 → 保存记录 → 结束记账”适用于已进入正式任务体的收尾。前置判断终结没有加载窗口，直接记 final / paused，不调用 `_finish`；不能为满足正式执行的保存顺序而额外写入空记录。

### 2.6 异常、重试与已有事实

`_ATTEMPTS=3` 是总尝试数，不是首次调用之后再重试三次。每次循环重新读取最近消息，已有模型调用和普通事件不会因重试撤销。


本地三次判断重试不提供跨 Execution 的决策缓存或业务请求去重；宿主再次执行需使用新的上下文，并自行核对已有结局。提前关闭事件流的收敛沿用 PA-05，不能作为已记录取消的证据。判断函数没有主动检查 stop / cancel 标志或结局锁定，判断期间的业务控制边界须单独验证，不能由原生推理阶段的控制测试推导其已受覆盖。

### 2.7 实施影响与兼容性


旧私聊和定时任务不读取群端口、不产生参与事件，继续沿用执行入口。群消息由“全部拒绝”变为“明确 @ 直接回应，其他消息先判断，再按接入情况继续”；缺少端口、不合法模式 / 输入及尚未接入能力仍明确拒绝。没有新增窗口数据或迁移格式；`enabled_features` 仍只有 construction / workspace_read，未加入 execution。

### 2.8 独立验收场景

验收范围唯一来源为[开发计划](../../../../../../openjiuwen/harness/persistent_agent/docs/designs/persistent-agent-development-plan.md) PA-07；原条目未分配场景 ID，本文以 `PA-07-V-*` 展开技术验证，不新增特性或更改原验收门槛。条件为合法 Spec（显式 enable_task_loop=False、无子代理）、新的隔离 Session / NoopCheckpointer、有效执行上下文、模拟预算 / 记账 / 群端口；回应 / 插话另用 PA-06、PA-10 替身。所有事件流消费至结束。

## 3. 开工依赖、并行与联合交付

唯一开工硬前置为 PA-04 提供的已收敛 RequestInput、群端口 / 结果、预算和事件契约。模拟宿主即可独立实现和验证；真实 AgentServer、PA-23、PA-06、PA-10 不作为本项的开工硬前置。入口接线复用 PA-05 已有编排，不增加本计划定义的依赖边。

```mermaid
flowchart LR
    C["PA-04：已收敛端口 / DTO 契约"] -->|最小契约| J["PA-07：群消息参与判断"]
    J -.->|群判断与忽略| M{"M2a：群消息与长上下文"}
    E["M1：真实任务执行链<br/>包含 PA-05 / PA-06 / PA-08 / PA-10 等"] -.->|参与后执行| M
    G["PA-23：群聊读取与检索"] -.->|真实群背景| M
    H["外部：AgentServer 真实端口与投递"] -.->|预算 / 记账 / 授权 / 无公开忽略回复| M
```

这是 PA-07 的局部协作视图，省略 M2a 的换窗、知识和失效管理等参与范围；完整节点条件及交付顺序只在统一计划第 3 节维护。实线表示开工硬前置，虚线表示联合验收汇合，不表示 PA-07 等待这些组件才可开工。PA-07 与 PA-06、PA-23 可独立推进；可并行不等于已经排定同时开工。

真实联合验证须由 PA-07 主责判断与忽略场景，PA-05、PA-06、PA-10 协同“参与后执行”，PA-08 与 AgentServer 协同结果交接和投递，PA-23 协同真实群背景。至少要证明授权后消息被正确提供，预算 / 关键记账由真实端口兑现，ignore 不公开发送，而 respond / intervene 进入真实执行链后再交出候选。群消息能力的产品交付归 M2a，不能凭 PA-07 组件通过宣告 M1、M2a 完成；无须为此基础组件新增页面。

