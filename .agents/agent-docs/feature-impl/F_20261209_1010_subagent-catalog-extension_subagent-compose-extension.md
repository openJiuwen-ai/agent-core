---
id: F_20261209_1010_subagent-compose-extension
title: 扩展包通过 subagent.dispose 和 subagent.register 管理子代理
type: F
author: 聪
author_email: changyucong1@huawei.com
modules:
  - openjiuwen/core/events
  - openjiuwen/harness
  - jiuwenswarm/agents/harness
  - jiuwenswarm/server/runtime/agent_adapter
  - jiuwenswarm/extensions_v2/management
files:
  - openjiuwen/core/events/builtins/event_types/subagent_events.py
  - openjiuwen/harness/deep_agent.py
  - openjiuwen/harness/rails/sys_operation_rail.py
  - openjiuwen/harness/subagent_compose.py
  - openjiuwen/harness/schema/deep_agent_spec.py
  - openjiuwen/harness/schema/config.py
  - openjiuwen/harness/extension_binder.py
  - openjiuwen/harness/resources/extension_resolver.py
  - openjiuwen/harness/resources/extension_loader.py
  - openjiuwen/harness/manifest/meta_elements.py
  - openjiuwen/harness/manifest/builtin_elements.py
  - openjiuwen/harness/rails/skills/package_skill_rail.py
  - tests/unit_tests/harness/test_subagent_compose.py
designs: [D-20261204-1106-subagent-catalog-extension]
design_note: null
path_date: '2026-12-09'
path_topic: subagent-catalog-extension_subagent-compose-extension
path_date_note: 原稿 .agents/agent-docs/features/F_20261209_1010_subagent-compose-extension.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '10:10'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261209_1010_subagent-compose-extension.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 05475cc315ca2cf85ca3c9ba743b81989b43cda0
  migration_sha256: 8ea1d7151661e8539c1374d8ad54514e1bd7ec87868f46cef4df136ca314e3e8
- migration_source: .agents/agent-docs/features/F_20261209_1010_subagent-compose-extension.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 05475cc315ca2cf85ca3c9ba743b81989b43cda0
  migration_sha256: 8ea1d7151661e8539c1374d8ad54514e1bd7ec87868f46cef4df136ca314e3e8
migration_source: .agents/agent-docs/features/F_20261209_1010_subagent-compose-extension.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: 05475cc315ca2cf85ca3c9ba743b81989b43cda0
migration_sha256: 8ea1d7151661e8539c1374d8ad54514e1bd7ec87868f46cef4df136ca314e3e8
---

# 扩展包通过 subagent.dispose 和 subagent.register 管理子代理 实施与决策归档

## 2026-12-29 直接编辑子代理名单

两个事件共用 `SubagentOutput.subagents`。扩展按名称找到预置声明后调用列表的 `remove(spec)`，未命中时跳过。新增时调用 `append(spec)`。宿主仍逐个校验处理器的修改范围。当前契约见 [S_18](../specs/harness/S_18_subagents-and-lifecycle.md#构建前的扩展事件)。

同一批子代理声明首次引用包内文件时解析包根目录，后续资源复用该目录。包内技能和普通技能分别保留声明顺序。回归覆盖混合技能、同名技能整批拒绝、路径越界、事件失败回滚和子代理运行时。Python 3.11 下相关测试 778 项通过，2 项 Windows 专用测试跳过。

本轮后续移除了注册和删除两个辅助函数，扩展统一自行编写处理器。声明目录的包边界校验移到 `load_subagent_spec`。Python 3.11 下复测子代理组合、资源加载和事件总线，484 项通过，2 项跳过。

Python 3.11 下运行 `tests/unit_tests/harness/test_subagent_compose.py` 和 `tests/unit_tests/core/events`，448 项通过，2 项跳过。覆盖了连续删除多个预置项、不同处理器重复删除同名项、跳过不存在的名称和保护扩展来源的声明。

## 2026-12-15 预置名称保护与实现更新

当前装配顺序和失败处理以 [S_18](../specs/harness/S_18_subagents-and-lifecycle.md#构建前的扩展事件) 为准。12 月 9 日的初版实现和 12 月 14 日拆分时的联动回滚方案仅供追溯。

- Swarm 在注册前预留本轮需要延迟注入的 `general-purpose`。名称校验与实际注入共用模式判断，避免提前构建子代理，也保留关闭预置项后扩展对该名称的使用权。
- Core 在加载文件工具和 Rail 时保留源文件的内容摘要。比较对象身份会让每次装配都更换绑定，只比声明又会漏掉同路径更新，详见[热重载修复记录](../bugfix/harness/B_20261214_1722_subagent-hot-reload.md#2026-12-15-同路径更新工具和-rail)。

## 2026-12-15 热重载与派发边界

按 [S_18](../specs/harness/S_18_subagents-and-lifecycle.md#构建前的扩展事件) 比较有效配置。Swarm 的预置工厂按名称读取上下文，单看工厂参数会漏掉迭代上限的变化。对声明直接构建的工具和 Rail 保留构建输入，对 Provider 产物保留其解析结果。补来源时使用浅拷贝，避免污染共享配置或复制运行时句柄。

专家与扩展都使用 `package:` 来源，派发时用模板加载记录区分两者。同名扩展注册失败只恢复仍在使用的专家，删除和新增事件继续独立生效。

## 2026-12-15 恢复被扩展覆盖的专家子代理

按 [S_18 的专家覆盖规则](../specs/harness/S_18_subagents-and-lifecycle.md#已加载专家与同名扩展)，文件模板和内存模板都在绑定成功后按加载 ID 保留子代理配置引用。名称和来源可以识别冲突，却无法重建被覆盖的工具、模型与提示词。保留原对象可避免重新加载专家时重复执行其他资源的绑定。两种卸载顺序及回归证据见[热重载修复记录](../bugfix/harness/B_20261214_1722_subagent-hot-reload.md#2026-12-15-专家子代理的同名覆盖)。

## 2026-12-15 查询可派发类型

在已有 `subagent_list` 中增加 [S_18 规定的类型分组](../specs/harness/S_18_subagents-and-lifecycle.md#构建前的扩展事件)，沿用无参数调用和实例字段。查询直接使用当前派发工具的允许名单。静态配置缺少扩展类型，追踪文件异步落盘，实例记录也无法表示尚未派发的类型。保留原有扩展事件和实例生命周期。

本地 Core 使用 Python 3.11，测试进程从本地缓存加载 `socksio`。运行子代理工具、Rail、运行时、热重载和 DeepAgent 等 512 项测试通过。Swarm 使用 Python 3.12 和本地 Core，扩展管理、AgentServer、权限与派发等 603 项测试通过。同一父会话中安装、停用、启用和卸载示例包，分别核对结构化输出与模型可见文本。新增两个类型后首次查询从 6 个变为 8 个，移除同步入口后其分组为空，恢复后再次列出两个类型。子代理使用固定回复，卸载其扩展后实例仍为 idle。在线模型选用工具及最终回答未验证。

## 2026-12-14 简化扩展处理器调用

拆分后每个处理器只接收一个参数，函数名已经说明操作。两个处理器都支持直接传入列表，继续兼容原有的 `remove=` 和 `add=` 写法。事件触发顺序和失败隔离规则保持不变。

## 2026-12-14 已有实例热重载

扩展包变更后，已有实例与新建实例按同一份声明决定后续派发。运行时同步范围和操作环境继承见 [S_18](../specs/harness/S_18_subagents-and-lifecycle.md#构建前的扩展事件)，原先未验证的删除与恢复场景见[故障记录](../bugfix/harness/B_20261214_1722_subagent-hot-reload.md)。

## 2026-12-14 删除和注册独立生效

本次修订替代下方事件拆分时按来源联动回滚的处理方式，保留先删除、后注册的顺序。当前契约见 [S_18 构建前的扩展事件](../specs/harness/S_18_subagents-and-lifecycle.md#构建前的扩展事件)。

- 同一个扩展包可以同时删除预制项、注册其他子智能体。按包回滚会让一个注册错误撤销整包的删除，还会丢弃同包其他处理器已经提交的新增声明。现在删除结果只包含预制名称集合，注册结果只包含新增声明。新增声明继续携带来源，便于定位名称冲突。
- 宿主分别处理两次事件触发的异常。删除失败时按原名单注册，注册失败时沿用删除后的名单。同名替换的注册失败会留下空缺。禁用或卸载扩展后，宿主从预制声明重新计算名单。
- Core（Python 3.11）运行 `test_subagent_compose.py`、`test_event_bus_*.py` 和 `test_events_contract.py` 共 121 项通过，覆盖重名、声明加载失败、事件异常、输出类型错误和异步取消。
- Swarm（Python 3.12，本地 Core）运行 `tests/unit_tests/extensions_v2/management/` 共 269 项通过，含 6 项 ZIP 示例测试。故障示例更新为 `example.register-failure`。19 项本地 CLI 测试因环境禁止监听回环端口而失败。AgentServer 适配器测试受旧权限模块导入路径影响，未完成验证。

## 2026-12-14 事件拆分

本次修订替代原记录中 D-01 和 D-07 的单事件、单处理器接口。原设计与下方 12 月 9 日的验证记录保留为历史依据。当前契约见 [S_18 构建前的扩展事件](../specs/harness/S_18_subagents-and-lifecycle.md#构建前的扩展事件)。

- 单独新增和删除各有独立的事件、输入输出及注销句柄。原 `subagent.compose` 停止登记。扩展包的 `display.events` 与入口代码按实际动作同步迁移。
- 同名替换要求先腾出名字，故先收集 `subagent.dispose`，再处理 `subagent.register`。直接在第一阶段改写宿主名单会导致新增声明加载失败时丢失原项，因此按来源保留删除请求，最后合并。`compose_subagent_specs` 继续作为宿主统一入口。
- Python 3.11 下 `tests/unit_tests/harness/test_subagent_compose.py` 33 项通过。合并 `tests/unit_tests/core/events` 后 351 项通过，2 项跳过，2 项 REST 工具测试因无法解析 `example.com` 失败，原分支复测同样失败。
- 使用 Swarm 兼容版本的 Core 副本在 Python 3.12 下验证，Deep、Code 和扩展管理等 10 个测试文件共 255 项通过、1 项跳过。10 个示例 ZIP 在两个 Core 版本上均通过 Registry 安装、重载、卸载和名单核对。Swarm 固定依赖升级仍单独处理。

## 2026-12-09 初版归档

以下章节保留当时的接口、实现、验证和遗留项，当前扩展开发示例见[设计方案](../designs/active/D-20261204-1106-subagent-catalog-extension/design.md#4-扩展包示例)。

### 关联依据

- 设计：[D-20261204-1106-subagent-catalog-extension](../designs/active/D-20261204-1106-subagent-catalog-extension/design.md)。
- 日期：2026-12-09。
- 实际实施范围：agent-core 的 I-01 至 I-05、I-09；jiuwenswarm 的 I-07、I-08。I-06（升级 jiuwenswarm 固定的 agent-core 版本）未落地，见“已知遗留”。
- 两个仓的改动均在各自的 `feat_subagent_extension` 分支工作区，尚未提交。

### 实际实现与开发决策

#### agent-core

- **事件**：`subagent.compose`，输入 `SubagentComposeInput(language, specs)`，输出 `SubagentComposeOutput(specs)`。输入输出校验要求名字非空且唯一。CORE Handler 原样返回名单。
- **公共函数**（`openjiuwen/harness/subagent_compose.py`）：
  - `compose_subagent_specs(specs, bus, language)`：触发事件并返回最终名单。无总线、事件抛异常或输出类型不对时返回原名单。未标来源的项标为 `preset`。
  - `compose_deep_agent_spec(spec, context)`：从 build context 取总线，返回 SubAgent 已增删的 spec 副本。
  - `build_composed_subagents(...)`：逐项 build。预制项行为不变；扩展新增项必须恰好得到一个同名 `SubAgentConfig`，否则只丢弃该项并记 error。
  - `subagent_compose_handler(add, remove)`：生成扩展包注册用的 Handler。只删预制项，新增项标 `package:<包 id>`，相对路径只能落在包根目录内。
- **来源字段**：`SubAgentSpec.origin`、`SubAgentConfig.origin`。provider 型 spec 在 `SubAgentSpec.build` 内回填。
- **加载**：`load_subagent_spec` 从 `.subagent.json` 目录得到 `SubAgentSpec`。
- **重名报错**：`_bind_subagent` 在已绑定项有来源时，报错追加 `(origin: ...)`。
- **包作者只写类和声明（D-09、I-10，2026-12-09）**：示例包真实运行时暴露出三处要包作者自己接线的地方，现改由加载逻辑承担。
  - `.subagent.json` 的 `rails` 可写 `{"type", "params"}` 引用内置 rail。只对 `load_subagent_spec` 打开，AgentTemplate / Plugin 的 manifest 不变；`type` 未注册时加载报错。
  - `skills` 生成一条 `core.package_skills` rail。原来写入 `SubAgentSpec.skills` 只会让 SubAgent 去自己工作区的 `skills/` 找，包内 skill 实际读不到；SubAgent 沙箱也读不到包安装目录，所以改为拷到 `<工作区>/package_skills/`。
  - `harness.rail.file` 构造的 rail 在未自带 `fork_for_agent` 时补上一个，`create_subagent` 每次派发因此得到新实例。这一条对所有文件 rail 生效（含 AgentTemplate 的 SubAgent），不限于 compose。
  - 没做：文件 Tool 仍是所有派发共用一个实例；`.subagent.json` 不支持 `max_iterations`。

#### jiuwenswarm

- **先声明后构建**：新增 `agents/harness/common/subagent_roster.py`。适配器把每个预制 SubAgent 登记为“名字 + 构建函数”，compose 之后只构建留下来的项。
  选这个做法是因为现有构建函数依赖适配器上的运行时对象（rails、浏览器运行时、记忆 rail），无法写成可序列化的 spec 字段。
- **Deep 模式**：`_build_configured_subagents` 拆为 `_declare_configured_subagents`（声明）和 `_finalize_configured_subagents`（收尾）。
  新增 `_compose_configured_subagents`，在创建和重载两处调用；返回 `None` 时走原路径。
- **Code 模式**：有总线且 core 支持时，`convert_code_config_to_deep_agent_spec` 为每个预制 SubAgent 生成一个 spec（provider `jiuwenswarm.code.subagent_item`）；否则保留原来的单个 bundle spec。
  创建和重载两处在 build 之前调用 `compose_deep_agent_spec`。适配器上保存的 spec 仍是声明时的版本，composed 版本只用于当次 build。
- **环境同步**：浏览器和 MCP 凭据的环境变量同步原先夹在构建过程中，现登记为 roster 的前置步骤，即使预制项全部被删除也会执行一次。
- **包变更后重载（I-08）**：`PackageManagementAdapter` 新增 `on_packages_changed` 回调。安装、导入、卸载、重载、启停成功后，
  调用 `AgentManager.reload_agents_config(get_config(), None)`，与 MCP 变更后的做法一致。空闲会话立即重载，运行中的会话在下一轮重载。
  回调失败只记 warning，不改变包管理的返回结果。
- **兼容旧 core**：`supports_subagent_compose()` 检测不到新能力时，Deep 和 Code 都走原路径。

### 与设计的偏差

| 设计 | 实际 | 原因 |
| --- | --- | --- |
| `DeepAgentSpec.build` 在逐项 build 之前调用公共函数 | compose 在调用方的异步位置完成，`resolve_parts` 只负责 build | `build` / `resolve_parts` 是同步方法，不能等待事件触发 |
| 事件输入字段 `entries`，条目类型 `SubagentComposeEntry` | 字段为 `specs`，直接放 `SubAgentSpec` | 条目只包了一层 spec，没有额外信息 |
| 增删记录以 `subagent_compose_trace` 返回 | 只写日志 | 没有消费方 |
| provider 型 spec 的 `origin` 由公共函数回填 | 在 `SubAgentSpec.build` 内回填 | 直接调用 `spec.build` 的路径也能带上来源 |
| jiuwenswarm 预制项改为可序列化的 `SubAgentSpec`，复用 `_code_subagent_spec` | 每个预制项一个 provider 型 spec，构建函数留在适配器 | 见上文“先声明后构建” |
| D-04：扩展包变更后重建 DeepAgent 才生效 | 复用现有重载（热重配） | 热重配会整体替换 `deep_config.subagents`，派发和工具描述都读这份名单；实测替换后被删项查不到、新增项可查到 |

team 成员不经过 compose，与设计第 3 节、第 10 节的范围一致。

### 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 | 实际结果 | 未覆盖项 |
| --- | --- | --- | --- | --- |
| 2026-12-08，agent-core 新增单测（V-01/02/03/05/06/09/13） | 工作区，基于 `e7b6cc1ea`，Python 3.11 | `pytest tests/unit_tests/harness/test_subagent_compose.py` | 23 通过 | 无 |
| 2026-12-08，agent-core 回归 | 同上 | `pytest` 跑 core/events、core/extension、harness 相关目录、agent_teams/harness | 通过；`core/extension/data/test_store.py::test_case_aliases_cannot_cross_package_files_on_windows` 失败，该模块未改动 | 未跑全量 |
| 2026-12-09，jiuwenswarm 新增单测（V-10 及增删、卸载恢复、分流） | jiuwenswarm 工作区，基于 `9af3a405b`；core 为固定版本 `786194219` 加本次改动；Python 3.12 临时环境 | `pytest tests/unit_tests/agentserver/test_subagent_compose_extension.py` | 9 通过 | 无 |
| 2026-12-09，包变更后重载 | 同上 | `pytest tests/unit_tests/extensions_v2/management/test_management_recovery.py` | 12 通过（含 1 个新增） | 未在真实会话上验证重载后的名单 |
| 2026-12-09，jiuwenswarm 回归 | 同上 | `pytest tests/unit_tests/agentserver tests/unit_tests/agents tests/unit_tests/common/test_browser_decision_config.py -n 6` | 13940 通过，11 失败 | 见下 |
| 2026-12-09，旧 core 路径 | jiuwenswarm 工作区 + 未改动的固定版本 core | 14 个 SubAgent 相关测试文件 | 427 通过，3 跳过；新增测试文件整体跳过 | 无 |
| 2026-12-09，热重配替换名单 | agent-core 工作区 | 脚本：`DeepAgent.configure` 两次，第二次把 `b` 换成 `c` | `b` 查不到，`c` 可查到 | 只验证了静态写入的项 |
| 2026-12-09，包内只写类和声明（I-10） | agent-core 工作区，基于 `e7b6cc1ea`，Python 3.11 | `pytest tests/unit_tests/harness/test_subagent_compose.py` | 27 通过（新增 4 个） | 无 |
| 2026-12-09，I-10 回归 | 同上 | `pytest` 跑引用 `meta_elements` / `extension_loader` / `extension_resolver` / `builtin_elements` 的 15 个测试文件和 `tests/unit_tests/harness/rails` | 1565 通过，1 失败：`test_tool_expert.py::test_host_catalog_reaches_the_leader_tool_rail` 在执行沙箱里写 `~/.openjiuwen` 被拒 | 未跑全量；该失败未在沙箱外重跑 |
| 2026-12-09，示例包真实派发路径 | 同上，示例包 `example.code-review-agent` 1.3.0 | 脚本：compose → build → `create_deep_agent(restrict_to_work_dir=True)` → 先后 `create_subagent` 两次并初始化 | 两次派发各自的 `ReviewDisciplineRail` 不是同一实例；skill 从各自 `sub_agents/<id>/package_skills` 经沙箱读到；工具为 `emit_review_finding` 加只读文件工具 | 未调用模型；未在 swarm 服务上验证 |
| 2026-12-09，I-10 在 swarm 固定的 core 上 | `agent-core-swarm-pin` 工作区打同一补丁，jiuwenswarm 的 Python 环境 | `pytest tests/unit_tests/harness/test_subagent_compose.py`；jiuwenswarm `pytest tests/unit_tests/agentserver/test_subagent_compose_extension.py` | 27 通过；9 通过 | 无 |

回归中的 11 个失败逐个串行重跑并与未改动的基线对比：`test_cron_runtime.py` 7 个、`test_worker_completion_replies.py` 2 个在基线上同样失败；另 2 个串行通过。

开发中引入并已修复的回归：重载时无条件传 `composed_subagents`，导致 `test_agent_reload_scope.py` 6 个失败；改为只在 compose 生效时传参。

### 验证结论

- 已证明范围：agent-core 的事件、增删规则、故障隔离和来源标记；jiuwenswarm Deep 和 Code 模式在不装包时结果一致、装包后按名增删且被删项不构建；包变更成功后触发重载。
- 未覆盖：V-04、V-07、V-08、V-11、V-12 没有对应的自动化用例；jiuwenswarm 未在真实服务上端到端验证。
- 可支持的交付判断：agent-core 可独立交付；jiuwenswarm 需先完成 I-06 才能联调。

### 已知遗留

| 遗留项 | 性质 | 影响 | 后续入口 |
| --- | --- | --- | --- |
| I-06：jiuwenswarm 固定的 agent-core 版本未升级 | 未实现 | 现有固定版本下 jiuwenswarm 走原路径，功能不生效。本分支基于的 core 已把权限引擎迁到 `agent_shield`，jiuwenswarm 有 16 个文件仍引用旧路径，直接升级会导入失败 | agent-core 改动提交并推送后，jiuwenswarm 升级固定版本并适配权限引擎迁移 |
| 走 event 登记的预制项在重载后被删除 | 未验证 | 只按代码判断会从名单移除，未实测 | 联调时验证 |
| team 成员不经过 compose | 设计范围外 | 扩展包不影响 team 成员的 SubAgent | 另行设计 |
| 端到端 V-11 | 未验证 | 无 | I-06 完成后在 WebUI 验证 |
| 同一种 SubAgent 并行派发时共用一个 sys_operation | 观察到，未在 swarm 上复现 | 验证脚本里先后初始化两个 `code_review_agent`，前一个的沙箱根被后一个覆盖，前一个再读自己工作区被拒。与本特性无关，预制 SubAgent 同样如此 | 另行确认是否为缺陷 |
