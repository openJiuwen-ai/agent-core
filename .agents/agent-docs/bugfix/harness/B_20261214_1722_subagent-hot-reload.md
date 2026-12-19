---
id: B_20261214_1722_subagent-hot-reload
title: 子智能体热重载残留旧配置、能力绑定和待登记项
type: B
author: 聪
author_email: changyucong1@huawei.com
modules: [openjiuwen/harness]
files:
  - openjiuwen/harness/deep_agent.py
  - openjiuwen/harness/manifest/meta_elements.py
  - openjiuwen/harness/subagent_compose.py
  - openjiuwen/harness/schema/config.py
  - openjiuwen/harness/schema/deep_agent_spec.py
  - openjiuwen/harness/rails/sys_operation_rail.py
  - tests/unit_tests/harness/test_subagent_compose.py
designs: [D-20261204-1106-subagent-catalog-extension]
design_note: null
---

# 子智能体热重载修复记录

## 现象与影响

在同一个 DeepAgent 上安装、卸载扩展，事件登记的同名预制项沿用旧配置。删除后重新登记触发 `Subagent ability already bound`。首次初始化前删除的预制项仍会被登记。仅新建实例核对最终名单会漏掉这些问题。

## 根因与修复决策

旧实现按名称保留实例，删除只改变名单，待登记队列只追加。删除和注册独立生效后，注册失败也能触发删除，因而卸载时同样会遇到残留的能力绑定。按 [S_18](../../specs/harness/S_18_subagents-and-lifecycle.md#构建前的扩展事件) 同步运行时状态，保留两个独立事件和共享派发工具。扩展声明常省略工作区和操作环境，派发时应沿用父级操作环境并保留每次派发的独立目录。

## 回归证据与适用范围

修复前使用 Swarm 的扩展管理器安装 ZIP，在同一实例调用 `configure` 和 `ensure_initialized`，复现了 `browser_agent` 及 `plan_agent` 的重复绑定。重建同一实例的配置与新建实例需分别验证。

- 在本地 Core 工作区用 Python 3.11 运行子智能体、DeepAgent、注册总线、工厂、运行时和资源相关测试，773 项通过。新增 9 项覆盖同名覆盖和更新、空缺恢复、初始化前删除、注册回调期间重载、保留独立动态登记及派发环境。采用真实本地文件操作校验父级允许路径可读、边界外路径被拒绝。
- 用 Python 3.12 和本地 Core 运行 Swarm 的扩展示例、管理适配器及注册分流测试，94 项通过。使用 ZIP 在同一实例安装、卸载并重配，验证 Code 的 `plan_agent` 与 Deep 的 `browser_agent` 删除后恢复，重复注册失败时仍保留删除，`research_agent` 覆盖和恢复正常。
- Swarm 的 AgentServer 仍导入旧的 `permission_engine.models`。仅在隔离测试进程补入 Swarm 固定版本的旧权限包搜索路径后，子智能体操作环境、扩展和重载范围测试 64 项通过。未启动完整服务或调用模型。

## 2026-12-15 专家子代理的同名覆盖

先选中带子代理的专家，再安装同名扩展。旧逻辑只按名称匹配加载记录，把上轮扩展配置当成仍需保留的专家配置。反过来先卸载专家，按名称解绑又会移除同名扩展。现在按模板加载 ID 保存原配置，撤销专家时核对当前配置对象，并保留其他子代理正在使用的派发 Rail。

在本地 Python 3.12 环境用同一主代理验证静态和事件登记、两种卸载顺序、连续替换、加载失败和专家切换。新增 6 项单测通过。使用临时专家模板和原有 ZIP 复验，7 项删除保护及 2 项覆盖恢复均通过。卸载覆盖包后创建的新实例恢复专家配置，已卸载包的工具消失。

另用本地模板验证人设、工具、技能、Rail、模拟 MCP、子代理模型及失败回滚，6 项通过。现有 `test_deep_agent_spec_load_e2e.py` 在修复前后均为 1 项通过、5 项失败，涉及结束原因字段、空技能目录和重复技能加载断言。

## 2026-12-15 PR 4523 回归验证

重复构建会产生新的卡片 ID 和 Rail 实例。现在按构建时的声明快照和工厂返回的有效配置判断变化。重复热重载保留原绑定，修改迭代上限、显式 ID、模型或 Rail 参数时重新登记。给工厂产物补来源时仅复制缺少来源的配置，Swarm 保存的预置项与实际派发使用同一份配置。

扩展单独指定工作区时，新的本地操作环境沿用父级命令限制，并将文件访问限制在指定目录。父级使用远端沙箱时，显式工作区需配套指定操作环境。专家继续使用原派发逻辑。同名扩展登记被拒或抛出异常时，恢复仍在使用的专家，跳过已经卸载的专家。此处理不撤销预置项的删除。

使用两个本地仓的 Python 3.12 环境验证。Core 相关测试 756 项通过。Swarm 相关测试 799 项通过，14 项依赖 Windows 的测试跳过。原环境下有 20 项依赖平铺的示例 ZIP，2 项受 macOS 文件监听器启动失败影响，修改前的两个提交也复现了相同的 22 项失败。复测只在临时目录平铺原包，并在测试进程中使用轮询监听。另用临时模板和示例包验证专家资源、覆盖和删除保护，24 项通过。

## 2026-12-15 同路径更新工具和 Rail

在 Code 模式中，扩展替换 `plan_agent` 后仅更新工具或 Rail 源文件，重新构建的配置已读取新实现，实际派发仍复用了旧绑定。原因是登记时只记录声明，路径、类名和参数都没有变化。另一个影响因素是 Python 的时间戳字节码缓存，等长改写且保留时间戳时旧缓存仍能命中。

对文件形式的子代理工具和 Rail，在加载时从同一份源码计算 SHA-256 摘要并编译。摘要只进入本次构建的声明快照，不写回原始声明。该判断只覆盖直接引用的 Python 文件。

在 Core `3cd749c79` 和 Swarm `2d4710efc` 上应用本次修复后，Python 3.12 下 `test_reload_picks_up_package_source_edits_without_manifest_changes` 的工具和 Rail 两个用例均由失败转为通过，重复加载相同内容仍保留绑定。另用 Code 模式重新创建子代理，确认新实例调用的工具返回新版结果，Rail 也完成了新版初始化。修改文件加载或声明比较逻辑后应同时重验这两条路径。

## 防错与后续

热重载应同时检查实际派发配置、能力、派发工具描述和加载记录。事件回调返回时只移除原队列中的任务，若已发生重载则核对生效的声明及卡片，再处理迟到的绑定。CLI 的重载通知及 Swarm 权限模块迁移另行处理。
