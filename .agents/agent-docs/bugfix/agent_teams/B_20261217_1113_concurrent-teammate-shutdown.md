---
id: B_20261217_1113_concurrent-teammate-shutdown
title: 多成员团队收尾时逐个等待退出，延迟下一轮接入
type: B
author: weichenhao
author_email: weichenhao3@huawei.com
modules:
- openjiuwen/agent_teams
files:
- openjiuwen/agent_teams/agent/spawn_manager.py
- tests/unit_tests/agent_teams/test_spawn_manager_chunk_forward.py
designs: []
design_note: 复用已有并发清理实现，保留成员状态写入和单成员退出契约，无独立设计。
---

# 多成员团队收尾时逐个等待退出

## 现象与根因

2026-12-16 Work Team 长稳中，07:34:59 Leader 开始暂停，07:39:17 才停止事件总线。
13 名队员依次退出，期间两次新请求等待上一轮收尾超过 60 秒。
进程内成员收到取消后，还要完成子会话保存和资源释放。原循环等一名队员退出后才开始清理下一名，
因此单个成员等待 checkpoint 也会阻塞其他成员开始退出。

## 修复与边界

沿用 [成员清理约定](../../specs/agent_teams/S_05_member-spawn-and-stream.md)。
Leader 仍先写入成员状态。SpawnManager 对启动时的成员列表并发调用 cleanup_teammate，
等待所有清理结束并按成员记录异常。各成员继续自行解除输出转发、停止健康检查并释放运行资源。
本次保留宿主的 checkpoint 并发限制和请求等待上限。

## 回归证据

原实现在首个队员阻塞时，第二个队员未进入清理，事件等待超时。
修复后，第二个队员可独立清理，整体关闭仍等待首个队员退出。
另测单成员清理失败不影响其他成员，重复关闭不重复清理。
在 release/v0.1.23 工作区用 Python 3.11 和 Swarm 虚拟环境运行成员转发、重启、工作树、
协调生命周期、审批恢复及团队运行时六个测试文件，175 项通过。
尚未重跑四会话长稳，需复测清理耗时、checkpoint 排队及数据库连接池压力。
