---
id: B_20261228_1020_browser-independent-queries
title: 同一轮内第二个独立浏览器查询被首个已完成任务阻断
type: B
author: xhyyxl
author_email: 1215937291@qq.com
modules:
  - openjiuwen/harness/tools/subagent
files:
  - openjiuwen/harness/tools/subagent/task_tool.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_query_identity.py
designs: []
design_note: 按现有工具说明和 S_05 的重复调用、定向纠正规则修复任务查找，保留原输入和返回格式。
---

# 同一轮内第二个独立浏览器查询被首个已完成任务阻断

## 现象与影响

[jiuwenswarm #9142](https://gitcode.com/openJiuwen/jiuwenswarm/issues/9142) 在一次用户请求中，先让
`browser_agent` 读取 `https://example.com/` 的标题，等返回后再独立读取 `https://www.iana.org/`。
两次都未传 `resume_task_id`。首个任务已经完成，第二次却收到 `browser_query_resume_not_allowed`
和 `result_not_retryable`，返回中的页面仍是第一个网站。外层 `success=True` 不能证明已派发。

## 根因与修复

父调用 ID 标识一轮执行。此前整轮只查一条记录，派发和超时预估都会拿到第一个任务的状态。
按照[工具契约](../../specs/harness/S_05_tools-contract.md)，新任务省略续跑 ID，纠正原结果用已有 ID。

- 查找预算和执行前检查使用同一条路径。保留首个任务的 ID，后续独立任务用轮次摘要和去除首尾空白的描述摘要定位。
- 显式纠正按当前父会话内的子会话 ID 查找，保留原期限和一次续跑上限。仍在执行时沿用并发保护。
- 没有续跑 ID 时，只有本轮先前任务均直接完成，且无业务写入、未决效果或风险不明的近期操作，才允许不同描述开始新任务。
  逐字相同的描述复用原记录。该判断不推断改写后的语义，也不靠关键词区分意图。
- 对未完成任务，旧调用方可能换一种描述隐式修复。每次分配随机 ID 会绕过既有恢复限制，也会重新执行重复请求。

## 回归证据与范围

以 `agent-core@d9b35d900` 为基线。新增用例先在原代码上验证第二次未执行，以及剩余 5 秒的首任务让
新任务的工具预算被压到 10 秒（含清理），而独立任务应有 185 秒。修复后两者通过。
回归覆盖两个网站、同描述重复、第二项隐式修复、跨轮显式纠正、错误 ID、写入回执、并发互斥和父层截止时间。

在 macOS arm64、Python 3.13 上，以隔离数据目录运行 `jiuwenswarm@e5fd048e9` 的 Gateway 和 AgentServer，
通过 `chat.send` 触发单 Agent 模式及真实浏览器。基线同轮只启动一个子任务。修复后同一父调用下两个不同子会话
分别导航到对应页面，实测标题为 Example Domain 和 Internet Assigned Numbers Authority。

下一轮重复查询当前已打开的同一页面时，基线和修复分支均观察到过子任务已启动但未执行新读取，
触发 `no_task_observation`。保留这项证据校验。未修改浏览器运行时或桌面安装包。
