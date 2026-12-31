---
title: S_11 Goal 与评估
author: yangzequ
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: S_11_goal-and-evaluation
type: S
modules:
- openjiuwen/harness
files: []
author_email: yangzequ1@huawei.com
---

# S_11 Goal 与评估

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/harness/goal/`（5 文件） |
| 最近一次修订日期 | 2026-12-31 |
| 关联 feature | N/A |

## 范围 / 边界

本规约定义 harness 的 goal 子系统：会话级持久目标的声明式管理、完成评估、stop 策略、
与 task loop 的挂钩。`goal/` 5 文件，状态**独占**在 `GoalManager`；task-loop 生命周期钩子
由 `TaskCompletionRail`（`S_04`）负责，不在本包。

具体覆盖：

- `goal/schema.py`：`GoalStatus` / `GoalAssessmentStatus` / `GoalStopStrategy` /
  `GoalAssessment` / `TokenUsage` / `GoalRecord` / `GoalStopConfig` / `GoalOperationError`。
- `goal/manager.py`：`GoalManager`（get / set / pause / resume / clear / begin_attempt /
  accumulate_usage / apply_assessment / peek / ensure_active_goal_work_locked）。
- `goal/evaluation.py`：`GoalEvaluator`。
- `goal/store.py`：`SessionGoalStore`（session 绑定）。
- `goal/__init__.py` 导出面（`__all__` 11 个符号）。

不在本规约范围内：
- goal 工具（`SubmitGoalReportTool` / `GetCurrentGoalTool`）—— `S_05`。
- `TaskCompletionRail` 的评估钩子实现 —— `S_04`。
- `DeepAgent._load_goal_record_locked` 的 supervisor 消费 —— `S_02`。

## 不变量

1. **goal 状态独占 `GoalManager`**：状态读写、attempt 记账、评估应用全部经
   `GoalManager`；`TaskCompletionRail` 只通过公开方法（`set_goal_manager` /
   `begin_attempt` / `accumulate_usage` / `apply_assessment`）挂钩，不直接改 `GoalRecord`。
2. **持久化经 `SessionGoalStore`**：`load()` / `save()` / `clear()` 以 session 为界；
   `GoalManager.get_store(session_id)` 返回绑定 store；`commit()` 显式落盘。
3. **状态枚举**：`GoalStatus`：`ACTIVE` / `PAUSED` / `COMPLETED` / `BLOCKED`；
   `GoalAssessmentStatus`：`COMPLETE` / `CONTINUE` / `BLOCKED`（评估输出三态）；
   `GoalStopStrategy`：`AGENT_REPORT` / `TRANSCRIPT` / `HYBRID`。
4. **attempt 记账**：`begin_attempt` 使 `attempt_count += 1`（受 `max_attempts` 限制）；
   `accumulate_usage` 累加 `TokenUsage`（input / output / cached_input / total）；
   `apply_assessment` 把 `GoalAssessment` 应用到 record 并更新 `last_stop_reason`。
5. **stop 配置**：`GoalStopConfig`：`strategy`（默认 `HYBRID`）、
   `transcript_window_attempts`（默认 8）、`verification_interval`、`max_attempts`、
   `token_budget`。`GoalStopStrategy.HYBRID` = `AGENT_REPORT` + `TRANSCRIPT` 组合评估。
6. **并发/一致性**：`GoalManager` 持有 record 锁；`_ensure_goal_work_locked` /
   `ensure_active_goal_work_locked` 判定"该不该为当前 goal 干活"；
   `_has_in_flight_goal_attempt` / `_matches_in_flight` 防重复 attempt；
   `_emit_goal_updated_locked` 发状态事件（`InteractionEventType.GOAL_UPDATED`，`S_02`）。
7. **goal 与 task loop**：`TaskCompletionRail` 用 `build_evaluators`（`S_04`）构造
   stop 求值器并喂 `LoopCoordinator.get_completion_promise_evaluator`（`S_03`）；
   goal work 由 `EventManager.push_goal(work) -> bool` 进入 supervisor `RoundWorkItem.goal`
   （`S_02`），重复（同 goal_id+revision）返回 `False`。
8. **错误语义**：goal 操作失败抛 `GoalOperationError`（`RuntimeError` 子类）。

## 接口契约

```python
class GoalStatus(str, Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    BLOCKED = "blocked"

class GoalAssessmentStatus(str, Enum):
    COMPLETE = "complete"
    CONTINUE = "continue"
    BLOCKED = "blocked"

class GoalStopStrategy(str, Enum):
    AGENT_REPORT = "agent_report"
    TRANSCRIPT = "transcript"
    HYBRID = "hybrid"

class GoalManager:
    def get_store(self, session_id: str | None = None) -> GoalStore
    def peek(self) -> Optional[GoalRecord]
    async def get(self) -> Optional[GoalRecord]
    async def set(self, ...) -> GoalRecord
    async def pause(self) -> Optional[GoalRecord]
    async def resume(self) -> Optional[GoalRecord]
    async def clear(self) -> Optional[GoalRecord]
    def ensure_active_goal_work_locked(self) -> bool
    async def begin_attempt(self, ...) -> None
    async def accumulate_usage(self, ...) -> None
    async def apply_assessment(self, ...) -> None

class GoalEvaluator:
    def assess(...) -> GoalAssessment

class SessionGoalStore:
    def load(self) -> Optional[GoalRecord]
    def save(self, record: GoalRecord) -> None
    def clear(self) -> None

class GoalStopConfig:
    strategy: GoalStopStrategy = GoalStopStrategy.HYBRID
    transcript_window_attempts: int = 8
    verification_interval: Optional[int] = None
    max_attempts: Optional[int] = None
    token_budget: Optional[int] = None
```

错误 / 返回语义：

- `pause` / `resume` / `clear` 在没有目标记录时返回 `None`。
- 已有目标记录时，`set` 需要确认覆盖，否则抛出 `GoalOperationError`。
- `resume` 将暂停或阻塞的目标恢复到 `ACTIVE`。当前轮尚未结束时沿用原版本，让其正常提交评估。
  恢复落盘期间保留当前前台流，成功后撤销尚未确认的结束。若读者已经退出或只有专用后台流，
  则等待宿主重新调用 `attach_output()`，此时不排入新任务。落盘期间关停也不会排入新任务。
  监督循环在轮末重新检查目标状态，按需补排下一轮。输出流交接见 [S_02](S_02_deep-agent-architecture.md)。
- `apply_assessment(COMPLETE)` → status 置 `COMPLETED`；`BLOCKED` → 置 `BLOCKED`；
  `CONTINUE` 保留当前的 `ACTIVE` 或 `PAUSED` 状态，暂停期间不排下一轮。

## 数据结构

### GoalRecord 生命周期

| 字段 | 设置时机 | 清空时机 | 备注 |
|---|---|---|---|
| `goal_id` / `session_id` | set 时 | — | 主键对 |
| `objective` | set 时 | — | 目标文本 |
| `status` | set 时 `ACTIVE` | pause/complete/blocked | 四态见上 |
| `revision` | 创建时为 0，恢复时若没有在途轮次则递增 | — | 目标修订 |
| `attempt_count` | `begin_attempt` | clear | 受 max_attempts |
| `token_usage` | `accumulate_usage` | clear | TokenUsage 四字段 |
| `last_assessment` / `last_stop_reason` | `apply_assessment` | clear | 评估快照 |
| `created_at` / `updated_at` | set / 每次变更 | — | ISO 时间戳 |

### 评估三态到 goal 动作

| `GoalAssessmentStatus` | 动作 |
|---|---|
| `COMPLETE` | 置 `COMPLETED`，`stop_reason="goal_completed"` 类 |
| `CONTINUE` | 保持当前状态，仅在 `ACTIVE` 时续跑 |
| `BLOCKED` | 置 `BLOCKED`，`stop_reason` 记录阻塞原因 |

## 第二个宿主：NativeHarness

`GoalManager` 不再只由 `DeepAgent.start()` 构造。`agent_teams.harness.NativeHarness` 在
`enable_goal(stop_config, ready=None)` 被调用过的前提下，于自己的 `start()` 里构造一个
`GoalManager`（同样以 `SessionGoalStore` 落在它的 session 上）并绑定到 `TaskCompletionRail`。
不变量 1（状态独占）对两个宿主同样成立。差别只在调度：NativeHarness 没有输出租约，
`has_output_stream` 恒真；目标被替换或清除时不取消在跑的 goal round（其评估因记录不再匹配而
自然作废）。调度细节见 agent_teams `S_18`。

本包新增两个面向宿主的入口：

- `TaskCompletionRail.set_goal_manager(goal_manager, *, stop_config=None)`：给出 `stop_config` 时替换
  评估器，宿主因此可以使用自己的停止策略而不是默认的 HYBRID。
- `TaskCompletionRail.assess_completion_claim(ctx, evidence) -> GoalAssessment | None`：按当前策略评估
  一次"目标已完成"的声明，**不写** `GoalRecord`。没有 ACTIVE goal、或需要 transcript 评估而评估器
  不可用时返回 None（不是否决，由调用方决定）。

## 与其它 spec 的关系

- goal work 经 `EventManager.push_goal` / `RoundWorkItem.goal` —— `S_02`；goal 事件
  `InteractionEventType.GOAL_UPDATED` —— `S_02`。
- 评估器喂 `LoopCoordinator` —— `S_03`；`TaskCompletionRail` 挂钩 —— `S_04`。
- goal 工具（`SubmitGoalReportTool` / `GetCurrentGoalTool`）—— `S_05`。
- `GoalRecord` 是 pydantic 序列化模型（`model_dump_json` 快照路径由 core / 模型规约锚定）；token
  budget 语义与 `S_05` 的 `ModelUsageRecord` 共享字段命名。


## Goal 评估的观测边界

9. Goal 执行轮沿用执行 Agent 身份，采集层从可信运行态标记 goal id 与 attempt number；不是新成员。
10. 独立 transcript 评估的模型调用使用 openjiuwen.request.purpose=goal_assessment，携带
    openjiuwen.goal.id / attempt.number / assessment.id / strategy。物理 request id 仍唯一；观测元数据不传给模型供应商。
11. 评估输入与输出只属于其 inference，不推进执行 Agent 的 context.window.commit，
    不贡献执行消息重建或执行上下文的 lineage。原始 span、usage 和失败原因完整保留。
12. task-local 观测 scope 在成功、异常、取消和兼容重试后均恢复外层上下文；评估不改变 GoalManager 的唯一状态权威。

实施与验证：[F_20261112_1120_goal-assessment-isolation](../../features/F_20261112_1120_goal-assessment-isolation.md)。
