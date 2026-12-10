---
id: F_20261209_1900_browser-query-deadlines
type: F
author: ShowHsiang
author_email: xiangxiaoneng@h-partners.com
designs: []
design_note: 两仓按已确认方案直接实施，无独立设计文档。
title: 浏览器 Query 的分档与共享截止时间
modules:
  - openjiuwen/harness
  - openjiuwen/core/foundation/tool
files:
  - openjiuwen/core/foundation/tool/timeout.py
  - openjiuwen/harness/browser_task_deadline.py
  - openjiuwen/harness/tools/subagent/task_tool.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py
---
# 决策与验证

检视复现：浏览器设为 1800 秒、工具卡显式设为 120 秒时，原派发仍给出 1805 秒。
现区分工厂提供的普通委派默认值与显式工具卡上限，清理时间留在显式上限内。
兼容 worker 的环境变量不另设直接路径的第二个时钟；worker 本身仍在重试间共用其时间预算。

自部署模型的一次有效推理可能占用大半个简单任务预算；旧的派发计时器还会在 715 秒截断更长的配置。浏览器现在复用 phase 的分类器和现有 per-agent timeout 配置，并由父会话保存唯一的绝对截止时间。不放宽其他子代理、单步工具或所有模型的超时，不为续跑另设计时器。

[生命周期规约](../specs/harness/S_18_subagents-and-lifecycle.md) 记录配置契约。回归文件 `tests/unit_tests/harness/tools/browser_move/test_browser_query_deadlines.py` 覆盖 300/600 默认值、超过 720 秒的有效预算、父任务缩短期限和更换配置后续跑仍使用原时钟；既有中断测试检查取消、证据保留和资源释放。
