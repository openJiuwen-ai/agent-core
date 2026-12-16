---
id: B_20261215_1459_vertex-zero-timeout-contract
title: 节点 timeout=0 被判为立即超时，与零值及负值表示不限制超时的契约不一致
type: B
author: huangyuzhe
author_email: huangyuzhe6@huawei.com
modules:
- openjiuwen/core/graph
files:
- openjiuwen/core/graph/vertex.py
- tests/unit_tests/core/graph/test_vertex_retry.py
- docs/zh/2.开发指南/工作流/构建工作流.md
designs: []
design_note: 实现向已文档化契约对齐的局部修复，不改变公开契约，无需独立设计。
---

# 节点 timeout=0 被判为立即超时的修复记录

## 现象与影响

关联 issue：[GitHub #1986](https://github.com/openJiuwen-ai/agent-core/issues/1986)（GitCode #2056）。
issue 报告 `Vertex._run_executable_with_retry` 在节点未配置 `timeout` 时绕过
`asyncio.wait_for`，超时重试分支不可达，节点挂起时没有兜底。

核对结论分两部分：

- **不属于缺陷**：未配置 `timeout`（默认 `-1.0`）时不限时是有意的设计，也是已文档化契约，
  `NodeSpec.timeout` 字段注释与用户文档均写明 "`<= 0` 表示不限制超时"。节点超时由
  `f5e2942fc`（!1490，#968）引入，字段注释也写在同一提交中；在它之前框架没有节点超时，
  挂起同样没有保护，因此这部分不是回归。workflow 级超时（`WORKFLOW_EXECUTE_TIMEOUT`）
  同样是未配置即不生效。节点自身抛出的超时异常属于普通执行失败，在未配置节点超时时仍会重试。
- **可复现缺陷**：`vertex.py` 只把 `timeout < 0` 视为不限时，`timeout=0` 会进入
  `asyncio.wait_for(timeout=0)`，节点被立即取消并抛 `WORKFLOW_EXECUTION_TIMEOUT`，
  且按 `max_retries` 逐次立即失败，与文档契约不一致。受影响范围仅限显式配置 `timeout=0` 的节点。

## 关联设计与当前契约

无独立设计。依据的当前契约有两处，均将 `<= 0` 定义为不限制超时：

- `openjiuwen/core/workflow/workflow_config.py` 中 `NodeSpec.timeout` 的字段注释
  （"`<=0 means no timeout`"），随 `f5e2942fc`（!1490）于 2026-05-29 写入。
- `docs/zh/2.开发指南/工作流/构建工作流.md` 的 `timeout` 参数说明，
  随 `e2d6b6858a` 于 2026-08-03 写入。

也就是说，自下文的 `7281fac9f`（2026-06-16）起，代码先与字段注释不一致；
用户文档补充之后，代码与两者均不一致。

## 根因与修复决策

根因：执行路径以 `if timeout < 0` 分叉，直接执行与 `wait_for` 两条路径并存，
边界值 `0` 落入限时路径。该分叉的来历如下：

- `f5e2942fc`（!1490，#968）引入节点超时时的条件为
  `timeout < 0 or math.isclose(timeout, 0.0, abs_tol=1e-9)`，`0` 仍视为不限时，与字段注释一致。
- `7281fac9f`（!1662，#1046）把条件改为仅 `timeout < 0`，去掉了对 `0` 的判断，缺陷由此引入。
  该提交同时把前置判断 `max_retries <= 0` 改为 `< 0`，使 `max_retries=0` 时也能进入异常恢复；
  去掉对 `0` 的判断是否有意为之，提交说明中没有体现。

全仓其他超时入口（workflow 级 `_execute_with_timeout`、`Vertex.call` 的 stream 等待、
`StreamProcessor`）均为 `> 0` 才生效，此处是唯一例外。

修复：删除分叉，统一执行
`asyncio.wait_for(..., timeout=timeout if (timeout and timeout > 0) else None)`。
`timeout=None` 时 `wait_for` 就地等待协程且不会抛 `TimeoutError`，默认配置的行为不变。

考虑过的备选：

- 按 issue 原文以 `timeout >= 0` 作为限时条件：会保留 `timeout=0` 立即超时的行为，
  与文档契约继续矛盾，弃用。
- 为未配置 `timeout` 的节点提供默认兜底超时（issue 建议方向之二）：会改变公开契约，
  长耗时节点将被默认超时中断，需要独立设计并确认，本次不实现，见"遗留与后续"。

同时在用户文档 `timeout` 参数说明中补充超时与重试的关系：`> 0` 时超时按执行失败处理并按
`max_retries` 重试，`<= 0` 不限制超时、组件挂起不会触发重试；对应 issue 所述
"配置与行为不一致"的理解偏差。

## 回归证据与适用范围

候选版本：`68ffe5816`（develop_h HEAD）加本次工作区改动。环境：Windows、Python 3.11.4、
uv 同步的 `.venv`。

修复前（`vertex.py` 未改动）运行 4 个新增用例，3 项通过、1 项失败。失败用例为
`test_call_zero_timeout_means_no_timeout`：

```text
ExecutionError: [100101] workflow execution exceeded time limit of 0.0 seconds
```

修复后：

```text
uv run pytest tests/unit_tests/core/graph/test_vertex_retry.py -q
20 passed
uv run pytest tests/unit_tests/core/graph tests/unit_tests/core/workflow -q
182 passed
```

新增用例同时固化以下行为：未配置节点超时时组件自身抛出的 `asyncio.TimeoutError` 仍经
泛型分支重试；配置 `timeout > 0` 后挂起的执行被超时并重试成功；重试耗尽后抛出
`WORKFLOW_EXECUTION_TIMEOUT`。

未验证范围：仅在 Python 3.11.4 实测；`wait_for(None)` 在 3.12 / 3.13 上的就地等待语义
依据 CPython 实现判断，未实测。STREAM / TRANSFORM 路径未新增显式超时用例，
仅由 `core/graph`、`core/workflow` 目录的既有流式用例覆盖。

## 防错模式与资料同步

已同步用户文档 `构建工作流.md` 的 `timeout` 说明。可复用的结论有两点：超时类参数的
"不生效"边界应与文档契约一致，并统一以 `> 0` 作为生效条件；调整既有条件判断时，
应核对被一并移除的边界值判断（本例中是对 `0` 的判断）是否为有意改动。
本次改动范围小，未新增规则或 spec。

## 遗留与后续

issue 建议方向之二（为未配置 `timeout` 的节点提供兜底超时）未实现。
不做的后果是 issue 报告的缺口继续存在，但不会引入回归：

- 节点 `timeout <= 0` 且未设置 workflow 级超时时，节点挂起会使工作流无限等待，
  既不抛异常，也没有错误日志。
- `max_retries` 与异常恢复（`exception_config`）都依赖失败以异常形式抛出，对挂起不起作用。
  模型客户端配置 `ModelClientConfig` 自带 `timeout` 参数，这类超时会以异常抛出并走普通重试；
  没有设置超时的自定义组件和第三方 SDK 则没有任何保护。

不改代码时可用两种现有配置兜底：为节点配置 `timeout > 0`，按节点生效，超时后按
`max_retries` 重试；或设置 workflow 级超时 `WORKFLOW_EXECUTE_TIMEOUT`，为整个工作流兜底，
不重试，直接使工作流失败，单个慢节点会占用全部时间。

两种直接做法均不采用：

- 继承 workflow 级超时：workflow 级超时未配置（默认）时无兜底效果；已配置时挂起本身已被
  workflow 级超时限制，节点侧继承不增加保护。
- 提供默认超时值：改变 "`<= 0` 不限制超时" 的公开契约，默认值难以选取，
  过小会中断长耗时节点（例如 agent、子工作流），需明确兼容方案。

如需挂起保护，建议新增可选的 workflow 级"节点默认超时"配置，未配置时行为保持不变，
并经 jw-design 确认后实施。
