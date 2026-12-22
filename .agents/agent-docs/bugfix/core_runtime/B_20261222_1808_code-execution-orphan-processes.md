---
id: B_20261222_1808_code-execution-orphan-processes
title: 本地代码执行超时或取消后子进程派生的进程继续运行
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules:
- openjiuwen/core/sys_operation
files:
- openjiuwen/core/sys_operation/local/code_operation.py
- tests/unit_tests/core/sys_operation/local/test_code_process_tree.py
designs: []
design_note: 让代码执行复用 shell 执行已有的进程树归属机制，属明确修复，无独立设计。
---

# 本地代码执行超时或取消后子进程派生的进程继续运行

## 现象与影响

`execute_code` / `execute_code_stream` 运行的代码再启动子进程时，超时或取消只结束解释器本身，
派生进程继续运行。它持有输出管道，使 `execute_code` 晚于期限返回，流式接口在超时后报
`unexpected error` 而非超时。Windows 与 Linux 均可复现。

## 关联设计与当前契约

无独立 D。契约与 shell 执行一致：超时和取消回收整个执行的进程树；正常结束不主动终止仍在运行的后代。

## 根因与修复决策

shell 执行在启动时取得进程树归属（Windows Job Object、POSIX 进程组守护），代码执行直接调用
`create_process`，没有归属者。终止入口 `terminate_shell_process` 对无归属进程只能结束直接子进程。
修复为代码执行在启动时取得同一种归属。绑定了宿主 launcher 时保持原启动路径。

未采用 `taskkill /T` 或仅加 `start_new_session`：前者依赖父进程仍存活，后者不覆盖 Windows，
且与现有归属机制形成两套规则。

启动途中被取消或失败时，先等子进程创建完成，再关闭归属，并用 `terminate_shell_process` 终止子进程、清除登记，
最后回收。两处等待都经过已有的 `wait_for_cleanup`，任务再次被取消也会做完后面的步骤。直接 `await` 创建任务
不够：第二次取消会跳过归属关闭；若子进程恰好已经建成，它会一直留在系统中。

## 回归证据与适用范围

`test_code_process_tree.py` 三个超时、取消用例在修复前失败、修复后通过（Windows 11 与
Debian 容器，CPython 3.11）。Linux 另在 asyncio 与 uvloop 下核对进程组与后代退出。

创建期间重复取消、启动失败两个用例使用替身进程，在直接 `await` 创建任务的写法上失败，现通过（Windows 11
CPython 3.11，Debian 容器 CPython 3.12）。同样两个环境中（Linux 含 asyncio 与 uvloop），用真实解释器在创建过程中
和创建刚完成时各取消两次：原写法分别留下未关闭的归属和仍在运行的子进程，现都被回收。

macOS 未验证。

## 防错模式与资料同步

新增会启动本地子进程的执行入口时，应取得进程树归属，而非依赖 `process.kill()`。
取消后的清理需要等待时使用 `wait_for_cleanup`，不直接 `await`：任务可能被再次取消。
API 文档 `sys_operation/code.md` 已同步超时与取消行为。

## 遗留与后续

- 解释器先于后代正常退出、后代仍持有输出管道时，`execute_code` 仍会等待管道关闭，本次未改变。
- 主动脱离进程组的程序不在 POSIX 归属范围内，与 shell 执行相同。
- 宿主 launcher 路径的进程树回收由宿主负责。
