---
id: B_20261212_1414_preserve-empty-tool-inputs
title: 工具参数过滤None时丢失显式空容器
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules: [tooling]
files:
  - openjiuwen/core/common/utils/schema_utils.py
  - tests/unit_tests/core/common/utils/test_schema_utils.py
  - tests/unit_tests/core/component/test_tool_comp.py
designs: []
design_note: 依照现有参数校验契约修复显式空容器丢失，保留过滤None后的折叠语义。
---

# 工具参数过滤None时丢失显式空容器

## 现象与根因

[Issue #2710](https://atomgit.com/openJiuwen/agent-core/issues/2710)中，直接调用本地计数工具并传入空列表返回0。通过ToolComponent调用同一工具时，参数校验返回189001，函数没有执行。字段声明默认值时，显式传入的空列表还可能被默认值替换。

ToolExecutable.invoke启用skip_none_value。SchemaUtils.remove_none_values原来只检查递归清理后的容器是否为空，无法区分调用者传入的空容器和由None清理得到的空容器。

## 修复与验证

保留原本为空的列表和字典。非空容器如果因过滤None而变空，沿用原有行为返回None。字段缺省仍由模型默认值处理，显式空列表需要经过minItems等约束校验。该清理逻辑由多个工具适配器共用，依赖显式空容器触发默认值的调用会观察到行为变化。

在Windows 11、Python 3.11.14和develop的f3ee46a6上复现。补充工具执行入口、嵌套空值与缺省值回归。修改后运行SchemaUtils、ToolComponent和foundation/tool相关测试，318项通过，1项按已有标记跳过。另以Python 3.12.12和观测依赖运行真实工作流，依次传入单项、空列表和两项时返回1、0、2，空列表确实抵达计数函数。未运行全仓系统测试。
