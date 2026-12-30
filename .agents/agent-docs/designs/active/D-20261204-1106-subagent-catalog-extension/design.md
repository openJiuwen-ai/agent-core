---
id: D-20261204-1106-subagent-catalog-extension
title: 扩展包增删 SubAgent 的事件扩展方案
slug: subagent-catalog-extension
status: in-development
stage: active
author: 聪
author_email: changyucong1@huawei.com
reviewers: []
created: 2026-12-04
updated: 2026-12-15
domain: harness
modules: [core/events, core/extension, harness, jiuwenswarm/server/runtime, jiuwenswarm/agents/swarm]
tags: [subagent, subagent-spec, extension, events, ops]
scope: Deep 和 Code 模式在构建前依次触发 subagent.dispose、subagent.register，支持预置子代理的移除、扩展子代理的注册和热重载，保留专家的独立生命周期。
related: []
type: D
files: []
---

# 扩展包增删 SubAgent 的事件扩展方案

## 1. 方案概览

主 Agent 创建或热重载时，宿主根据当前模式和配置声明预置子代理。扩展包通过两个独立的事件调整名单，先触发 `subagent.dispose`，再触发 `subagent.register`。宿主只构建最终保留的子代理。

删除和注册独立生效。扩展包要替换一个可移除的预置子代理，先删除原名称，再注册同名实现。若注册失败，该名称保持空缺。停用或卸载扩展包后，宿主从当前预置配置重新计算名单。

## 2. 事件与装配顺序

```mermaid
flowchart TD
    A["按模式声明预置子代理"] --> B["subagent.dispose 收集可移除的名称"]
    B --> C["合并删除请求并移除预置项"]
    C --> D["汇总剩余名称和宿主预留名称"]
    D --> E["subagent.register 校验新增声明"]
    E --> F["构建最终名单中的 SubAgentSpec"]
    F --> G{"宿主登记方式"}
    G -->|静态| H["写入运行配置"]
    G -->|事件| I["初始化时通过 agent.register 绑定"]
    I --> J["更新派发工具和可用类型"]
    H --> J
```

| 阶段 | 处理器输入 | 处理器输出 |
| --- | --- | --- |
| `subagent.dispose` | `SubagentDisposeInput(language, names)`，名称限于可移除的预置项 | `SubagentDisposeOutput.names`，请求移除的名称集合 |
| `subagent.register` | `SubagentRegisterInput(language, names)`，包含删除后仍被占用的名称 | `SubagentRegisterOutput.specs`，新增子代理的声明 |
| `agent.register` | 宿主选择通过事件登记的单个子代理配置 | 按原有的登记流程接受或拒绝绑定 |

前两个事件发生在逐项构建和登记方式分流之前，因此也覆盖静态装配的预置项。宿主通过 `compose_subagent_specs` 组织两次事件。没有扩展总线时沿用原名单。扩展使用现有的 `register_event_handler`，两个事件各有独立的注销句柄。

## 3. 名称与来源

| 当前来源 | 扩展包请求删除 | 扩展包请求同名注册 |
| --- | --- | --- |
| 可移除的预置项 | 该项从本轮名单移除 | 名称仍被占用时拒绝，删除成功后可注册 |
| 宿主稍后注入的 `general-purpose` | 保留宿主配置 | 当前模式允许且配置启用时预留名称，其他情况下按普通名称校验 |
| 已加载专家的子代理 | 保留专家配置 | 允许扩展覆盖。撤销覆盖后恢复仍在使用的专家版本 |
| 其他扩展包本轮新增的子代理 | 删除阶段只处理预置项 | 已占用的名称拒绝重复注册 |

`general-purpose` 依赖主 Agent 的工具和 Rail，宿主在这些资源就绪后才创建它。Deep 模式下，`general_agent.enabled` 开启，且会话模式以 `agent` 开头或子模式为 `plan` 时，宿主把名称传入 `reserved_names`。注册校验和实际注入共用同一套条件。

专家仍由模板独立装配。加载专家时沿用原有的重名校验与整批失败回滚。专家已加载后，扩展可在重载时覆盖其子代理。若先卸载专家，后续撤销覆盖时该专家保持卸载状态。专家和扩展均可带有 `package:` 来源前缀，恢复时还需核对模板加载记录。

## 4. 扩展包示例

下面的包在 Code 模式下替换可移除的预置 `plan_agent`。只需新增或只需删除时，注册对应的一个处理器即可。

```python
from openjiuwen.harness.subagent_compose import (
    subagent_dispose_handler,
    subagent_register_handler,
)


class Extension:
    def register(self, registrar):
        registrar.register_event_handler(
            "subagent.dispose",
            subagent_dispose_handler(["plan_agent"]),
            {},
        )
        registrar.register_event_handler(
            "subagent.register",
            subagent_register_handler(["override_plan_agent/agent"]),
            {},
        )
```

`override_plan_agent/agent` 是相对于包根目录的路径。该目录包含 `.subagent.json`、角色文件及声明引用的资源。也可以直接传入 `SubAgentSpec`。扩展包声明的 `display.events` 应与订阅的事件一致。

```json
{
  "agent_name": "plan_agent",
  "persona": {"dir": "persona"},
  "tools": [{"file": "tools/read_plan.py", "class": "ReadPlanTool"}],
  "rails": [
    {"type": "core.sys_operation", "params": {"read_only": true}},
    {"file": "rails/plan_checks.py", "class": "PlanChecksRail"}
  ],
  "skills": ["skills/planning"]
}
```

文件路径必须落在包目录内。声明中的工具和 Rail 由宿主加载，包内技能在派发时挂载到子代理的工作区。文件 Rail 按单次派发隔离实例状态。

## 5. 关键决策

| 编号 | 决策 | 理由 |
| --- | --- | --- |
| D-01 | 先删除，再注册，两次事件分别处理失败 | 同名替换须先释放名称，注册失败时保留已完成的删除 |
| D-02 | 使用 `SubAgentSpec` 声明子代理 | 扩展可以复用宿主的模型、工具和工作区装配逻辑 |
| D-03 | 专家独立装配，保留被覆盖的原配置 | 仅靠名称和来源无法还原专家的工具、模型与提示词 |
| D-04 | 包变更后重新计算名单并热重载 | 让已有会话和新建会话使用相同声明，已派发任务继续运行 |
| D-05 | 按处理器和声明分别隔离错误 | 单个扩展出错时保留其他有效结果 |
| D-06 | 在构建前调整名单 | 覆盖静态和事件登记两条路径，避免构建已删除的预置项 |
| D-07 | 分别提供删除和注册处理器 | 允许单独订阅、注销和复用标准校验 |
| D-08 | 区分可删除名称与注册时已占用的名称 | 保护延迟注入的预置项，同时允许未启用该预置项的模式使用同名扩展 |
| D-09 | 比较声明与直接引用的 Python 源文件内容 | 路径、类名和参数相同时仍能识别实现更新，未变化的声明继续复用原绑定 |

## 6. 模块职责

| 编号 | 位置 | 职责 |
| --- | --- | --- |
| I-01 | Core `core/events/builtins/event_types/subagent_events.py` | 定义两个事件及各自的输入输出校验 |
| I-02 | Core `harness/subagent_compose.py` | 汇总删除、注册结果，构建最终声明 |
| I-03 | Core `SubAgentSpec`、`SubAgentConfig` | 记录来源及判断重载所需的声明信息 |
| I-04 | Core `harness/resources` | 解析包内声明并校验资源路径 |
| I-05 | Core `DeepAgent`、`extension_binder` | 维护实际绑定、待登记队列和专家原配置 |
| I-06 | 发布装配 | 由出包流程匹配两个仓的版本 |
| I-07 | Swarm `interface_deep.py`、`interface_code.py`、`subagent_roster.py` | 在 Deep 和 Code 模式下逐项声明预置子代理，组装后分流 |
| I-08 | Swarm `extensions_v2`、`AgentManager` | 包变更后通知已有会话刷新 |
| I-09 | Core `subagent_dispose_handler`、`subagent_register_handler` | 处理名称、包内相对路径及直接传入的声明 |
| I-10 | Core `manifest/meta_elements.py`、`PackageSkillRail` | 加载文件工具及 Rail，为每次派发提供包内技能 |

## 7. 异常处理

- 删除处理器失败时，其他处理器的有效删除继续生效。若整个删除事件失败，注册阶段按原有占用名校验。
- 标准注册处理器遇到重名或声明加载失败时，丢弃该处理器的这一批新增项。其他处理器的结果及已完成的删除保留。
- 扩展声明进入构建阶段后，每项应生成一个同名的 `SubAgentConfig`。构建失败或实际名称与声明不符时，只跳过该项。预置项构建错误继续上抛。
- 扩展覆盖专家时，若 `agent.register` 拒绝绑定，应保留仍然有效的专家子代理。该恢复规则只适用于已加载的专家。
- 包安装状态与单个子代理注册结果分别记录。用户可通过 `subagent_list` 的 `available_types` 核对当前派发入口和类型。

## 8. 热重载

创建和重载都从当前模式的预置声明开始。空闲会话收到配置刷新后重新装配，忙碌会话在下一轮应用变更。已派发的任务继续使用各自的实例。

事件登记的子代理按名称和有效声明比较。文件工具和 Rail 从同一份源码计算摘要并编译，文件内容变化时替换原绑定。相同内容重复加载时复用原绑定。该比较覆盖声明直接引用的 Python 文件，未追踪间接导入的模块。

## 9. 验证场景

| 编号 | 场景 | 预期结果 |
| --- | --- | --- |
| V-01 | 注册包内声明 | 新类型可派发，工具、Rail 和技能可用 |
| V-02 | 移除静态和事件登记的预置项 | 两类预置项都跳过构建 |
| V-03 | 交换两个互不冲突的包的安装顺序 | 最终可派发的名称集合一致 |
| V-04 | 安装、停用、重新启用及卸载扩展包 | 已有和新建会话随有效扩展更新 |
| V-05 | 同名替换时删除成功、注册失败 | 名称保持空缺，其他有效注册保留 |
| V-06 | 扩展项构建失败或实际名称不符 | 仅该项被跳过 |
| V-07 | 扩展请求删除专家子代理 | 专家原配置保留 |
| V-08 | 专家和扩展同名，分别测试加载、卸载顺序 | 先加载专家时可覆盖，撤销覆盖只恢复仍在使用的专家。后加载专家时沿用模板重名检查 |
| V-09 | 缺少总线或尚未安装扩展 | 保持原有装配结果 |
| V-10 | Deep 和 Code 模式无扩展 | 预置项的提示词、工具、迭代上限和分流方式与原配置相同 |
| V-11 | 在 WebUI 安装后查询并派发，再卸载 | 可用类型与后续派发能力一致 |
| V-12 | Team 成员未接入名单事件 | 保留原装配路径 |
| V-13 | 两个包注册同名子代理，或一个包删除另一包新增的子代理 | 保留已占用的名称，删除范围限于可移除的预置项 |
| V-14 | 扩展仅注册 `general-purpose` | 启用该预置项时拒绝同名注册，其他情况下允许注册 |
| V-15 | 同目录仅更新工具或 Rail 的直接源文件，再次派发 | 文件大小和修改时间相同也使用新实现，内容不变时复用原绑定 |

## 10. 范围边界

名单事件覆盖接入该流程的 Deep 和 Code 模式。直接传入运行配置的调用方与未接入总线的 Team 成员沿用原流程。专家模板保留独立的装配及卸载机制。宿主延迟注入的 `general-purpose` 仅参与占用名校验。

## 11. 修订记录

以下记录按时间保留。12 月 14 日和 15 日的调整分别替代早期单事件方案和专家同名处理方案。

| 日期 | 确认方 | 内容 |
| --- | --- | --- |
| 2026-12-04 | 需求方 | 前提：通过 ops / 事件扩展机制实现，全局生效 |
| 2026-12-04 | 需求方 | SubAgent 通过 `SubAgentSpec` 声明；实例仍由 `create_deep_agent` 创建 |
| 2026-12-04 | 需求方 | 扩展不控制专家里的 SubAgent；重名时沿用现有报错 |
| 2026-12-05 | 需求方 | 按“精简易懂”重写全文，决策不变 |
| 2026-12-05 | 需求方 | 事件改名为 `subagent.compose`（原 `agent.catalog`），相关类型与文件名同步 |
| 2026-12-07 | 需求方 | 对照代码评审后调整：compose 前移到逐项 build 之前、event / 静态分流之前（D-06）；输入去掉 `parent_agent`；jiuwenswarm 改为复用现有 `extensions_v2`；provider 型 spec 的名字改为 build 后核对；`general-purpose` 与 team 成员列为已知限制 |
| 2026-12-07 | 需求方 | 新增辅助函数 `subagent_compose_handler`，扩展包常规只提供数据（D-07、I-09）；确定多包规则：同名新增非法、删除只针对预制项（D-08） |
| 2026-12-09 | 需求方 | 包作者只定义 rail 和 tool，如何挂到 SubAgent 上由 `subagent_compose_handler` 负责（D-09、I-10） |
| 2026-12-14 | 需求方 | 删除与注册拆为两个事件，先删除后注册，各自独立生效 |
| 2026-12-15 | 需求方 | 允许覆盖已加载的专家子代理，保留专家删除保护。启用的延迟预置项保留名称，热重载识别工具和 Rail 源文件的变化 |

## 12. 参考

- [S_18 构建前的扩展事件](../../../specs/harness/S_18_subagents-and-lifecycle.md#构建前的扩展事件)
- [实施与决策归档](../../../feature-impl/F_20261209_1010_subagent-catalog-extension_subagent-compose-extension.md)

- [F_10 agent.register](../../../../../openjiuwen/core/events/docs/features/F_10_ev10-agent-register-ops.md)
- [F_28 SubAgent 登记事件桥接](../../../feature-impl/F_20261112_subagent-registration-event-bridge.md)
- [Events 设计概览](../../../../../openjiuwen/core/events/docs/designs/events-overview.md)
- [Extension 详细架构](../../../../../openjiuwen/core/extension/docs/designs/extension-architecture.md)
