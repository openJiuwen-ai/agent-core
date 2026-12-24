---
id: B_20261224_1714_update-task-same-assignee
title: update_task 重复传入已预分配的当前负责人时错误返回指派失败（invalid state transition from pending）
type: B
author: fww111
author_email: 255940790@qq.com
modules:
- openjiuwen/agent_teams/tools/tool_task.py
files:
- openjiuwen/agent_teams/tools/tool_task.py
- tests/unit_tests/agent_teams/tools/test_tool_task.py
designs: []
design_note: 日常明确缺陷修复，依据 issue 作者给定的期望行为（重复传当前负责人时跳过指派、正文照常更新、任务保持 pending）直接修工具层分支；不改 TeamTaskManager.assign 的幂等语义与 claim_task 的 CAS 状态机。关联 issue：https://atomgit.com/openJiuwen/agent-core/issues/2928 （JiuwenSwarm #8736）。
---

# update_task 重复传入已预分配的当前负责人时错误返回指派失败修复记录

## 现象与根因

- **关联 Issue**：https://atomgit.com/openJiuwen/agent-core/issues/2928 （关联工单 JiuwenSwarm #8736）。
- **现象**：Leader 调用 `update_task(task_id=..., content=..., assignee=A)` 修改任务正文并再次传入当前负责人 A（autonomous 自主认领模式下任务创建时已预分配给 A、状态仍 pending），正文已保存但工具返回失败：`Database rejected assign for task t1 (invalid state transition from pending)`。只传 `task_id` 和 `assignee=A` 同样触发。
- **根因链路**：
  1. `UpdateTaskTool.invoke`（`openjiuwen/agent_teams/tools/tool_task.py`）的 assignee 分支只有两路：`task.assignee != assignee` 走 `reassign()`，否则（含 `task.assignee == assignee`）走 `task_manager.assign()`。
  2. `TeamTaskManager.assign()` 的幂等条件是「相同负责人且任务已在其开工门状态（PLANNING / IN_PROGRESS）」；pending 预分配任务不满足，落到 `db.task.claim_task(...)`。
  3. `claim_task` 是并发仲裁的单条 CAS UPDATE，条件为 `assignee IS NULL AND status = pending`；预分配任务的 assignee 已落库，rowcount=0 → `assign()` 返回失败，工具向上报「invalid state transition from pending」。
- **影响**：Leader 修正文 + 复述负责人这一常见调用被打断；模型收到指派失败的误导信号，可能改走 reset / 重新指派等破坏性路径，而预分配任务的正常开工流程（autonomous 成员自助认领 / scheduled 调度器 `start_task`）本不应被打扰。

## 修复与边界

- **修复位置**：`UpdateTaskTool.invoke` 的 assignee 分支改为三路判断，在工具边界短路，不触碰 `assign()` / `claim_task` 状态机：
  1. `task.assignee` 存在且不同 → 原路径 `reassign()`（失败即返回，错误检查移入各分支）。
  2. `task.assignee == assignee`（重复传入当前负责人）→ 跳过指派，置 `assignee_unchanged = True`；正文更新在更早的 title/content 分支照常落库。
  3. `task.assignee` 为空 → 原路径 `assign()`。
- **返回契约**：重复传负责人时整体仍返回成功，`data` 增加 `"assignee_unchanged": true` 与 `"assignee"`；`render_for_llm` 追加一行 `"<assignee> already owns this task; no reassignment happened and the task keeps its current status."`，让 Leader 明确读到「负责人未变」而非误读为重新指派。`updated_fields` 仍含 `assignee`（保证只重复传负责人时能通过「No update specified」空更新检查并返回成功）。
- **两种模式统一覆盖**：autonomous 与 scheduled 的 leader `update_task` 是同一个 `UpdateTaskTool`（见 `tool_factory._UPDATE_TASK_CLASS`），行为差异仅在 verify-gate 参数装配，assignee 分支共用，一处修复两种模式同时生效；scheduled 成员侧的 `MemberSubtaskUpdateTool` 无 assignee 参数，不受影响。
- **边界与不改变的行为**：
  - 预分配任务保持 `PENDING(assignee)`，开工仍由当前模式的原有流程负责（autonomous 成员认领 / scheduled 调度器 `start_task`），不在修复里推进状态。
  - `assign()` 对「相同负责人 + 已在开工门」的原有幂等 no-op 语义不变；真正换人仍走 `reassign()`，人机协作锁定、retired 成员校验、单活跃任务约束（`get_other_active_task_id`）均保持原位置与语义。
  - 任务已在 IN_PROGRESS / PLANNING 时重复传负责人：修复后仍返回成功且状态不变（此前 `assign()` 幂等分支同样返回成功），对外行为一致，仅 `data` 多出 `assignee_unchanged` 标记。

## 验证

- **最小复现**（修复前，内存 SQLite + TeamBackend + UpdateTaskTool，autonomous，预分配 pending 任务）：
  ```
  re-assignee only -> success=False error='Database rejected assign for task t1 (invalid state transition from pending)'
  ```
  修复后同脚本：
  ```
  re-assignee only -> success=True error=None
  after: status=pending assignee=dev-1
  ```
- **回归测试**：`tests/unit_tests/agent_teams/tools/test_tool_task.py` 新增 4 个用例，覆盖 issue 要求的 4 个场景（autonomous / scheduled × 修改正文并重复传负责人 / 仅重复传负责人），断言返回成功、`assignee_unchanged` 标记、正文新 revision、负责人与状态保持 `pending`。命令与结果（仓库根目录）：
  ```
  $ PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m pytest tests/unit_tests/agent_teams/tools/ tests/unit_tests/agent_teams/test_task_manager.py tests/unit_tests/agent_teams/test_team_tools.py tests/unit_tests/agent_teams/test_team.py tests/unit_tests/agent_teams/test_database.py -p no:cacheprovider -q
  ========== 1030 passed, 18 skipped, 44 warnings in 65.69s (0:01:05) ==========
  ```
- **格式**：`uv tool run ruff format --diff` 对两个改动文件的差异均为既有代码行，新增行未被标记；`ruff check` 剩余 E501 全部位于既有测试代码。
