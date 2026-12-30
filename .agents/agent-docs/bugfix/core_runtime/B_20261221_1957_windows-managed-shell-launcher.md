---
id: B_20261221_1957_windows-managed-shell-launcher
title: Windows 宿主启动器下受管 Shell 无法启动
type: B
author: Asker9527
author_email: dingchi2036690098@163.com
modules:
  - system-operations
files:
  - openjiuwen/core/sys_operation/local/shell_operation.py
  - tests/unit_tests/core/sys_operation/test_shell_ownership.py
  - tests/unit_tests/harness/tools/test_bash_background_runtime.py
designs: []
design_note: 恢复现有受管 Shell 的进程树回收契约，无独立设计。
---

# Windows 宿主启动器下受管 Shell 无法启动

## 触发条件与根因

Windows 宿主通过 `bind_process_launcher` 接管本地 Bash 或 PowerShell 的启动时，受管调用没有旧会话进程表的票据。启动回调仍向该表登记，访问 `ticket.cancelled` 时抛出 `AttributeError`。即使跳过这次登记，启动器分支也会提前返回，导致 `ManagedShellRun` 缺少回收进程树的句柄。

## 修复边界

按 [S_05 工具契约](../../specs/harness/S_05_tools-contract.md) 保持受管进程与旧会话进程表隔离。Core 在子进程仍挂起时将其绑定到受管 Job。宿主检查通过并恢复进程后，Core 把 Job 交给 `ManagedShellRun`。宿主拒绝或启动失败时，创建方关闭 Job 并回收子进程。普通调用仍在宿主恢复进程前登记旧会话票据。

## 回归证据

- 单测覆盖恢复前绑定、宿主拒绝时清理、普通命令登记。Windows 进程测试保持宿主 Job 打开，单独验证受管任务在超时、取消和会话结束时回收子进程。
- Windows x64、Python 3.11，使用本地 `agent-security` 的 `WindowsGuardExecution` 与配套 DLL。省略后台参数运行 65 秒命令，BashTool（cmd 后端）和 PowerShellTool 分别在 60.34 秒、60.31 秒返回回执。各执行一次，输出中的 PID 与进程记录一致，各收到一次完成事件。
- 两种工具显式后台后分别执行 `cancel_task` 和 `terminate_session`，四次均核对了子进程退出。测试覆盖框架与宿主启动器的交接，未启动桌面端或调用模型。
