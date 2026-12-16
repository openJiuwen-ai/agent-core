---
title: Persistent Agent F_06 历史设计输入
type: reference
author: LasVie
author_email: song.haoran@h-partners.com
author_note: 文字从对应历史 F 原文提取，保留原作者；本次归类不代表原作者重新确认方案
modules:
- openjiuwen/harness/persistent_agent
source_id: F_06_window-assembly
---

# Persistent Agent F_06 历史设计输入

本附件保存原记录中的目标、约束、方案及预期验收，现归属Persistent Agent 上下文、窗口与会话历史。它是 [所属专题设计](../design.md) 的历史设计输入，不是当前实现或审批结论。

原记录及其后续实施、确认和验证证据见 [F_06_window-assembly](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_06_window-assembly.md)。已被后续修订替代的方案只保留历史依据；当前行为及实际开放边界以该 F 的源码核对和对应代码为准，不能直接按历史草案实施。

> 2026-11-06 适用范围核对：群背景当前由 group_message 请求分支和可信端口共同决定；knowledge 端口仍拒绝。附件后续演进以原 F 为准，当前说明见所属 D 第 3、5.5 节。

## 背景

确认恢复不调用组装（F_05 §2.4.2）；续做执行头和续做日志属于 PA-18，知识导航属于 PA-13，群消息读取属于 PA-23，结束时的整理属于 PA-10。

## 决策

### 1. 追加位置：加载后的 Session state

执行入口先由 PA-10 把会话状态记录写回新的 Session。组装器从 Session state 的 `context` → `default_context_id` → `messages` 取出已保存窗口，在末尾追加执行头和临时背景块，再写回 Session state。原生 ReAct 在调用开始时（`_init_context`）从 Session state 加载这些消息，随后把任务输入作为用户消息加在最后（`_admit_user_message`）。

模型看到的顺序是：


- 执行头和背景块都是 `UserMessage`，标记写在消息元信息 `persistent_window_part`（F_05 §3.2 的约定）。
- 新任务原生输入为 `{"query": request.text}`，任务正文不改写；续做在原文之后追加“【继续指示】”及其正文，见 [F_20](../../../../../../openjiuwen/harness/persistent_agent/docs/features/F_20_continuation.md) D-04。
- 组装不碰 prompt builder 和工具列表。实测同一 Execution 内两次模型调用的系统消息和工具定义完全相同，第二次调用的消息以第一次的全部消息为前缀。
- 标记随 Session state 进入保存：PA-10 的 `save` 取到的窗口仍带 `persistent_window_part`。

### 2. 执行头

单行，字段用“；”分隔：


- 架构设计只要求执行类型、request_id、execution_id。来源、发送者、接收时间和附件引用也放进执行头：它们是“谁、在什么时候提出了这件事”的事实，执行头在结束时保留，后续 Request 仍能看到；任务输入保持原文。显示名中的空白合并为一个空格，保证单行。
- 执行头本身已是一行，PA-10 整理时可原样保留。
- PA-18 已在同一组装器接入续做分支：`类型：续做`，并增加 `recovery_ref：<execution_id>`。组装器先按 F_20 D-02 核对并处理旧等待现场，再追加各次执行的日志预览、规则和原任务；`chain_limit` 由 Spec 传入。正式入口仍在任何事件之前通过 continuation_support 拒绝续做，直到 PA-12 归档查询及 M2c 放行条件满足；门禁不表示组装器组件尚未实现。

### 3. 临时背景块：最近群消息


### 4. 尚未接入的背景来源


### 5. 等待中的调用

加载的记录带等待现场（`record.waiting`），或 Session state 中有 `__react_agent_interruption__` 时，新 Request 不组装，抛 `DEEPAGENT_CONTEXT_PARAM_ERROR`，窗口不追加任何内容。

- 原因：等待结果的工具调用后面插入任何消息都会破坏工具调用配对；原生 ReAct 还会把新任务的文本当作恢复输入，重放被拦截的调用，会话内已记住的授权可能直接放行。
- 选择校验拒绝而不是运行异常：运行异常会让服务端按架构设计 §3.4 第 13 条当作崩溃中断，对本 Request 发起续做，而续做（PA-18）会清除旧中断状态，毁掉另一件事正在等待的确认现场。
- 正常情况下服务端在等待确认期间阻塞 Session（架构设计 §3.4 第 2 条），这里只是防线。注意此时 `execution.started` 已记录，结论见“待确认决策的结论”第 6 项。窗口有未配对工具调用时的同类检查见文末“第二轮决策实施”。

上述拒绝针对新 Request。合法续做若加载到本 Request 的旧等待现场，先使用 patch_stopped_calls 补位、清除过期中断并清空 waiting，保留会话授权和群消息游标，然后继续组装；属于其他 Request 则拒绝且不清理。正常确认恢复不调用组装器，完整保留现场。行为与责任见 F_20 Q-07、Q-08。

### 6. 不挂载三个上下文 rail

`PersistentAgentSpec.resolve_parts` 在父类装配完成后检查 `parts.rails`：含 `ContextAssembleRail`、`PersonalContextRail`、`ContextProcessorRail`（包括子类）时，抛 `DEEPAGENT_CONFIG_PARAM_ERROR`，错误信息列出 rail 名，部分构造按原有回滚清理。

- 现状核对：`resolve_deep_agent_parts` 的默认 rail 只有 SecurityRail、ModelAnomalyDetectionRail、TaskPlanningRail、SkillUseRail、SubagentRail、ToolCallResilienceRail，DeepAgent 自身按配置追加的是 ProgressiveToolRail、TaskCompletionRail、权限 rail 和环境变量开启的在线训练 rail，都不是这三个。这三个 rail 只会经 `Spec.rails` 的 `RailSpec`（如 manifest 元素 `core.context_assemble`，或按导入路径加载 rail 的元素）进入。`ContextProcessorRail` 的默认压缩链只随该 rail 挂载，拒绝 rail 即不挂压缩链。
- 明确拒绝而不是静默剔除，与架构设计 §4.2.2“不在运行时悄悄关闭已发布的开关”一致。
- 只改 `PersistentAgentSpec`；`DeepAgentSpec` 和 `create_deep_agent` 的路径不变，个人版照常挂载（有测试）。

### 7. PromptAttachmentManager 增量通道

原生 ReAct 在加入用户消息前和每次模型调用前调用 `PromptAttachmentManager.sync_to_context`：第一次写入完整快照，之后只写变化和移除说明，都作为新消息追加，不改写已有内容。新实例从窗口里快照消息的元信息恢复状态，所以跨 Execution 也只追加差异。

一期 Persistent 自身没有执行中需要追加的动态内容：知识导航、最近群消息、续做日志都在开始时一次性注入，撤权在下一个 Execution 生效。因此不新增代码，保留该通道原样；Spec 挂载的 rail 写入的附件经它追加。测试验证执行中加入的附件出现在已有消息之后，执行头、任务输入和系统提示词都不变。

### 8. 接入点

`seams.window_assembler(context, *, chain_limit=None)` 返回 `ExecutionWindowAssembler(reader, *, chain_limit=None)`，PA-18 的执行入口传入 Spec.continuation_chain_limit，群 Session 时同时解析读取器。共享 WindowAssembler.assemble 的参数、返回值和窗口标记不变，仍定义在 `schema/integration.py`；该模块不依赖执行接入点或具体实现，运行对象的注解依赖只在 `TYPE_CHECKING` 中导入。

`window_assembly.py` 直接导入共享契约，不再依赖 `seams.py`；`seams.py` 使用普通顶层导入加载组装器，移除局部延迟导入和 `cyclic-import` 豁免。`seams.py` 显式再导出原有共享名称，保持旧导入路径及对象身份兼容，调用方和其他分支无需同步改名。字段、默认值、窗口标记及业务行为保持不变。

## 拒绝的方案及原因

| 方案 | 不采用的原因 |
| --- | --- |
| 把执行头和背景拼进原生 query | 无法分别标记（PA-10 要保留执行头、删除背景）；背景会被当作用户输入保存；任务输入不再单独位于最后 |
| 经 `PromptAttachmentManager` 注入背景 | 消息元信息由管理器生成，无法设置 `persistent_window_part`；附件按快照 / 差异管理，执行头却要长期保留；DashScope 路由还会把附件改成 SystemMessage |
| 原生调用前直接调 ContextEngine `add_messages` | 原生 `_init_context` 命中缓存时会按 Session state 重新加载并覆盖缓冲区，追加的消息会丢失，除非再写回 Session state；还依赖实例内部的 ContextEngine |
| 用 SystemMessage 承载执行头和背景 | Anthropic 路由会把 SystemMessage 移到顶层 system 字段，等于改了系统提示词并破坏前缀缓存；部分模型不接受对话中间的 system 消息 |
| 写进系统提示词 | 违反前缀缓存原则 1（架构设计 §4.4.1） |
| 仅凭端口存在就自动读取群消息 | PA-23 支持私聊 / 定时任务显式跨群搜索；自动背景只对群消息 Execution 生效 |
| 没有可信扫描进度时前移游标（例如按已展示的最新消息推进） | 已读部分与旧游标之间可能有缺口，下次会永久跳过 |
| 只回补触发消息之前的消息 | 触发消息早于游标时，触发消息之后、游标之前的补充（只出现在当时的临时背景里）两边都读不到，见第二轮验证中的示例 |
| PA-23 / PA-13 未接入时跳过背景继续执行 | 在缺少背景的情况下运行，违反能力开放规则 |
| 静默剔除三个上下文 rail | 已发布的配置被悄悄改变，调用方无从得知 |
| 新 Request 遇到等待中的调用时，按续做规则补结果并清除中断状态 | 属于 PA-18；服务端本应阻塞 Session，清除会毁掉另一件事的确认现场 |

