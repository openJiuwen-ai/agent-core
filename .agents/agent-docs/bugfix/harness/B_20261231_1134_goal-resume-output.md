---
id: B_20261231_1134_goal-resume-output
title: Goal 恢复时旧输出流结束导致下一轮无人执行
type: B
author: lizhiyuan
author_email: lizhiyuan65@huawei.com
modules:
- harness
files:
- openjiuwen/harness/deep_agent.py
- openjiuwen/harness/goal/manager.py
- openjiuwen/harness/schema/interaction.py
- tests/unit_tests/harness/goal/test_goal_start_lifecycle.py
designs: []
design_note: 按既有单读者与目标续跑契约修复竞态，无独立设计。
---

# Goal 恢复时的输出流交接

## 现象与影响

[问题单 #3009](https://gitcode.com/openJiuwen/agent-core/issues/3009) 报告首轮暂停后收到继续执行的评估，
恢复后目标显示 `ACTIVE`，但 60 秒内仍只执行了一轮。基线的隔离实验复现了同样的状态，
此时队列里有下一轮任务，却没有能接收输出的读者。

## 触发顺序与修复

| 恢复时机 | 原因 | 处理 |
|---|---|---|
| 挂接时旧流正在结束，读者还没读完 | 新请求无法挂接，监督循环也不会再用旧流执行任务 | 允许前台为可恢复的目标挂接新流。每个读者只从自己的队列取数据，旧读者关流时不取消新任务 |
| 挂接时旧流仍在接收输出，查询或恢复请求正等待控制锁 | 空闲检查先拿到锁，看到目标仍暂停就结束了旧流 | 空闲检查让已排队的控制请求先执行，再持锁复查目标状态和队列。请求取消也要解除等待 |
| 挂接返回 `None`，查询后宿主又等待其他操作 | 控制锁无人排队，监督循环通知旧流结束，随后恢复时旧流无法消费下一轮 | 读者在输出锁内确认队列排空且仍需结束。恢复先保留租约则在落盘成功后撤销结束 |
| 首轮仍在执行 | 同一目标和版本的工作会被去重，重复入队不会增加下一轮 | 保留原版本和评估逻辑。首轮结束后由监督循环检查是否需要继续 |

只有一个读者可以接收新输出。若旧流已经退出或仅有专用后台流，恢复时不排队，等待宿主重新挂接前台流。
详见 [输出流契约](../../specs/harness/S_02_deep-agent-architecture.md) 和
[目标状态与评估](../../specs/harness/S_11_goal-and-evaluation.md)。

## 验证范围

Windows、Python 3.11.15、`release/v0.1.24`。在
[目标生命周期用例](../../../../tests/unit_tests/harness/goal/test_goal_start_lifecycle.py)
中通过 `create_deep_agent` 构造智能体，用脚本模型依次报告继续和完成。
用事件控制首轮退出、暂停和恢复落盘、空闲检查及读者确认结束的顺序，
验证恢复后总共执行两轮、最终状态为 `COMPLETED` 且队列为空。
另覆盖已结束后重新挂接、迟到输出、专用后台流、恢复落盘失败、落盘期间关停和取消等待。

目标、交互、关闭、待办、多模型协作与后台通知的 223 个相关测试通过。
未运行问题单所在测试仓的原始冒烟用例，也未验证外部宿主主动断开后的重连。
