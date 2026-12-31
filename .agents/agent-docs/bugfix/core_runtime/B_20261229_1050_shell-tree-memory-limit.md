---
id: B_20261229_1050_shell-tree-memory-limit
title: 本地 Shell 命令耗尽宿主机内存并连带终止共享 Worker
type: B
author: chenran0522
author_email: chenran0522@gmail.com
modules:
  - system-operations
files:
  - openjiuwen/core/sys_operation/config.py
  - openjiuwen/core/sys_operation/_memory_cgroup.py
  - openjiuwen/core/sys_operation/_posix_command.py
  - openjiuwen/core/sys_operation/_process_owner.py
  - openjiuwen/core/sys_operation/_windows_process_job.py
  - openjiuwen/core/sys_operation/managed_shell.py
  - openjiuwen/core/sys_operation/shell_process_registry.py
  - openjiuwen/core/sys_operation/local/shell_operation.py
  - openjiuwen/core/sys_operation/result/shell_operation_result.py
  - tests/unit_tests/core/sys_operation/test_shell_resource_limits.py
  - tests/system_tests/core/sys_operation/test_shell_memory_limits.py
designs: []
design_note: 依据长稳问题分析中给出的修复方案实施，无独立设计文档。
---

# 本地 Shell 命令耗尽宿主机内存并连带终止共享 Worker

## 现象与影响

20261225 长稳（Core c2a368d44380）第一轮发生 3 次宿主机全局 OOM。发生前，Work Agent 都通过 Bash 执行 Python，用 `open(...).read()` 逐个整读历史会话，最大的 `history.jsonl` 约 1.48 GiB。前两次被终止的是 Python 工具进程，第三次是共享 Runtime Worker，其他会话随之收到 `WORKER_CLOSED`。以上现场数据来自问题分析，本次修复未重新核对原始日志。

## 根因与修复决策

本地 Shell 子进程没有内存上限，并且与 Worker 处于同一内存 cgroup。整文件读取的峰值是文件大小的数倍：WSL 中 200 MiB 的 UTF-8 文件，纯 ASCII、含中文、含 emoji 时峰值分别约 409、560、876 MiB，逐行读取约 12 MiB。

- 在 `ShellOperation._create_subprocess()` 统一施加限制，覆盖前台、流式和后台。默认不启用，由宿主配置。
- `tree_memory_bytes` 限制整个进程树：Linux 每次命令单独建 cgroup，Windows 使用 Job Object。Worker 不进入限制组。
- `process_address_space_bytes` 使用 `RLIMIT_AS`，作为 cgroup 不可写时的单进程缓解。实测 1 GiB 时 Node.js 启动即崩溃，不能统一套用。
- 限制无法施加时命令不执行，不降级为单进程限制。
- 超限只依据系统事件判断。脚本可能吞掉 `MemoryError` 并返回 0，因此说明写入 stderr，不依赖退出码。
- 命令能在自己的 cgroup 下再建子组并把进程移进去。成员判断和清理覆盖所有子孙组，否则这些进程会被误判为已退出并残留。
- 未采用拦截 `.read()` 或仅靠提示词的做法，它们覆盖不了其他高内存命令。

## 回归证据与适用范围

- WSL2（内核 6.6，cgroup v2，systemd 委派）和 Windows 11 实际执行系统测试：整读超限、多个子进程合计超限、后台命令超限、并发命令互不影响均通过。Linux 另验证了 `setsid` 脱离进程组后的清理、`RLIMIT_AS`，以及目录未授权时拒绝执行。测试后 SDK 所在组的 `oom_kill` 为 0，没有残留组。
- 检视后补充：在 WSL2 cgroup v2 上复现并验证了多层子组及线程模式子组的清理。
- cgroup v1 只用模拟文件验证，未在真实 v1 环境执行。长稳机使用 v1，部署前必须在该环境重验。
- 未用 Swarm 长稳原场景回归，未与真实 Runtime Guard 联调。

## 防错模式与资料同步

约束已写入 `openjiuwen/core/sys_operation/local/CLAUDE.md`，中英文 API 文档已同步。

## 遗留与后续

- 部署侧需提供可写的 cgroup 目录；Swarm 需通过 `LocalWorkConfig` 下发限额，并对父目录设总上限以约束并发。
- 团队成员未显式传入 `sys_operation` 时使用无限制的默认配置，Swarm 需为 Code Team、Work Team 成员同样下发；子 Agent 继承父级配置。
- `CodeOperation` 有独立的启动路径，不受本次限制。
- 命令与 SDK 使用同一用户，可以主动把自己移出限制组。cgroup 限制用于防止误用耗尽内存，不是安全隔离。
- SDK 进程被强制终止时可能留下空的 `jw-shell-*` 目录。
- Worker 自身的内存增长需要另行排查。
