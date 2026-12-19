---
title: Agent Swarm（Agent Team）特性文档
author: alan_cheng
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: agent_swarm_overview
type: overview
legacy_type: D
modules:
- agent-teams
legacy_module_refs:
- openjiuwen/agent_teams
files: []
author_email: chengshuo5@huawei.com
---

# Agent Swarm（Agent Team）特性文档

## 概述

Agent Swarm 是一个多智能体协作编排框架，核心目标是让多个 AI Agent 以**团队**形式协同完成复杂任务。与单 Agent 独立工作不同，Agent Swarm 让一组 Agent 各司其职、通过任务分工与消息通信实现高效协作，从而应对单 Agent 难以胜任的复杂场景。

本文从概念层面介绍 Agent Swarm 的功能、原理、特性与优势，帮助读者理解其工作原理与能力边界。

---

## 核心概念

### 团队（Team）

团队是 Agent Swarm 的基本编排单元。一个团队由一个 Leader、若干 Teammate 和可选的 HumanAgent 组成，共享同一任务看板、消息通道和工作空间。

团队有两种生命周期模式：

| 模式 | 说明 | 典型场景 |
|------|------|---------|
| **临时团队** | 创建 → 运行 → 任务完成后自动解散 | 一次性项目、单次任务 |
| **持久团队** | 创建 → 运行 → 可暂停/恢复 → 跨会话持久存在 | 长期运营、持续迭代 |

### 角色（Role）

团队中的每个成员拥有明确的角色，角色决定了成员的权限、工具集和行为模式：

| 角色 | 职责 | 工具集 | 决策权 |
|------|------|--------|--------|
| **Leader** | 统筹规划、分配任务、审批决策 | 完整团队管理工具 + 共享工具 | 完整决策权 |
| **Teammate** | 执行被分配的任务、汇报进展 | 认领任务 + 共享工具 | 仅执行权 |
| **HumanAgent** | 人类在团队中的代理身份 | 查看任务 + 完成任务 | 签收与确认权 |

> **关键设计**：Leader、Teammate、HumanAgent 并非三个不同的类，而是同一个 `TeamAgent` 实例通过 `TeamRole` 切换行为。这种统一实现大幅降低了系统的复杂度，同时保证了角色行为的一致性。

### 团队模式（Team Mode）

团队模式决定了成员的来源和动态性：

- **Default（动态模式）**：Leader 拥有 `spawn_teammate` 工具（及按团队能力开启的 `spawn_human_agent` / `spawn_bridge_agent`；声明外部 CLI 时 `spawn_teammate` 可带 `cli_agent`），可按需动态创建成员
- **Predefined（预定义模式）**：成员在创建时固定，Leader 无法动态增减成员
- **Hybrid（混合模式）**：预注册基础成员，同时保留 Leader 动态创建新成员的能力

当未显式指定模式时，系统自动推断：如果预定义成员中存在非 HumanAgent 成员，则使用混合模式；否则使用动态模式。

---

## 协调原理

### 事件驱动架构

Agent Swarm 的核心协调机制是**事件驱动**。团队中的一切状态变化——成员加入、任务认领、消息到达——都会产生事件，事件通过 EventBus 统一分发到对应的处理器。

```
状态变化 → 产生事件 → EventBus 收集 → EventDispatcher 分发 → Handler 处理 → 触发行为
```

事件来源有两类：

1. **传输层事件**：来自消息通道的外部事件（如跨进程通信）
2. **内部轮询事件**：定时器周期性触发的事件，作为补偿机制——即使某个外部事件丢失，轮询仍能推动团队继续运转，避免陷入停滞

> **设计哲学**：协调层（Coordinator）不做业务决策，只负责唤醒（wake-up）。所有业务行为由 Agent 自身通过工具调用驱动。这保证了协调层的简洁性和可预测性。

### 六大协调处理器

| 处理器 | 监听事件 | 核心行为 |
|--------|---------|---------|
| **AgentLifecycleHandler** | 用户输入 / 待机 / 清理完成 / 工具审批结果 | 启动新一轮对话 / 中途介入引导（steer）/ 暂停轮询 / 关闭自身 |
| **MemberHandler** | 成员状态变化事件 | 广播成员状态变更 / 检测认领后停滞不前的任务 |
| **MessageHandler** | 消息 / 广播 / 收件箱轮询 | 处理未读消息 / 通知 HumanAgent 有新入站消息 |
| **TaskBoardHandler** | 任务认领 / 任务状态变化 | 定向分配任务 / 唤醒空闲 Agent |
| **StaleTaskHandler** | 任务轮询 | 检测认领后长时间未推进的任务（默认 120 秒超时）和长期无人认领的待处理任务 |
| **TeamCompletionHandler** | 任务轮询 / 任务列表清空 / 团队完成 | 判定团队是否已完成全部工作并触发完成事件 |

### 三类控制协议

协调层通过三类职责单一的最小接口（narrow protocol，即只暴露必要方法的窄接口）与 Agent 交互，从而把协调逻辑与业务逻辑解耦：

- **AgentRoundController**：控制单轮对话行为（投递输入 / 取消 / 恢复中断）
- **TeamLifecycleController**：控制 Agent 级生命周期（关闭自身）
- **PollController**：控制轮询行为（暂停 / 恢复）

---

## 任务管理

### 任务生命周期

任务是团队协作的核心载体。每个任务经历以下状态流转：

```
PENDING → CLAIMED → PLAN_APPROVED → COMPLETED
   ↘ BLOCKED → PENDING
   ↘ CANCELLED
```

- **PENDING**：任务已创建，等待认领
- **CLAIMED**：已被某个成员认领，正在处理
- **PLAN_APPROVED**：计划已获 Leader 批准，进入执行阶段
- **COMPLETED**：任务完成
- **BLOCKED**：任务被阻塞，等待依赖解除后回到 PENDING
- **CANCELLED**：任务被取消

### 任务依赖

任务之间可以建立依赖关系，形成有向无环图（DAG）。系统内置环检测机制，防止循环依赖导致死锁。

### Plan 模式审批流

在 Plan 模式下，Teammate 认领任务后需先制定执行计划，提交 Leader 审批：

```
Teammate 认领任务 → 制定计划 → 提交审批请求 → Leader 审批
    → 批准：Teammate 开始执行
    → 拒绝：Teammate 修改计划或释放任务
```

### 工具审批流

当 Teammate 需要调用高风险工具时，执行会被中断，向 Leader 发起审批请求：

```
Teammate 调用工具 → Rail 拦截 → 发起审批 → Leader 审批
    → 批准：恢复执行
    → 拒绝：中止当前操作
```

---

## 消息通信

### 通信模型

Agent Swarm 提供两种通信模式：

- **点对点消息**：成员 A 向成员 B 发送定向消息，只有 B 能收到
- **广播消息**：成员向全团队广播，所有成员都能收到

消息流经路径：

```
发送方 → 写入数据库 → 通过 Messager 发布事件 → 接收方收到事件 → 读取未读消息 → 标记已读
```

### 传输层

传输层是可插拔的，支持两种实现：

| 实现 | 适用场景 | 特点 |
|------|---------|------|
| **InProcessMessager** | 单进程部署 | 零序列化开销，共享内存总线 |
| **PyZmqMessager** | 跨进程部署 | ROUTER/DEALER 点对点 + PUB/SUB 广播，支持子进程 Agent |

---

## 成员生命周期

### 状态机

每个团队成员遵循严格的状态机模型：

```
UNSTARTED → READY → BUSY → READY
                ↘ PAUSED → RESTARTING → READY
                ↘ STOPPED → RESTARTING → READY
                ↘ SHUTDOWN_REQUESTED → SHUTDOWN → RESTARTING
                ↘ ERROR → RESTARTING / READY / SHUTDOWN
```

关键状态含义：

- **READY**：空闲，可接受新任务
- **BUSY**：正在执行任务
- **PAUSED**：自然轮次结束后的空闲（持久团队）
- **STOPPED**：外部停止，运行时被拆除
- **SHUTDOWN**：永久退场

> **幂等保证**：重复的状态转换（如从 READY 再到 READY）会被直接跳过，不写数据库、不发事件，从而避免无意义的 I/O 开销和事件风暴（短时间内涌现大量重复事件）。

### 启动模式

成员可以两种方式启动：

- **进程内模式（InProcess）**：以 asyncio.Task 运行，共享事件循环，上下文自动传播
- **子进程模式（Process）**：以独立进程运行，通过 ZMQ 通信，提供更强的隔离性

### 故障恢复

SpawnManager 管理成员进程的完整生命周期，包括：

- **心跳检测**：持续监控成员存活状态
- **自动重启**：成员崩溃后以指数退避策略自动重启（默认最多 3 次，间隔 2^attempt 秒）
- **状态对齐**：RecoveryManager 负责团队级容错，确保恢复后状态一致

---

## Human-in-the-Team（HITT）

HITT 是 Agent Swarm 的核心特性之一，允许人类以正式成员身份参与 AI 团队协作。

### 三种交互视角

| 前缀 | 含义 | 身份 |
|------|------|------|
| `# 消息内容` | 全局视角，消息直达 Leader | 旁观者 / 指挥者 |
| `$<名字> 消息内容` | 以注册的 HumanAgent 身份在团队内发言 | 团队成员 |
| `@<成员名> 消息内容` | 以外部用户身份向单个成员发定向消息；`@all` / `@*` 则广播给全体成员 | 外部操作者 |

### 分层开关

HITT 功能有双层控制：

1. **Spec 层**（`enable_hitt`）：能力上限，决定团队是否具备 HITT 能力
2. **Build 层**（`build_team(enable_hitt=...)`）：运行时开关，决定本次构建是否真正启用

### 运行约束

- HumanAgent 走标准的 spawn 流程，工具集被严格限制为仅查看和完成任务
- 分配给 HumanAgent 的任务在被认领后，其他成员无法重新分配或取消
- 发给 HumanAgent 的消息保持未读状态，通过轮询机制投递，与 Teammate 路径一致
- 团队事件流向 HumanAgent 时使用专门的 i18n 模板，以「控制者」指代真人

---

## 流式输出

### 跨成员流聚合

Agent Swarm 支持把所有成员的输出汇聚成一条统一的输出流。在进程内模式下，每个 Teammate 的 StreamController 会注册一个转发观察者（forward observer），把自身产生的输出分片（chunk）转发到 Leader 的输出队列，从而让全体成员的输出从同一条流流出。

```
Teammate A 输出 → forward observer → Leader 流队列 → 统一输出流
Teammate B 输出 → forward observer → Leader 流队列 → 统一输出流
Leader 输出    ──────────────────→ Leader 流队列 → 统一输出流
```

每个分片在入队前都会标注来源成员和角色，消费方据此即可区分每段输出属于谁。

### 流生命周期

流的终止不由单轮对话结束触发，而是由团队层显式动作控制：

- `pause_agent_team`：暂停流
- `stop_agent_team`：停止流
- `clean_team`：清理团队并关闭流

对于临时团队，`clean_team` 成功后自动置位完成标记，StreamController 在轮次结束时读取该标记并关闭流。

---

## 记忆系统

Agent Swarm 提供团队级记忆能力，支持成员间的知识共享和经验积累：

| 能力 | 说明 |
|------|------|
| **共享记忆** | 团队级别的知识库，所有成员可读写 |
| **成员记忆** | 每个成员独立的记忆空间 |
| **自动提取** | 对话过程中自动提取有价值的信息存入记忆 |
| **记忆工具集** | 成员通过工具主动检索和存储记忆 |

记忆存储路径：`{AGENT_TEAMS_HOME}/{team_name}/team-workspace/team-memory/`

---

## 模型池与分配

Agent Swarm 支持多模型部署，允许团队中不同成员使用不同的 LLM：

### 分配策略

| 策略 | 说明 | 适用场景 |
|------|------|---------|
| **RoundRobin** | 线性轮转所有模型端点 | 负载均衡 |
| **ByModelName** | 按模型名分组、组内轮转 | 按模型类型分流 |
| **Router** | 单端点路由，模型名唯一映射 | 简化配置 |

模型池中的每个条目包含 LLM 端点地址、凭证和 Provider 信息。`ModelRouterConfig` 提供便捷的配置入口，在构建时自动展开为完整的模型池配置。

---

## 安全与约束机制

### Rail 体系

Rail 是 Agent Swarm 的安全护栏机制，在 Agent 行为链路中插入检查点：

| Rail | 作用 |
|------|------|
| **TeamPolicyRail** | 分段式策略注入，按角色动态加载行为约束到 Prompt |
| **TeamToolRail** | 角色化工具注册，不同角色只能看到和使用授权的工具 |
| **FirstIterationGate** | 首轮就绪门控：等到 Agent 真正进入任务循环后，才放行外部的中途引导（steer）或追问（follow-up），避免过早投递导致丢失 |
| **TeamToolApprovalRail** | 工具审批中断，Teammate 调用高风险工具时需 Leader 审批 |

### Prompt 三层分层

Prompt 的组织遵循严格的分层原则，各层互不重叠：

1. **Policy 层**：角色身份定义（Leader 做什么、Teammate 做什么）
2. **Workflow 层**：操作步骤规范（先做什么、后做什么）
3. **Tool/Description 层**：工具语义说明（每个工具的用途、约束、成本）

---

## 可观测性

### 运行态监控

TeamMonitor 提供实时查询和事件流两种监控方式：

- **查询 API**：获取团队信息、成员列表、任务列表、消息记录
- **事件流**：异步迭代 MonitorEvent，实时感知团队状态变化

### OpenTelemetry 集成

Agent Swarm 内置 OpenTelemetry 支持，可将 Agent 行为和团队事件转化为分布式追踪 Span：

- 可配置采样率、脱敏规则
- 支持跨异步任务的 Span 传播
- 敏感数据自动脱敏（Prompt / Completion 可独立控制）

---

## 团队工作区

团队工作区提供跨成员的文件共享与协同能力：

| 维度 | 选项 |
|------|------|
| **模式** | LOCAL（本地）/ DISTRIBUTED（分布式） |
| **冲突策略** | LOCK（加锁）/ MERGE（合并）/ LAST_WRITE_WINS（最后写入胜出） |
| **文件锁** | 支持，防止并发写入冲突 |

> **工作区 ≠ Worktree**：Worktree 管理代码隔离（每个成员独立的代码副本），Workspace 管理产物协同（成员间共享的文件空间）。两者职责分离，互不干扰。

---

## 数据模型

### 数据库设计

| 类别 | 表 | 特点 |
|------|---|------|
| 静态表 | Team / TeamMember | 跨会话持久，记录团队和成员的基本信息 |
| 动态表 | TeamTask / TeamTaskDependency / TeamMessage / MessageReadStatus | 按会话创建，表名后缀 `_session_id`，会话结束后可清理 |

支持多种存储后端：SQLite（默认，WAL 模式）、PostgreSQL、MySQL、内存数据库。

动态会话表的设计确保了并发会话之间的零干扰——每个会话拥有独立的任务表和消息表。

---

## 运行时管理

### 运行时池

TeamRuntimePool 保证同一团队至多只有一个活跃实例，以团队名为唯一键。池中只持有 Leader 引用，Teammate 由 Leader 管理。

### 运行决策

系统用一个无副作用的决策表（依据团队当前状态查表得出结果，共 7 种）来决定本次运行应执行的动作：

| 决策 | 含义 |
|------|------|
| CREATE | 全新创建 |
| NEW_TEAM_IN_SESSION | 同会话新团队 |
| COLD_RECOVER | 冷恢复（从持久化状态恢复） |
| RESUME_FROM_PAUSE | 从暂停恢复 |
| REJECT_RUNNING | 拒绝（团队正在运行） |
| REJECT_ORPHANED | 拒绝（孤儿实例） |
| REJECT_INCONSISTENT | 拒绝（状态不一致） |

### 并发门控

InteractGate 负责协调「运行（run）」与「交互（interact）」两类操作的并发，通过 OPEN → CLOSING → DRAINED 的状态流转，确保二者不会同时改写团队状态而产生竞态。

---

## 国际化

Agent Swarm 全面支持中英文双语：

- **运行时字符串**：通过 i18n 模块的 `t(key)` 函数动态切换
- **Prompt 长文本**：按语言分目录存放（`prompts/cn/`、`prompts/en/`）
- **工具描述**：按语言分目录、语言内再按领域分目录存放（`tools/locales/descs/<lang>/<domain>/`，
  领域清单见 `tools/AGENTS.md`）

---

## 核心优势

### 1. 声明式装配

所有团队通过 `TeamAgentSpec(...).build()` 一条路径创建，无需关心内部工厂模式。Spec 是纯数据描述，build() 产出运行时对象，两者单向流动，Spec 不保留运行时引用，运行时对象不回写 Spec。

### 2. 角色统一实现

Leader / Teammate / HumanAgent 并非三个不同的类，而是同一个 TeamAgent 通过角色切换行为。这种设计消除了角色间的代码重复，同时保证了行为模型的一致性。

### 3. 协调与决策分离

协调层（Coordinator）只负责唤醒和事件分发，不做业务决策。所有业务行为由 Agent 自身通过工具调用驱动。这种分离使得协调层保持简洁，业务逻辑的变化不会影响协调机制。

### 4. 事件驱动 + 轮询补偿

事件机制提供低延迟的状态感知，30 秒一次的轮询作为补偿，防止事件偶发丢失导致团队停滞。这种混合策略在保证实时性的同时，提供了可靠性保障。

### 5. 可插拔基础设施

传输层（InProcess / ZMQ）、存储层（SQLite / PostgreSQL / MySQL / 内存）、Rail、Worktree 后端均可通过注册表替换，无需修改核心代码。

### 6. 幂等状态更新

相同的状态转换会被自动跳过，不产生数据库写入和事件发布。这避免了无意义的 I/O 开销和事件风暴，保证了系统在高频状态变更下的稳定性。

### 7. 人类深度参与

HITT 机制让人类不仅是旁观者，而是以正式成员身份参与团队协作。三种交互视角（全局视角、成员视角、操作者视角）覆盖了从指挥到执行的全场景需求。

### 8. 完善的安全护栏

四层 Rail 机制（策略注入、工具过滤、首轮门控、工具审批）构建了纵深防御体系，确保 Agent 行为始终在可控范围内。

### 9. 全链路可观测

从运行态监控到 OpenTelemetry 分布式追踪，Agent Swarm 提供了完整的可观测性支持，使得问题定位和性能分析有据可依。

### 10. 跨平台与多部署模式

支持进程内和子进程两种部署模式，适配从轻量级单进程到分布式多进程的不同规模需求。文件系统操作考虑了 Windows / macOS / Linux 全平台兼容性。

---

## 能力边界

### 当前支持

- 多 Agent 以团队形式协作完成复杂任务
- 动态创建和管理团队成员
- 任务分配、认领、审批、依赖管理
- 成员间点对点和广播消息通信
- 人类以正式成员身份参与协作
- 流式输出聚合与实时展示
- 团队级共享记忆与成员级独立记忆
- 多模型部署与灵活分配
- 故障自动检测与恢复
- 全链路可观测与安全护栏

### 暂不支持

- 不提供跨网络的分布式 Agent 编排（当前仅支持单机部署）
- 不提供 Agent 间的实时音视频通信
- 不提供可视化拖拽式编排界面（当前通过代码或 YAML 配置）
- 不提供 Agent 能力的自动发现与注册（成员需显式声明）
- 不提供跨团队协作（当前团队是隔离的编排单元）

---

## 术语表

| 术语 | 含义 |
|------|------|
| Team | 团队，Agent Swarm 的基本编排单元 |
| Leader | 团队领导者，拥有完整决策权和管理工具 |
| Teammate | 团队成员，执行被分配的任务 |
| HumanAgent | 人类代理，人类在团队中的正式成员身份 |
| HITT | Human-in-the-Team，人类参与团队协作的机制 |
| Spec | 声明式配置，描述团队的结构和行为 |
| Blueprint | 静态蓝图，构造时确定、生命周期不变的数据 |
| Rail | 安全护栏，在 Agent 行为链路中插入约束检查点 |
| EventBus | 事件总线，统一收集和分发事件 |
| Coordinator | 协调层，负责唤醒和事件分发，不做业务决策 |
| Messager | 消息传输层，支持进程内和跨进程两种实现 |
| StreamController | 流控制器，管理 Agent 的输出流生命周期 |
| SpawnManager | 启动管理器，管理成员进程的创建、心跳和重启 |
| RecoveryManager | 恢复管理器，负责团队级故障恢复和状态对齐 |
| ModelPool | 模型池，管理多个 LLM 端点和分配策略 |
| Workspace | 工作区，跨成员的文件共享与协同空间 |
| Worktree | 工作树，每个成员独立的代码隔离空间 |
| TaskBoard | 任务看板，团队共享的任务管理面板 |


## 原稿来源

本文从固定 develop 版本迁移，正文仅调整相对引用，原有业务描述与历史记录保留。完整原稿见 [固定 Git 版本](https://gitcode.com/openJiuwen/agent-core/blob/388467b6cfdb6e358ecae7240b78cb87220b58b2/.agents/agent-docs/designs/agent_teams/agent_swarm_overview.md)，Git 原稿的 SHA-256 为 `3e73bc6838859371337a2962d562559e106c009f4d2480ce0dac4d4e8fb3f99d`。
