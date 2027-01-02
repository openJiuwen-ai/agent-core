---
id: B_20261127_1737_traced-tool-timeout
title: 调用追踪导致 Bash 自定义超时失效
type: B
author: MengHan18
author_email: hanmeng22@huawei.com
modules:
  - openjiuwen/core/single_agent
files:
  - openjiuwen/core/single_agent/ability_manager.py
  - tests/unit_tests/core/single_agent/test_ability_call_timeout.py
designs: []
design_note: 修复已有工具调用预算契约，无新增 API 或独立设计。
---

# 调用追踪导致 Bash 自定义超时失效

## 现象与根因

Bash 输入 `timeout=3000` 时，应有 3000 秒执行期限和 30 秒清理窗口。
开启调用追踪后，资源管理器返回 `_TraceProxy`。AbilityManager 用 `isinstance(tool, Tool)`
判断是否调用 `get_call_timeout`，代理未通过判断，错误退回默认 300 秒。
该问题属于公共工具执行路径，不能据此认定只影响 minimal 或所有历史版本均受影响。

## 修复与边界

按对象是否提供可调用的 `get_call_timeout` 决定是否调用，沿用代理已有的属性转发。
不依赖代理私有字段，不移除追踪，不统一延长默认超时。
注册工具和按名称回退查找两条路径均生效；Bash 的参数上限、清理窗口、后台启动预算不变。
契约位置：[S_05 工具契约，不变量 4](../../specs/harness/S_05_tools-contract.md)。

## 验证

基于 `6eea74b47` 工作区，Windows、Python 3.13.5，使用 JiuwenSwarm 现有虚拟环境，
`PYTHONPATH` 指向本仓源码。修复前已复现代理预算为 300 秒，而直接调用为 3030 秒；
注册与回退路径的自定义预算均被提前取消。

修复后以下定向测试共 57 项通过：

- `tests/unit_tests/core/single_agent/test_ability_call_timeout.py`
- `tests/unit_tests/core/session/tracer/test_decorator.py`
- `tests/unit_tests/core/session/tracer/test_node_session_tool_decoration.py`
- `tests/unit_tests/harness/tools/test_bash/test_timeout.py`

新增回归经过真实会话追踪、资源注册与查询，验证预算能够生效，普通工具仍按原期限取消；
同时验证 Bash 长超时、参数上限和后台预算。既有 Bash 测试验证本地命令执行及超时进程清理。
未重跑 SWEbench，不能将本次测试解释为端到端耗时收益。
agent-core 自带虚拟环境缺少 OTLP exporter，未作为完整验证环境，未为此修改依赖。

## 后续

发布更新后的 core 依赖并重建 Swarm wheel 后，测试组才能验证原超时 case 的实际收益。

## 2026-11-30：动态超时方法的返回值回归

流水线报告的 ReAct 3 例已在发布线候选源码中全部复现。
原修复通过 getattr/callable 保留追踪代理的扩展点，但没有检查扩展点返回值。
MagicMock 等动态对象会自动生成可调用属性，返回的占位对象被当作超时秒数交给
anyio.fail_after，最终报 float 与 MagicMock 无法比较，ReAct 动态注册和工具参数用例随之失败。

修复保留按能力查找扩展点，只将非布尔 int/float 返回值用于实际预算；其他返回值沿用卡片预算。
不在生产代码中特判测试框架，不回退为 Tool 类型判断，也不修改或跳过流水线失败用例。
补充动态属性、无效返回值和有效第三方扩展点的回归；继续覆盖真实追踪代理、Bash 长超时、
后台预算及注册/回退两条调用路径。

截图另有 RSI planner 3 例，根因为 read_file 分页提示混入结构化正文，见
[公共文件工具记录](../../feature-impl/F_20261126_1111_minimal-read-file.md)。
修复前两个测试文件合跑为 6 失败、44 通过；先修复超时返回值后，ReAct 3 例通过，
剩余 RSI 3 例暴露正文兼容问题。修复正文兼容后，这 6 项原用例全部通过；
最终三组定向回归去重共 272 通过，6 项既有 Windows Grep 取消选择。
本轮实际环境为 Windows / Python 3.13.5 / Pillow 12.3.0，未运行 Linux 全量流水线。

## 2026-12-01：develop 迁移复验

以 `d1b19f6c5e8abb3dc3bb14c6aa1c0e213c7f2a6f` 为基线，迁入发布线最终修复，保留 develop 的工具参数传递实现。
20 项新增预算回归全部通过，包含真实追踪代理、有效及无效扩展点、Bash 预算和注册/回退路径；
此前 ReAct 与 RSI 的 6 项原失败用例也全部通过。

实际 Bash 追踪调用补验通过：输入期限 30 秒，代理保留 60 秒调用预算，命令成功返回，
独立读取的文件标记及追踪开始/完成事件均符合预期。

真实 Bash 子进程的短时限用例在原始 develop 与候选单跑中均出现 8 项失败，失败参数有轮换，
本机尚未验证该组稳定通过。完整环境、测试范围和 Linux CI 待验项见
[公共文件工具记录的 develop 迁移节](../../feature-impl/F_20261126_1111_minimal-read-file.md#2026-12-01迁入-develop)。
