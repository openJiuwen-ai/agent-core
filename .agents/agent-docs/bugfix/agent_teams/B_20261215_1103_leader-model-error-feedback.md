---
id: B_20261215_1103_leader-model-error-feedback
title: Leader 的模型失败告警反复触发自身调用
type: B
author: weichenhao
author_email: weichenhao3@huawei.com
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/reliability/handler.py
- openjiuwen/agent_teams/reliability/rail.py
- openjiuwen/agent_teams/reliability/detectors/model_error.py
- tests/unit_tests/agent_teams/reliability/test_model_route_verdicts.py
- tests/unit_tests/agent_teams/reliability/test_rail_lifecycle.py
designs: []
design_note: 修复既有可靠性框架的模型失败反馈循环，无独立设计。
---

# Leader 的模型失败告警反复触发自身调用

## 现象与根因

[JiuwenSwarm #8402](https://gitcode.com/openJiuwen/jiuwenswarm/issues/8402) 中模型欠费后，集群在用户没有再次输入时持续报错。
当 Leader 自监控开启，普通模型错误触发 `MODEL_ERROR` 后，处理器将告警作为新输入投给 Leader。
同一模型仍然不可用，新一轮又产生告警。自动纠正还可能向本地队列追加提示。
框架在失败后也会执行 `after_model_call`，此前该回调把失败计作成功，清空连续失败次数及已报告等级，
使滑动窗口内的错误反复触发同级告警。

## 修复与边界

- Leader 自身的 `MODEL_ERROR` 只记日志，跳过输入投递与本地自动纠正。保留队员上报、其他类型的自监控与模型组切换通知。
- 回调携带异常时不发送成功信号，成功调用仍重置连续失败计数和已报告等级。
- 保留原有模型重试策略。停止自触发与判断供应商错误是否值得重试是两个独立问题。

契约见 [S_19 可靠性框架](../../specs/agent_teams/S_19_reliability-framework.md)。

## 验证

- 连续 12 次模拟失败，修复前 Leader 收到 10 条自身告警。修复后仅记录一次中级和一次高级异常，
  输入和自动纠正队列均为空。真实回调生命周期测试同时覆盖失败后重试成功。
- 通过 JiuwenSwarm 集群运行时，在 HTTP 层模拟模型流式接口持续返回 402。修复前从第 4 次请求开始携带自身告警，
  第 16 次由测试保护上限中止。修复后首次调用及 10 次重试共 11 次，随后收到 `task_failed` 和 `team.idle`。
- 可靠性、延迟构建、流式控制与重试相关测试 183 项通过，另有 1 项原有的工具并发检测预期失败。
  未使用真实欠费账号或 Windows EXE 验证。
