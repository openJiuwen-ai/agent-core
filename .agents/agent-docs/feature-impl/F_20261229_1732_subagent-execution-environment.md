---
id: F_20261229_1732_subagent-execution-environment
type: F
title: Work 和 Code 子 Agent 继承主 Agent 的执行环境
author: "聪"
author_email: "changyucong1@huawei.com"
modules: [subagents, harness]
files:
  - openjiuwen/harness/deep_agent.py
  - tests/unit_tests/harness/test_deep_agent.py
designs: [D-20261229-1608-subagent-execution-environment]
---

# Work 和 Code 子 Agent 继承主 Agent 的执行环境

2026-12-29，依据[精简设计](../designs/active/D-20261229-1608-subagent-execution-environment/design.md)及[实例装配契约](../specs/harness/S_02_deep-agent-architecture.md)，在 agent-core `a147ae15f` 与 JiuwenSwarm `2a1103247` 的本地工作区实施。

`DeepAgent` 的实例开关默认关闭。新建子实例经 `_finalize_new_subagent` 绑定父级当前的解析函数，子级显式配置优先。预建实例可被复用，保持原配置。每次调用工具重新解析，避免固化环境快照。只继承函数，不传递开关，不改变主实例装配或工具执行逻辑。

Swarm 在 `agents/harness/work/spec.py` 和 `server/runtime/agent_adapter/interface_code.py` 开启继承。Markdown 与 Symphony 直接创建子实例，分别在 `code_agent_rail.py` 和 `symphony/task_tool.py` 调用同一绑定方法。Team 保持隔离。

## 验证

- 修改前 Work、Code 的标准、Markdown、Symphony 六个用例均未得到父级解析函数。修改后真实 Shell 依次读到 `dev:parent` 和 `ci:parent`，Team 三项隔离用例持续通过。
- 定向 pytest 回归中 Core 703 项通过，Swarm 607 项通过，跳过 5 项原生 Windows 用例和 1 项已标记不稳定的浏览器用例。
- Work、Code 分别以模拟模型、真实 Runner 和 Shell 经过 TaskTool、SessionSpawnExecutor、SubagentControl 验证变量删除、配置更新和关闭后恢复。未连接真实模型或远程沙箱。

Swarm 联调使用本地可编辑的 Core。发布时需配套包含上述接口的 Core 版本。
