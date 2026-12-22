---
id: B_20261222_1605_async-task-cancel-swarmflow-idle-deadlock
title: async_task_cancel 绕过 BackgroundTaskController 取消 swarmflow 导致未发 WORKFLOW_STOPPED、会话永久卡在处理中
type: B
author: weichenhao
author_email: weichenhao3@huawei.com
modules:
- agent-teams
files:
- openjiuwen/agent_teams/runtime/background_task_controller.py
- openjiuwen/agent_teams/tools/tool_async.py
- openjiuwen/agent_teams/workflow/tool_swarmflow.py
- openjiuwen/agent_teams/workflow/engine/runner.py
- openjiuwen/agent_teams/workflow/engine/runtime.py
- tests/unit_tests/agent_teams/runtime/test_background_task_controller.py
- tests/unit_tests/agent_teams/tools/test_tool_async.py
- tests/unit_tests/agent_teams/workflow/test_swarmflow_abort_branch.py
- tests/unit_tests/agent_teams/workflow/test_pause_resume.py
designs: []
design_note: 日常明确缺陷修复，未新增工具或改变公开契约，依据现有 S_18 / S_20 与 BackgroundTaskController 三步终止契约直接进入 jw-dev 修复；宿主侧 jiuwenswarm（WorkflowMonitorHandler + TeamHelpers）核实已支持 WORKFLOW_STOPPED 收敛与释放 held_idle，无需配套改动。关联 issue：jiuwenswarm#8742。
---

# async_task_cancel 绕过 BackgroundTaskController 取消 swarmflow 导致会话永久卡在处理中修复记录

## 现象与影响

- **关联 Issue**：`openJiuwen/jiuwenswarm#8742`（Paired: GitHub `#16559`），本地会话 `web_1a29c7533d5_3aed118eea3b` 复现。
- **现象**：集群模式下开启「动态工作流」，Leader 调用 `swarmflow` 启动后台工作流（如 `wf_acd627686479` / `task_id=wfol74fcv`），随后调用 `async_task_cancel(task_id=...)` 取消成功（工具返回 `[task ...] cancelled.`）并完成回复，但前端会话永久停在「处理中」，收不到 `chat.processing_status(is_processing=false, is_complete=true)`。
- **影响**：
  1. 监控看板（`WorkflowMonitorHandler`）与持久化 `metadata.json` 中该工作流及正在运行的 agent 永久停在 `running`。
  2. `TeamHelpers` 在收到 `team.idle` 时因 `_run_lamp_active(run) == True` 忽略并 `hold_idle`，永远等不到 `paused/stopped` 的 `workflow.updated`，造成会话级死锁。
  3. 绕过 `BackgroundTaskController._abort_one` 还会导致：有状态子会话（`agent_session` / `human_session`）未执行 `backend.abort_sessions()` 存在 supervisor 泄漏风险，以及 WAL 未写入 `seal` 终态记录。

## 关联设计与当前契约

- 无独立设计文档。
- 依据当前契约：
  - `S_20_native-harness-async-tool-framework`：`async_task_cancel` 取消后台任务后记录状态为 `error`（`error="cancelled"`），且**不向调用方二次回灌结果**。
  - `S_18_swarmflow-engine-and-worker` / `runtime/AGENTS.md`：`BackgroundTaskController` 是 swarmflow 运行态的统一三步终止控制面（置位 `abort_event` → `await backend.abort_sessions()` → 取消顶层 task 并等待 unwind）；`SwarmflowTool` 负责在受控终止时发布终态 `WORKFLOW_STOPPED` / `WORKFLOW_PAUSED`，仅对 `abort_event` 未置位的外部 teardown（如 `NativeHarness.stop()` 的 `cancel_all()`）保持静默。

## 根因与修复决策

### 根因链路
1. `AsyncTaskCancelTool.invoke`（`tools/tool_async.py`）直接调用 `parent_agent.async_tool_runtime.cancel(task_id)` → `task.cancel()`，完全绕过 `BackgroundTaskController`，导致 `abort_event` 未置位。
2. `SwarmflowTool.run_background`（`workflow/tool_swarmflow.py`）在 `except asyncio.CancelledError` 分支中仅当 `abort_event.is_set()` 才发布 `WORKFLOW_STOPPED` / `WORKFLOW_PAUSED`，`abort_event` 未置位时静默退出。
3. 看板中工作流和在途 agent 永远保持 `running` → 宿主 `TeamHelpers` 拦截 `team.idle` 并挂起 `hold_idle`，而释放 `hold_idle` 依赖永远不会到来的 `workflow.updated(status="stopped"|"paused")`。

### 修复决策与备选比较
- **采纳方案**：新增 `AbortSignal` 控制原因 `"cancel"` 与 `BackgroundTaskController.cancel_by_task_id(task_id, *, native=None)`：
  1. `BackgroundTaskController.cancel_by_task_id` 查 `_active` 与 `_paused` 中匹配 `task_id`（且满足 `native` 归属隔离）的句柄：命中 `_active` 复用 `_abort_one(h, "cancel")` 并从 `_active` 移除（终态不入 `_paused`）；命中 `_paused` 直接弹出恢复票据并经 launcher 补发 `WORKFLOW_STOPPED`，避免后续 `resume()` / `resume(None)` 复活已取消的运行。
  2. `AsyncTaskCancelTool.invoke` 优先调用 `controller.cancel_by_task_id(task_id, native=self._parent_agent)`，未命中（非 swarmflow 任务、无 controller 或尚未执行到 `on_backend_ready`）再回退 `async_tool_runtime.cancel(task_id)`。
  3. `SwarmflowTool.run_background` 在 `WorkflowAborted` 和 `CancelledError` 分支遇到 `reason == "cancel"` 时，`await _publish_terminal(WORKFLOW_STOPPED)` 后以 `CancelledError` 静默退出（不抛 `BackendError`，不向调用方回灌，保持 `record.error == "cancelled"`）。
  4. `workflow/engine/runner.py` 在 `CancelledError` 兜底封口分支把 `reason in ("stop", "cancel")` 一并写入 WAL `seal` 记录（`terminal_status="stopped"`）。
- **拒绝的备选方案**：
  - *备选 1：直接让 `async_task_cancel` 调用现有 `controller.stop(run_id)`*。拒绝原因：`reason == "stop"` 在 `SwarmflowTool.run_background` 会抛 `BackendError(self._format_stopped(...))`，导致 `AsyncToolRuntime._report_failure` 向 Leader 二次回灌 `[swarmflow ...] workflow stopped by the user...` 并覆盖 `record.error`，违反 `async_task_cancel` 不回灌契约且多触发一轮无意义回复。
  - *备选 2：在 `SwarmflowTool.run_background` 对所有无 `abort_event` 的 `CancelledError` 一律发 `WORKFLOW_STOPPED`*。拒绝原因：会破坏既有外部 teardown 静默契约（`test_run_background_external_cancel_publishes_nothing_and_reraises`），且无法解决 `abort_sessions()` 未执行与 WAL 未封口的问题。

## 回归证据与适用范围

- **候选基线**：`agent-core` `upstream/develop` (`a0705478a`) + 本次修复改动。
- **验证环境**：macOS arm64，Python 3.11.14（`agent-core/.venv` 存在与本次无关的既有 `opentelemetry._ExtendedAttributes` 导入冲突，使用 `PYTHONPATH=/Users/weichenhao/PycharmProjects/agent-core /Users/weichenhao/PycharmProjects/jiuwenclaw/.venv/bin/pytest` 执行）。
- **通过的回归测试**：
  - 聚焦套组（113 passed）：`test_background_task_controller.py`（新增 4 个 `cancel_by_task_id` 活跃/已暂停/归属隔离用例）、`test_tool_async.py`（新增端到端 controller 取消验证 `WORKFLOW_STOPPED`、`abort_sessions`、无回灌、`error="cancelled"`、已暂停任务弹出 `_paused` 防止 `resume` 复活及普通异步任务回退用例）、`test_swarmflow_abort_branch.py`（新增 `WorkflowAborted(cancel)` 与 `CancelledError + abort_event(cancel)` 2 个用例）、`test_pause_resume.py`（新增 mid-call `cancel` 写 WAL seal 用例）、`test_async_tools.py`、`test_swarmflow_invoke_control.py`、`test_swarmflow_owner.py`、`test_external_swarmflow_host.py`。
  - 扩展套组（561 passed）：`tests/unit_tests/agent_teams/workflow/` 全量 + 上述工具/运行时/harness 单测。
- **未验证范围**：尚未将本地 `agent-core` 重装进 `jiuwenclaw/.venv` 后做 Web 端实时 E2E 重放验证；若 `jiuwenclaw/.venv` 更新安装修复后的 `openjiuwen` 后可按 `#8742` 步骤直接复验。

## 防错模式与资料同步

- **防错原则**：任何面向模型或外部暴露的异步任务终止入口，只要目标任务可能受 `BackgroundTaskController` 托管，都必须经 controller 的三步终止路径（而非直接 `asyncio.Task.cancel()`），避免绕过 `abort_event`、子会话回收与 WAL 封口。
- **已同步资料**：
  - `openjiuwen/agent_teams/runtime/AGENTS.md`
  - `openjiuwen/agent_teams/workflow/AGENTS.md`
  - `.agents/agent-docs/specs/agent_teams/S_20_native-harness-async-tool-framework.md`
  - 本故障记录 `.agents/agent-docs/bugfix/agent_teams/B_20261222_1605_async-task-cancel-swarmflow-idle-deadlock.md`

## 遗留与后续

- `jiuwenclaw/.venv` 当前使用 `site-packages` 中预装的 `openjiuwen`，本地联调复验需将修复后的 `agent-core` 重新安装（或以可编辑方式安装）到 `jiuwenclaw/.venv` 并重启服务。
