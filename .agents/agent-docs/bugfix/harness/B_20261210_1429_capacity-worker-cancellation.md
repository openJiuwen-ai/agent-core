---
id: B_20261210_1429_capacity-worker-cancellation
title: PersonalContext 容量维护须向调用方传播取消
type: B
author: ShowHsiang
author_email: xiangxiaoneng@h-partners.com
modules:
- openjiuwen/harness/personal_context
files:
- openjiuwen/harness/personal_context/context_capacity.py
- tests/unit_tests/harness/personal_context/test_capacity_worker_recovery.py
designs: []
design_note: 恢复现有取消与子进程回收契约，不改变维护策略或浏览器任务时限。
---

# 容量维护在 IPC 或回收完成时收到取消

CI 在 Python 3.11.5 的 `[cancel]` 用例中未收到预期的 `CancelledError`。
该断言没有记录 `Task.cancel()` 的返回值，仅凭报告无法区分两个已在本地复现的时序：

- 若调用方晚于原测试的 3 秒期限，维护任务已返回 `time_budget`，此时取消返回 `False`。
- 若取消发生在请求写入完成、等待方尚未恢复时，取消返回 `True`，旧的
  `asyncio.wait_for` 却可返回已完成的内部结果，导致维护继续执行。等待回收完成时也有相同竞态。

写入和清理改用 `asyncio.timeout` 限制当前协程的等待；回收 Future 继续受 `shield` 保护。
写入沿用剩余任务预算，清理仍最多等待 0.1 秒。未更改子进程看门狗、正常截止行为或浏览器任务预算。

回归测试在写入和回收 Future 完成时分别请求取消，旧实现两项均未抛异常。
修复后两项均验证调用方收到 `CancelledError`；写入用例还验证实际子进程退出并从注册表移除。
原用例保留真实短 deadline、锁检查及下一轮实际回收；显式取消和主动停止场景不再与同一个短期限竞争。
另一个粗时钟测试改在子进程的 `commit_started` 事件后应用 40 毫秒回复预算。
旧版与修复版在准备阶段加入 80 毫秒延迟都能复现原断言失败；准备耗时不是该测试的验收目标。

验证基线：GitHub 与 GitCode 的官方 `develop` 均为 `6b60d58ef`，在独立导出的官方源码上，
两个取消竞态回归用例均失败。修复版在 Windows / Python 3.11.5 上通过 161 项容量维护与浏览器预算相关测试；
该结果不是全仓 Linux CI 结果。
