---
id: D-20261107-1635-trajectory-projection-evolution-rl
title: 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入
slug: trajectory-projection-evolution-rl
status: shipped
stage: archive
reviewers: []
created: 2026-09-15
updated: '2026-09-15'
version: 1
domain: observability
modules:
- agent-evolving
- harness
legacy_module_refs:
- agent_evolving
- harness
tags: [trajectory, projection, span-processor, self-evolution, agent-rl, online-rl, sft, rollout, team, rsi]
related:
- D-20261107-1635-trajectory-observability-framework
- D-20261107-1635-evolvable-team-workspace
- jiuwenswarm/D-20261107-1635-trajectory-observability-web-ui
implementation:
  status: in-progress
  repos: [agent-core]
  prs: []
  commits:
    - agent-core@17bcd1d4a
    - agent-core@89b9cbe8f
    - agent-core@37ed41059
    - agent-core@8016d7ce1
    - agent-core@7d26aaad6
    - agent-core@534e26095
    - agent-core@ca99e37c1
    - agent-core@a51e9fe08
    - agent-core@e076d1a3e
    - agent-core@544ea2838
    - agent-core@2105c5e1c
    - agent-core@c61caeec3
  tracking: "agent-core: openjiuwen/agent_evolving/trajectory/ · openjiuwen/harness/rails/evolution/ · openjiuwen/agent_evolving/agent_rl/"
author: '@alan_cheng'
author_note: 由历史 owner 字段原值迁移
type: D
files: []
legacy_related:
- SDD-0022
- SDD-0011
- SDD-0026
legacy_id: SDD-0024
legacy_path: .agents/agent-docs/feature-designs/proposals/SDD-0024-trajectory-projection-evolution-rl/design.md
renamed_at: '2026-11-07T16:35:37+08:00'
id_time_basis: normalization
module_note: 以首项 agent-evolving 作为命名归属：方案面向轨迹到数据演进及强化学习的投影；harness 提供轨迹来源，原关联及顺序保留。
path_topic: trajectory-projection
archived-date: null
lifecycle_history:
- date: '2026-11-19'
  action: archive
  previous:
    stage: proposals
    status: draft
    updated: '2026-09-15'
  basis: 本会话用户确认按 Core 已实现的轨迹投影范围校准并归档；现有限制、G13 及测试缺口继续保留。归档日期仅记录管理操作，不补录历史审批或验收；原稿、历史元数据、锚点及既有 F 归属保留。
path_date: "2026-09-15"
path_date_note: "原稿 .agents/agent-docs/designs/proposals/SDD-0024-trajectory-projection-evolution-rl/design.md（Git blob e3fa3d96220596223b8680ab863d3ee9c74b1057）的 created。"
---

# 轨迹投影：把 OTel 标准轨迹投影为自演进与在线 AgentRL 输入

## 1. 背景与问题 (Why)

本文维护 agent-core 从规范 OTLP span、v2 窗口事件到演进消息、RL/SFT 样本及执行归档的投影。完整校准前原稿（含原 frontmatter、G1–G13 判断、接口、评审与验证记录）见[历史原稿](assets/design-history.md)。旧分支、commit、已复现描述和测试结果保留原基线，不当作当前实现结论。

### 1.1 场景

同一组采集事实供不同消费者读取：Skill/Team 演进需要消息序列，RL/SFT 需要推理样本，评审读取 span 索引，RSI 保存角色轨迹。Team 总轨迹与显式成员选择都存在，但并不等于默认按执行主体拆成独立对话。

### 1.2 痛点

当前重点是缺窗降级、截断载荷的质量门禁、采集接线、轨迹 ID 连续性、默认主体分组、多个 processor 共存和归档增长。原稿中的工具重复、reasoning 混入、compaction 混入、回调顺序及版本键冲突已有新的处理路径，见 §9；不能继续笼统列为已知未修复缺陷。

### 1.3 为何现在做

本次按用户确认校准 Core 已实现范围，本次归档不表示所有风险、训练部署或真实样本上传均已验收。frontmatter 的历史 implementation 块、版本、作者和旧日期原样保留，当前生命周期以 stage/status 为准；不补造历史审批或验收。

本 D 当前没有直接归属 F。采集层 F_110 及审核反馈版 F_73 仅为相关章节的历史/消费侧证据，不扩大它们的直接设计归属。

## 2. 目标与非目标

已实现范围包括：不可变 OTLP Trajectory；订阅、trace/ContextVar 路由和 suppress；按 scope 累积与质量门禁；v2 窗口重放和消息身份去重；reasoning 独立字段；消息重建、离线 Rollout、在线 RL/SFT converter 的 compaction 过滤；after_tool_call 读者顺序；投影版本独立键；显式 Team 成员选择和同步归档。

仍未实现或未统一的增强包括：同一 scope 多次投影的稳定 trajectory_id、默认执行主体对话拆分、所有入口统一 processor 实例、所有调用方自动补齐 root/rail、归档大小/内存上限。现有代码限制与测试缺口继续保留。

当前已经消费 context.window.commit 窗口链及压缩关联事实，不能再将全部 v2 事件列为非目标。寻址序列和逐帧通道仍属于采集/存储数据面；本 D 不提供跨进程捕获、回读 Web SQLite/导出器文件、训练网关服务端验收或演进算法保证。

## 3. 术语与上下文

| 术语 | 当前含义 |
|---|---|
| Trajectory | 深拷贝封存的规范 OTLP 信封，资源属性带 trajectory_id |
| 订阅/drain | 按类别和 trace 或当前上下文接收已结束 span；drain 转移增量及 issues |
| 干净窗口 | 按 agent/session/member 或 Team/session 管理，通过门禁的增量集合；有近期 span 上限 |
| v2 窗口链 | 按 subject、epoch、sequence 重放 context.window.commit 的基线与 delta |
| 投影版本 | openjiuwen.trajectory.projection_version，当前为 1；与 span 事件版本键不同 |
| 归档 | TrajectoryRail 的完整执行累加器，与干净窗口的裁剪和门禁分开 |
| fallback | 无可用 span 时部分在线 rail 用模型回调构造的降级输入，不代表完整轨迹 |

## 4. 方案设计 (What / How)

### 4.1 总体架构

规范采集 → TrajectorySpanProcessor → scope 增量与窗口 → windows/spans/messages/team 读取器 → 演进、RL/SFT、评审和存储。

[processor.py](../../../../../openjiuwen/agent_evolving/trajectory/processor.py) 负责订阅和路由；[windows.py](../../../../../openjiuwen/agent_evolving/trajectory/windows.py) 重放窗口；[messages.py](../../../../../openjiuwen/agent_evolving/trajectory/messages.py) 重建消息；[spans.py](../../../../../openjiuwen/agent_evolving/trajectory/spans.py) 提供标准字段与 compaction 判定；[EvolutionRail](../../../../../openjiuwen/harness/rails/evolution/evolution_rail.py) 管理生命周期和质量门禁。协调器推荐单例不意味着所有入口已统一实例。

### 4.2 数据流与时序

#### 4.2.1 处理器挂载

规范入口经 demand 获取共享 TrajectorySpanProcessor，再交给 ObservabilityRuntime。追加处理器按对象身份去重，不合并不同实例。

在线 rail_factory 的默认实例、离线 ParallelRuntimeExecutor，以及 RSI backend 的 dataclass default_factory 仍可拥有独立 processor。RSI 可共享实例给派生 backend；不能把构造入口数量等同于实际重复捕获，也不能声称已全仓单例。宿主是否传入同一实例及获取释放顺序需组合验证。

#### 4.2.2 单 agent 回合的实时捕获

before_invoke 解析 session/member/trace，订阅 llm、tool 及窗口事件；after_model_call drain 后可将当前响应的 token IDs/logprobs 富化到最新 llm span。干净增量合入 scope 窗口并裁剪，窗口事件依赖按当前重放协议维护。

AFTER_TOOL_CALL 单独使用 callback_priority 偏移，让演进读者在工具 span 生产者之后执行；其他 hook 保持各自优先级。不能继续用统一 priority=60 推断工具触发失效。

processor issues、工具 JSON 载荷解析失败或 hook 必需类别缺失会阻止本次增量进入干净窗口；当前不再检查已弃用的 gen_ai.prompt.N 索引空洞。TrajectoryRail 的执行累加在门禁之前发生，异常增量可归档。

#### 4.2.3 在线 RL（ppo_turn）

在线工厂可初始化观测并挂 processor，但这不等于自动创建每个调用的 run root/AgentObservabilityRail。RLOnlineRail 按当前回调富化与降级路径准备 Trajectory；OnlineTrajectoryConverter 从非 compaction 的 llm span 生成 PerTurnSample，prompt 来自该次推理，response_text 来自正文 content；token 字段优先读取 evolution.rl.*，再按现有元数据回退。

SFT converter 同样跳过 compaction llm span，并通过独立正文提取器生成 response_text。无 span 的 fallback、跨 invoke 刷新和上传/WAL 是各 rail 的独立协议；不以基础字段修复宣称真实训练、网关或上传已验收。

#### 4.2.4 离线路径

[trajectory_to_rollouts](../../../../../openjiuwen/agent_evolving/agent_rl/schemas.py) 已跳过 compaction 推理，并从标准消息读取正文及独立 reasoning_content；不能把离线 Rollout 仍列为“压缩请求未处理”的路径。相应单测只证明转换语义，不证明奖励、训练或真实采集接线。

离线 collector 挂 RLRail、执行 agent，并在注销前读取轨迹；不能仅从 processor 已注册推断 agent 已有 root/rail。RSI evaluator 当前会开关 run span 并挂 TrajectoryRail，旧“RSI 不开 root”的结论不再适用于该入口。

TrajectoryExtractor 是旧 session tracer 的独立适配；当前 FileTrajectoryStore 保存/读取规范轨迹，不承担旧 step 记录自动升级。RoleFileTrajectoryStore 是有界角色诊断产物的专用覆盖写路径，不等于规范仓库的追加语义。

### 4.3 接口与数据模型

#### 4.3.1 处理器与信封

TrajectorySpanProcessor 提供 subscribe/unsubscribe/drain/suppress，订阅有类别、trace 和 pending 上限。异常转换以 issues/日志报告，不提供可靠持久化或后台队列保证。

Trajectory 资源属性使用 openjiuwen.trajectory_id、openjiuwen.trajectory.projection_version、gen_ai.conversation.id 等。当前投影版本为 1；openjiuwen.trajectory.schema_version 仍属于 span 事件契约，不能复用旧 0.2 投影含义。

#### 4.3.2 span 类别：两个分类器

processor 与读取分类器仍是两个实现。当前二者均排除 reasoning 子记录，并优先识别 v2 event；现代 chat/execute_tool 使用 operation 分类，不只依赖历史名称。它们对某些名称和类别的回退仍有差别，不能泛称两个分类器已完全统一。事件捕获和业务 llm/tool 预算也不应混淆。

#### 4.3.3 属性到投影字段的映射

标准消息取 gen_ai.system_instructions、input.messages、output.messages；工具取 gen_ai.tool.call.*；执行主体和 request purpose 取采集层显式字段。reasoning parts 转为 reasoning_content，不拼入正文。

RL 富化字段仍由 trajectory/schema.py 的 evolution.rl.* 管理；read_rl_fields 当前读取这些字段，并不自动改为消费观测层另一组 response token 属性。

#### 4.3.4 消息重建算法（`trajectory_to_messages`）

project_trajectory_messages 返回消息及 issues；trajectory_to_messages 是仅返回消息的便利入口，调用方如需质量判断应使用带 issues 的结果。

1. replay_windows 按 subject/epoch/sequence 重建基线与 delta，校验窗口引用和压缩关联。
2. 遍历推理和工具事实；compaction 请求不贡献消息。
3. 有窗口时按 message_id 合并出现身份，以调用 ID 确认工具结果，关联后续窗口与已记录 completion。相同文字但不同身份不会被全局去重。
4. 缺窗口时报告 missing_context_window，原样采用记录的 prompt，不猜测文本重叠；此降级不保证完整去重。
5. invoke_local 按最后真实 user 截取当前调用，跳过用于定位的 system-reminder 附件 user；它不是旧的 overlap 算法。
6. 最后按 fields 选择字段，默认不含 reasoning_content。

_longest_overlap 已移除，但新路径仍有排序、深拷贝和候选查找；不据此保证线性复杂度或长会话性能。窗口链按 subject 隔离，不等于最终消息视图已按主体自动拆分。

#### 4.3.5 派生产物

| 产物 | 当前边界 |
|---|---|
| 演进消息 | 带窗口身份的对话重建；缺窗降级有 issues |
| Rollout | 已过滤 compaction，响应正文与 reasoning 字段分开；接线、奖励与训练另验 |
| PerTurnSample / rail-v1 | 非 compaction 推理样本，独立 prompt、正文和 RL 字段 |
| sft-raw-v1 | SFT converter 的步骤与刷新协议，训练侧消费另验 |
| 评审索引 | 从规范 span 派生工具可读视图 |
| RSI 角色文件 | 专用有界诊断视图，不声称是通用完整归档 |
| Symphony 片段 | 执行片段投影，截断后缀容错与基础质量门禁分开 |

### 4.4 关键流程

#### 4.4.1 单 agent、sub-agent 与 Team 的差异

普通 rail 按 agent/session/member 管理窗口；Team mixin 按当前 recording root 的 trace 与 team 身份捕获，缺 root 时拒绝。select_member_spans 可显式筛选成员及可选后代，但不会自动为所有消费者按 execution.subject.id 分出独立消息对话。

v2 replay 的 subject/epoch 隔离已实现；跨主体消息呈现与训练分组仍是独立策略，不能用前者证明 G10 全部解决。

#### 4.4.2 窗口生命周期

干净窗口与完整执行归档分别累积。max_trajectory_spans 限制近期工作 span，v2 事件不占用该预算；EvolutionRail 当前调用 trim_trajectory_window，并对裁剪切断的窗口链补充可重放基线。该参数不是总体记录数或内存上限，也不限制 TrajectoryRail 的完整归档。

_scope_metadata/_trajectory_metadata 在新投影或读取时仍可生成 UUID。窗口、get_trajectory 返回值与归档没有统一稳定 trajectory_id 保证，跨产物关联仍需显式上下文。

#### 4.4.3 RSI 角色轨迹

RSI case_backend 当前显式开关 run root，角色 store 覆盖写有界的最新诊断视图，并可按配置合并调用。不要将这类紧凑角色记录与 FileTrajectoryStore 的规范追加记录混称为“所有存储只写规范 OTLP”，也不要据此认为其他无 root 调用方已自动补齐采集。

#### 4.4.4 评审工具

review.py 按规范 span 构建索引，Team 审核反馈可显式使用成员选择器。成员选择和终态完整 Team 轨迹均已有消费者，但其证据不能扩大为所有投影入口已按执行主体拆分。

### 4.5 配置与开关

EvolutionRail 要求显式 TrajectorySpanProcessor；max_trajectory_spans、触发点、async_evolution、并发演进和 disabled_skills 沿用当前 rail 参数。默认干净窗口上限与 pending 上限、归档上限是不同概念。

在线工厂读取 USE_RL_ONLINE_RAIL、训练 backend 和网关相关配置；processor 注册、run root、rail 安装、真实训练和上传分别核实。关闭某 rail 不等同于关闭共享 provider。

## 5. 关键决策与权衡 (ADR)

### 5.1 投影结果仍是规范 OTLP，派生视图读时计算

规范 Trajectory 不可变，读取器派生消息和样本；RSI 等诊断输出须明确专用形状。投影自身的版本使用独立资源键，避免与 v2 span 事件版本混淆。

### 5.2 进程内 SpanProcessor 订阅，而非回读导出器或独立埋点

保持采集事实与消费路径一致。demand 是推荐共享入口，已有调用方也能显式注入实例；不据接口约定宣称全仓实例唯一，也不以不同实例存在直接推断已经重复投递。

### 5.3 两种路由：trace 与 ContextVar

有明确 trace 时可接收 detached task 中同 trace 的结束 span；无 trace 时依赖当前活跃订阅上下文。路由隔离不是完整的执行主体对话筛选；实际混合入口需组合验证。

### 5.4 质量门禁宁可丢增量，也不让窗口带脏数据

基础门禁仍会拒绝无法解析的 JSON 工具载荷；这是干净窗口策略，不表示原始执行归档被同时丢弃。Symphony 已支持新旧两类完整截断后缀，且只在权威成功 span 等条件下保留成功事实；不能反向推广为基础门禁已容忍全部截断数据。

### 5.5 Team 单轨迹加成员选择器

保留 Team 整体事实与显式成员切片两种读取。默认视图如何处理 subagent/成员混合仍有限制，后续是否按执行主体分组需独立确认。

### 5.6 在线 RL 按 span 出样本，不做回合语义分段

RL/SFT converter 从当前合格推理 span 派生样本并排除 compaction。完整对话窗口、样本边界和训练网关处理不是同一层职责；基础访问器单测不证明实际训练结果。

## 6. 影响面与兼容性

### 6.1 BREAKING

当前正文按规范 OTLP、现代 operation、v2 窗口身份和独立 projection_version 描述。旧 step、旧版本键和旧 overlap 算法保存在历史原稿中，不声称当前 FileTrajectoryStore 或生产读取器自动升级所有旧格式。外部历史产物的导入兼容需单独确认。

### 6.2 与 SDD-0022/0024/0025 数据路径的分歧

本 D 已消费规范 v2 窗口与压缩关联事实，旧“完全不消费 v2”的边界已失效。采集/存储侧的寻址序列与流式帧仍是独立通道；本投影不回读导出文件或 Web SQLite。窗口重放协议的共享向量可证明相应本地语义，不代替宿主和训练端集成。

### 6.3 兼容保留

稳定 D 标识、历史 implementation 元数据、原日期和风险编号不变。现有 F 的唯一所属 D 不调整；相关章节仅作背景或消费侧引用。历史创建、审批和验收缺失时继续缺失，不以当前校准日期回填。

## 7. 测试与验证

已有测试源码覆盖：

| 入口 | 已有证据范围 |
|---|---|
| [test_messages.py](../../../../../tests/unit_tests/agent_evolving/trajectory/test_messages.py) | 工具三段链四条消息、身份重复、缺窗报告、compaction 排除、reasoning 按需选择 |
| [test_windows.py](../../../../../tests/unit_tests/agent_evolving/trajectory/test_windows.py) | 共享向量、subject/epoch、delta、坏基线、裁剪后重放 |
| [test_processor.py](../../../../../tests/unit_tests/agent_evolving/trajectory/test_processor.py) | 现代 operation、reasoning 排除、事件路由和订阅 |
| [test_spans.py](../../../../../tests/unit_tests/agent_evolving/trajectory/test_spans.py) | reasoning 与正文分开、标准字段、RL 字段和裁剪 |
| [test_trajectory_to_rollouts.py](../../../../../tests/unit_tests/agent_evolving/agent_rl/test_trajectory_to_rollouts.py) | 离线 Rollout 的 compaction 排除、响应正文/reasoning 独立及 RL token 字段 |
| [test_after_tool_call_trigger.py](../../../../../tests/unit_tests/harness/rails/evolution/test_after_tool_call_trigger.py) | 实际 callback manager 顺序下读到已结束工具 span 并触发 |
| [test_evolution_rail_cutover.py](../../../../../tests/unit_tests/harness/rails/evolution/test_evolution_rail_cutover.py) | 干净窗口、富化、跨 task 路由、scope 保留及至多一次归档 |
| [test_symphony_execution_fragments.py](../../../../../tests/unit_tests/harness/rails/evolution/test_symphony_execution_fragments.py) | 两类完整截断后缀和权威成功事实条件 |

仍需单独补证的测试缺口：

1. 缺窗、截断 JSON、坏窗口进入具体演进消费者后的取舍；不能以基础测试代替所有消费方。
2. RL/SFT converter 的 compaction、reasoning 组合断言和真实训练侧口径。
3. 同一 scope 多次读取/归档的 ID 关联、默认多主体混合与显式筛选。
4. demand/工厂/离线/RSI 多实例共存的捕获、释放和去重；无 root 入口的实际降级。
5. 长会话重放耗时、完整归档及去重集合增长。

本节链接现有测试与待验证条件，不将历史 F 的执行数量或当前基础单测当作真实训练、宿主和平台验收。当前执行结果在本次交付说明中报告。

## 8. 可观测性

processor issues、tool_payload_json_error、missing_required_span、missing_context_window 和 v2 重放问题需要区分来源。TrajectoryRail 可保留被干净窗口拒绝的执行事实。网关/WAL、角色文件与训练结果分别由各自产物验证；不新增或宣称已实现设计指标。

## 9. 风险与回滚

原 G1–G13 编号保留，完整原句和历史复现记录在历史附件。当前分类如下：

| 编号 | 当前状态与边界 |
|---|---|
| G1 | 窗口链按身份和调用 ID 重建已有实现及三段链测试；缺窗口时仍原样采用 prompt 并报告问题，不保证降级去重 |
| G2 | reasoning 已分离为 reasoning_content，默认消息视图和 RL/SFT 正文提取不拼接它；真实训练端口径另验 |
| G3 | 消息、离线 Rollout、在线 RL/SFT converter 已过滤 compaction；离线转换已有专门测试，真实训练消费和组合样本边界仍需验证 |
| G4 | processor 和读取分类器均排除 reasoning 子记录；不能继续称其必然占用窗口预算 |
| G5 | 基础 JSON 质量门禁仍拒绝坏载荷；Symphony 截断后缀已支持两种格式，原正则失配结论过时 |
| G6 | after_tool_call 专用 callback_priority 已让读者后执行，并有调度测试；旧“未测、无法触发”结论过时 |
| G7 | 在线工厂初始化并挂 processor，RSI 已开 root；其他入口仍依赖正确 root/rail 接线，不能整体宣告已解决 |
| G8 | metadata 投影仍可能生成新 UUID；稳定窗口/读取/归档 ID 尚未统一 |
| G9 | 投影已使用 projection_version=1 独立键；旧 0.2 与事件版本混用保留历史，不描述为当前冲突 |
| G10 | replay 已按 subject/epoch 隔离，Team 可显式选成员；默认最终消息视图仍未统一按执行主体拆分 |
| G11 | _longest_overlap 已移除；旧平方开销结论不再适用，新路径性能仍需压测 |
| G12 | demand 外的在线工厂、离线 executor、RSI 可自建/共享实例；实际重复捕获与关闭需组合验证 |
| G13 | 干净窗口上限不限制完整执行归档；累加器和 seen-spans 集合可能增长，归档大小/内存上限尚未统一 |

当前事实依据为 [消息投影](../../../../../openjiuwen/agent_evolving/trajectory/messages.py)、[版本](../../../../../openjiuwen/agent_evolving/trajectory/schema.py)、[rail 生命周期](../../../../../openjiuwen/harness/rails/evolution/evolution_rail.py)、[归档](../../../../../openjiuwen/harness/rails/evolution/trajectory_rail.py)、[在线工厂](../../../../../openjiuwen/agent_evolving/agent_rl/online/core/rail_factory.py) 与 [RSI 入口](../../../../../openjiuwen/rsi/harness_rsi/evaluator/case_backend.py)。

降级可停止对应演进/上传消费，但共享 provider、调用方注入实例和消费者生命周期须按所有权释放；不将删除某 rail 当作进程级观测自动关闭。

## 10. 开放问题 (Open Questions)

原 Q1/Q2/Q3/Q4/Q5 中关于窗口链、reasoning、compaction、reasoning 分类的部分已有实现，见 §4 和 §9；Q7 的 Symphony 后缀问题已有修正，但基础质量门禁策略仍待明确。

继续保留：缺窗及截断数据在各消费者的策略、Q6 的默认执行主体分组、Q8 的稳定 trajectory_id 与 RL 字段来源统一、Q9 的 processor 装配管理，以及 G13 上限和新算法性能。代码已实现的部分不再作为待开发清单；待验证不等同于未实现。

## 11. 评审记录 (Iteration Log)

以下为原评审记录，保持原文。当前用户确认仅用于本次校准及已实现范围的归档，不补填历史审批或验收。

| 轮次 | 日期 | 版本 | 评审人 | 结论 | 主要修改/讨论 |
|---|---|---|---|---|---|
| 1 | 2026-09-15 | 1 | @alan_cheng | draft | 初稿：由 agent-core `7e98a60f9` 逆向整理；记录统一 span 消费后的边界与 13 项已知缺口（G1 经合成用例复现） |

## 12. 实现记录与偏差

本节保留历史时间线与证据边界。当前代码是否实现以正文和源码为准，不把历史 commit 列表当作本次测试或验收记录。

### 实际实现

以下时间线完整保留历史基线，不作为本次重新执行或真实训练验证的证据。

| 时间 | commit | 内容 |
|---|---|---|
| 2026-02 至 04 | `4e96b1c36`、`20659e2f7` | 原始 step 形轨迹模块 |
| 2026-07 | `7216b8af6`、`fd6febc56` | 转向 OTLP 优先 |
| 2026-08-10 | `17bcd1d4a` | 规范 `Trajectory` 与存储边界 |
| 2026-08-11 | `89b9cbe8f`、`37ed41059` | 无状态访问器；通用观测迁到 `extensions.observability`，并在 provider 中注册 `TrajectorySpanProcessor` |
| 2026-08-12 | `8016d7ce1` | Evolution、SkillCreate、TrajectoryRail 与离线/在线 RL 切换到处理器；根 trace 捕获；`run_agent_and_collect_trajectory`；并行执行器共享处理器 |
| 2026-08-13 | `7d26aaad6`、`534e26095` | 离线工具隔离、删除旧实现；统一 `trajectory_to_messages` |
| 2026-08-18 | `ca99e37c1` | 拆出 `backends/rl`、`backends/sft` 的 rail 与转换器，`core/rail.py`、`rail_factory.py` |
| 2026-08-29 | `a51e9fe08`、`af3970ff3`、`e076d1a3e` | 读标准 GenAI 消息；flatten 时重建 tool_calls |
| 2026-09-03 | `544ea2838` | 每个事实一个 semconv 键；旧名只留在 `legacy.py` |
| 2026-09-05 | `2105c5e1c` | 按 GenAI operation 分类 span |
| 2026-09-10 | `c61caeec3` | 裁剪时保留 resource/scope 归属 |
| 2026-09-11 | `3b3a4c6a8` | 修复 SFT 上传问题 |

### 与设计的偏差

本次校准纠正了旧非目标、overlap 算法、处理器 reasoning 分类、工具回调顺序和投影版本键。旧 API 指南及原稿中关于“所有存储只写规范记录”“构造前必已接线”“所有归档都有 span 上限”的泛化说明不作为当前契约。

当前 FileTrajectoryStore、RSI 角色覆盖存储、完整执行归档与干净窗口须分别描述；旧 G1–G13 原文和全部历史测试记录完整保留在附件。

### 链接

- [采集层 F_110 的历史决策](../../../features/agent_teams/F_110_genai-semconv-canonicalization.md#决策)：标准字段迁移背景，直接归属仍是采集 D，不证明当前窗口链、G6 或真实训练已完成验收。
- [审核反馈版 F_73 的验证章节](../../../features/agent_teams/F_73_reviewer-feedback-skill-evolution-boundaries.md#验证)：成员筛选的消费侧证据，直接归属仍是审核反馈设计，不扩大为默认执行主体分组已实现。
- [采集 D](../D_20260915_otel-trajectory-collection/design.md)、[导出 D](../D_20260915_trajectory-langfuse-and-otlp-export/design.md) 分别维护上游事实与出口边界。

### 遗留与后续

保留 §7 测试缺口及 G5/G7/G8/G10/G12/G13 限制。没有直接归属 F 时不补造记录或挪用已有 F；历史 implementation.status 保留原值，当前生命周期以本 D 的 stage/status 管理。归档只确认 Core 已实现范围，不关闭未实现增强和待验证事项。

## 13. 参考与关联设计

- **SDD-0022**：轨迹观测框架。规范 span、处理器挂载、v2 事件定义。
- **SDD-0011**：可演进 Team 工作区。演进方写回的工作区，与本文的演进输入构成闭环。
- **SDD-0026**：前端轨迹 UI。与当前投影共享 v2 窗口事实；UI 数据面和真实呈现由所属设计维护，不能以本地重放测试代替平台验证。
