---
id: B_20261201_1604_progressive-tool-rejection-state
title: 渐进式工具拒绝结果显式报告失败
type: B
author: ToNy_St4rk
author_email: dengjiahao9@huawei.com
modules:
  - openjiuwen/harness/rails
files:
  - openjiuwen/harness/rails/progressive_tool_rail.py
  - tests/unit_tests/harness/test_progressive_tool_rail.py
designs: []
design_note: 依据 jiuwenswarm Issue 7320 修复既有拒绝结果契约，无独立设计。
---

# 渐进式工具拒绝结果显式报告失败

## 现象与根因

[JiuwenSwarm #7320](https://gitcode.com/openJiuwen/jiuwenswarm/issues/7320) 中，模型直接调用
未发现的 `agent_memory_conclude`，Rail 已阻止执行，但返回结果只有 `error`。宿主缺少明确的
失败标志，工具卡显示完成，使用户和自动化断言误认为记忆已写入。

## 修复决策与当前契约

`_reject_tool_call` 补充 `success: false`；原 `_skip_tool`、拒绝文案、模型消息及调用 ID 保持一致。
未知工具与 deferred 工具共用此出口。继续要求 deferred 工具走发现和包装授权链，不通过放行
直调消除报错。不抛异常打断模型纠正流程，也不依赖前端解析自然语言识别失败。

当前契约见 [S_04 Rails 契约](../../../../specs/harness/S_04_rails-contract.md) 的“渐进式工具拒绝结果”。

## 验证

Windows / Python 3.12，以本仓源码运行 `test_progressive_tool_rail.py`：12 项通过。
新增两个拒绝场景在修复前均因缺少 `success` 失败，修复后通过；同时验证 direct 工具仍放行，
原发现后包装执行回归通过。没有运行格式化或静态检查。

## 交付边界

代码、测试和文档保留未提交。Swarm 固定依赖提交不能指向未提交内容；宿主侧提供旧结果兼容，
新 core 的依赖引用更新留待本修复提交后执行。未复跑问题单中的真实模型及 CI 服务部署。
