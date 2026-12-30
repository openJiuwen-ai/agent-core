---
id: D-20261229-1608-subagent-execution-environment
type: D
title: Swarm 子 Agent 的工具执行环境继承
slug: subagent-execution-environment
status: in-development
stage: active
approved-date: 2026-12-29
author: "聪"
author_email: "changyucong1@huawei.com"
reviewers: []
created: 2026-12-29
updated: 2026-12-29
domain: harness
modules: [subagents, harness, jiuwenswarm/agent-harness, jiuwenswarm/code-agent, jiuwenswarm/symphony-integration]
files:
  - openjiuwen/harness/deep_agent.py
tags: [swarm, subagent, execution-environment]
scope: Swarm Work、Code 模式按配置新建子 Agent 时传递 ExecutionEnvironment 的解析能力，保持工具调用隔离
related: []
---

# Swarm 子 Agent 的工具执行环境继承

## 1. 方案摘要

**本次仅支持 Swarm 的 Work 和 Code 模式下新建的专属子 Agent 继承主 Agent 配置的 `ExecutionEnvironment`。** 上游负责在创建子实例前绑定主 Agent 的 `ability_manager.execution_environment_resolver`，本方案不依赖具体配置来源。

建议在创建子 Agent 时绑定同一个解析函数。每次子 Agent 执行工具时，自己的 `AbilityManager` 调用这个函数，取得当次的 `ExecutionEnvironment`。父子 Agent 各自管理工具和调用生命周期。

例如，Code 主 Agent 的解析函数返回 `BUILD_PROFILE=dev`，子 Agent 运行 Bash 时应读到 `dev`。将配置改为 `ci` 后，同一子 Agent 下次运行 Bash 应读到 `ci`，已经启动的命令仍使用 `dev`。

## 2. 现状与范围

| 环节 | 当前实现 | 拟调整行为 |
| --- | --- | --- |
| 主 Agent 装配 | [DeepAgentSpec.build](../../../../../openjiuwen/harness/schema/deep_agent_spec.py) 在有构建上下文时绑定本 Agent 的解析函数 | 保持原有绑定流程，Swarm 在 Work、Code 主实例上开启继承 |
| 子 Agent 创建 | [DeepAgent.create_subagent](../../../../../openjiuwen/harness/deep_agent.py) 将配置交给各工厂创建实例。复用系统操作对象也不会传递解析函数 | 新建、归当前父实例独占的子 Agent 在返回前完成绑定 |
| 工具执行 | [AbilityManager._execute_single_tool_call](../../../../../openjiuwen/core/single_agent/ability_manager.py) 取自己的解析函数，缺省使用空环境，再进入本次调用的作用域 | 沿用现有逻辑，保留无解析函数时的隔离行为 |

扩展包注册的子 Agent 与内置子 Agent 适用同一继承规则。扩展包如何设置或修改主 Agent 的环境不在本次范围内。`agent.spec.build` 和 `DeepAgentSpec` 均不增加环境配置字段，也不新增环境写入接口。

不写进程环境，不复制会话变量，不修改提示词、模型工具参数、权限、工作目录或 `SysOperation`。外部 MCP 服务、独立 CLI、第三方 Harness 与整个 Team 模式不在范围内。浏览器等专用子 Agent 只覆盖经同一工具执行链路启动的命令。

## 3. 设计约束

- [工具执行契约 S_05](../../../specs/harness/S_05_tools-contract.md) 定义单次调用的环境作用域。[原设计记录](../../../feature-impl/F_20261104_1720_tool-execution-environment.md) 要求无解析函数时保持隔离。本方案只增加受控的子实例绑定步骤，保留这条规则。
- 子 Agent 装配依据 [S_02](../../../specs/harness/S_02_deep-agent-architecture.md)、[S_10](../../../specs/harness/S_10_subagent-runtime.md) 及实际工厂分支。
- 普通内置子 Agent、已启用的扩展子 Agent、Markdown 自定义 Agent 和 Symphony 专家节点沿用主 Agent 的 `values` 与 `overrides`。
- **评审重点**是扩展子 Agent 可接触到父级工具环境中的变量。如果某类扩展被部署方认定为独立执行主体，建议该类保持隔离。首版不引入变量名过滤配置。预建、可能共享的实例默认排除，原因见第 5 节。

## 4. 传递时序与方案取舍

```mermaid
sequenceDiagram
    participant P as 主 Agent
    participant C as 新建子 Agent
    participant M as 子 Agent 的 AbilityManager
    participant R as 绑定父上下文的解析函数
    participant T as Shell 或代码执行工具
    P->>C: 按配置创建专属实例
    P->>M: 满足继承条件时绑定解析函数
    loop 每次子 Agent 工具调用
        C->>M: 执行工具
        M->>R: 解析当前策略
        R-->>M: 返回本次 ExecutionEnvironment
        M->>T: 在独立作用域内执行
        T-->>M: 返回工具结果
        M-->>C: 恢复作用域并交回结果
    end
```

| 候选 | 影响 | 建议 |
| --- | --- | --- |
| 直接绑定已有解析函数 | 兼容常驻实例，每次调用都能读取已提交配置。沿用现有解析成本 | 采用 |
| 创建时复制一份环境快照 | 常驻子 Agent 看不到后续配置修改或撤销，创建入口还需处理异步读取 | 暂不采用 |
| 让无解析函数的工具沿用外层上下文 | 无关 Agent 也可能读到调用者身份，破坏现有隔离测试 | 排除 |

## 5. 详细设计

### 5.1 主 Agent 声明是否允许继承

仅在 `DeepAgent` 实例上设置 `inherit_subagent_execution_environment`，默认关闭。Swarm 的 Work、Code 在主实例构建完成后开启。保留 `BuildContext`、`DeepAgentSpec.build` 和 Team 的原有逻辑。

### 5.2 仅给新建的专属实例绑定

建议在 `DeepAgent` 增加可供宿主调用的 `bind_subagent_execution_environment(child)`。调用方须确认子实例是本次新建且由当前父 Agent 独占。以下为绑定逻辑示例。

```python
def bind_subagent_execution_environment(self, child):
    if not self.inherit_subagent_execution_environment:
        return
    resolver = self.ability_manager.execution_environment_resolver
    manager = child.ability_manager
    if resolver is None or manager.execution_environment_resolver is not None:
        return
    manager.execution_environment_resolver = resolver
```

- **优先级**。子级已有解析函数时完全保留，包括显式返回空环境的函数。只传递解析函数，子实例的继承开关保持原值。
- **复用边界**。`create_subagent` 遇到已构建的 `DeepAgent` 会原样返回。该分支不修改实例，避免同一对象被两个父 Agent 交替使用时串用身份。由 `subagent_spawn` 新建并留在当前父会话内的常驻实例属于专属实例，继续复用已绑定的函数。
- **直接赋值**。保留绑定方法的对象和所属上下文，避免使用 lambda 包装。Swarm 自动权限检查会识别解析函数的类型及来源。环境值不得写进日志、事件、序列化配置或子 Agent 检查点。

### 5.3 创建入口

| 入口 | 拟接入位置 |
| --- | --- |
| [task_tool](../../../../../openjiuwen/harness/tools/subagent/task_tool.py)、[subagent_spawn](../../../../../openjiuwen/harness/subagent_runtime/session_manager.py)、[sessions_spawn](../../../../../openjiuwen/harness/task_loop/session_spawn_executor.py) | 在 `DeepAgent.create_subagent` 的新建分支统一收尾。通用、扩展和专用工厂都经过此处。保留预建分支的原有返回逻辑 |
| Swarm 自定义 Markdown Agent | `server/runtime/agent_adapter/code_agent_rail.py` 的 `AgentTool._create_sub_agent` 直接调用 `create_deep_agent`，在返回前调用同一绑定方法，覆盖前台与后台派发 |
| Swarm Symphony 专家节点 | `agents/harness/common/rails/symphony/task_tool.py` 的 `_ExpertNodeTask._create_subagent` 直接建子实例，完成创建后调用同一绑定方法 |

Swarm 路径相对 `jiuwenswarm/` 包。所有接入点都应在子 Agent 首次运行前完成绑定。无需在每个 Bash 工具或派发工具内重复解析环境。

### 5.4 每次执行、失败与恢复

[执行环境合并](../../../../../openjiuwen/core/sys_operation/execution_environment.py)沿用原顺序，优先级从低到高为执行端基础环境、`values`、工具显式参数、`overrides`。保留 `None` 的删除语义。沙箱只接收增量。父工具本次调用的显式参数不成为子 Agent 的默认值。

- 解析失败时本次工具调用报错，命令不得启动，不回退到空策略或旧值。工具异常或取消时按已有作用域清理逻辑恢复。
- 常驻实例再次接收任务时，沿用同一解析函数。后台任务保留启动时的执行环境。冷恢复经 `SubagentSessionManager.restore → create` 重新绑定当前主 Agent的解析函数。
- 配置内容变化与替换解析函数是两件事。前者在下一次解析时生效。若宿主整体替换父上下文或解析函数，旧子实例仍持有原绑定；此时应随父实例退役并按新上下文重建。首版不承诺跨父实例热切换。

## 6. 实施边界与兼容

1. **agent-core** 在 `DeepAgent` 增加实例开关与绑定方法，各工厂沿用现有分支并经 `_finalize_new_subagent` 同时处理环境和工作目录。工具执行和恢复机制保持不变。
2. **JiuwenSwarm** 在 `agents/harness/work/spec.py` 和 `server/runtime/agent_adapter/interface_code.py` 开启主实例的继承开关，补齐两个直接创建入口。发布时使用包含该接口的 agent-core 版本。

## 7. 验收方案

以下是预期结果，实施后通过真实工具输出或副作用验证。测试使用临时变量及独立工作目录。

| 场景 | 通过条件 |
| --- | --- |
| 标准派发、扩展和两个直接创建入口 | 各自经实际派发后运行允许的命令，读到父级测试变量 |
| 模式边界 | Work、Code 空策略保持原行为，绑定测试解析函数后子工具读到对应值。Team 主实例保留自己的解析函数，子实例不继承 |
| 常驻、更新与恢复 | 同一个解析函数先返回 dev，随后返回 ci，常驻子实例下次执行时读到 ci。对指定变量返回 `None` 后，即使执行端有同名变量，子命令也读不到它。后台命令仍读到启动值。冷恢复后取到当前策略 |
| 并发与独立实例 | 两个主 Agent 并行派发时环境相互隔离。预建实例、子级独立解析函数及未开启继承的 SDK 实例保持原行为 |
| 失败、取消和覆盖优先级 | 解析失败无命令副作用。执行中取消后外层环境恢复。空值删除、显式参数与强制覆盖均符合第 5.4 节 |
| 远端与权限 | 沙箱请求仅携带环境增量。自动权限检查仍能识别原解析函数，沿用原有判断。日志和任务记录不新增环境内容 |

回归入口包括 [工具环境隔离测试](../../../../../tests/unit_tests/core/sys_operation/test_execution_environment.py)、[子实例创建测试](../../../../../tests/unit_tests/harness/subagent_runtime/test_session_manager.py)，以及 Swarm 的 `tests/unit_tests/agentserver/test_subagent_execution_environment.py` 和 `tests/unit_tests/agentserver/permissions/test_native_path_alignment.py`。

## 8. 评审与开发交接

2026-12-29，用户确认此次范围仅为子 Agent 继承主 Agent 配置的 `ExecutionEnvironment`，并要求开始开发。同日用户明确仅接入 Work、Code，Team 模式保持原状。
2026-12-29，用户确认精简方案。主 Agent 的环境配置由上游负责，实例级开关取代此前的构建上下文方案。后续变更与验证见[实施记录](../../../feature-impl/F_20261229_1732_subagent-execution-environment.md)。
