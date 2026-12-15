# 任务执行质量：真源落盘与 create_task 软契约（C0）

| 项 | 值 |
|---|---|
| 类型 | feature |
| 关联模块 | `openjiuwen/agent_teams` |
| 日期 | 2026-12-15 |
| 分支 | `team_optimize` |
| 关联设计 | `团队模式效果优化/需求真源与任务契约设计与开发指导.md` |

## 目标

C0 任务执行质量（agent-core 侧）：

1. **Q1** 将用户原始需求落盘为共享区 `USER_REQUEST.md`（验收/契约基准）。  
2. **Q2** `create_task` 软契约：路径 / 形状 / 验收标准 / 回指用户原话（原始请求）；Leader 策略同步。

不包含：常驻 verifier 历史注入（C1）、硬校验字段（C2）、ask_user / is_team 改动。

## 实际做法

- 新增 `user_request.write_user_request`：front matter + 正文；同文幂等；追加 Follow-up。  
- `TeamAgent.invoke` / `stream` 在 `coordination.start` 后由 Leader 调用 `_maybe_persist_user_request`。  
- `build_team_info_text` 在文件存在时提示真源路径（历史消息，非静态 KV）。  
- `create_task` / `create_task_scheduled` cn+en 与 granularity 片段写入最低契约；`leader_policy` 增「任务契约贴真源」。

## why / why-not

- **why 落盘而非全员灌全文：** 武装验收与规划；避免执行侧「第二 Leader」幻觉（S_09）。  
- **why 软契约先于 schema：** 本阶段不扩 `TaskGraphSpec`；提示词可先吃转述漂移。  
- **why-not 改 ask_user 闸：** 产品判定不纳入本轮。

## 验证

- `tests/unit_tests/agent_teams/test_user_request.py`  
- `tests/unit_tests/agent_teams/test_policy.py`（契约贴真源句）

## 遗留

- C1：常驻 verifier 双源注入 + topology → 见 [[F_89]]。  
- C2：`required_paths` 硬校验 / 解析。  
- SkillsBench `task.md` meta 对齐可在产品侧后续接。
