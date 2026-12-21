---
id: B_20261208_1745_confirmed-revert-execution
title: 修复撤销执行的路径边界、并发和动作回执
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules: [openjiuwen/harness]
files: [openjiuwen/core/sys_operation/_process_owner.py, tests/unit_tests/core/sys_operation/test_process_owner.py, openjiuwen/harness/revert/manager.py, openjiuwen/harness/revert/models.py, openjiuwen/harness/revert/planning.py, openjiuwen/harness/revert/workspace.py, openjiuwen/harness/revert/objects.py, openjiuwen/harness/revert/external.py, openjiuwen/core/sys_operation/shell_process_registry.py, openjiuwen/harness/tools/shell/_output_directory.py, tests/unit_tests/harness/revert/test_revert_execution.py, tests/unit_tests/harness/revert/test_revert_capture_and_permissions.py, tests/unit_tests/harness/revert/test_revert_confirmation_flow.py, openjiuwen/harness/revert/tool.py, openjiuwen/harness/revert/rail.py, openjiuwen/core/sys_operation/anchored_directory.py, openjiuwen/core/sys_operation/local/shell_operation.py, openjiuwen/core/sys_operation/result/shell_operation_result.py, openjiuwen/harness/tools/shell/bash/_tool.py, openjiuwen/harness/tools/cron.py, openjiuwen/harness/prompts/tools/cron.py, tests/unit_tests/harness/revert/test_revert_cron.py, tests/unit_tests/harness/revert/test_revert_global_lists.py]
designs: [D-20261129-1937-tool-undo]
design_note: null
---

# 修复撤销执行的路径边界、并发和动作回执

原实现会沿被替换的父目录写回，漏掉目录变成文件或链接的动作，且创建目录后丢失原权限。现在固定父目录再操作条目，重建目录后按深度恢复并核对权限。例如原来的 `reports/` 即使是空目录，也能在被同名文件替换后恢复。环境删除以目录项确实消失为完成条件，后台进程停止按身份和退出情况判断。

人工确认和轮次接纳过去没有互斥。两者现在共用会话锁，发出的下一条消息会等待已接纳的人工撤销执行完再开始。模型在自己的轮次中仍可发起撤销。

过去重试整项操作会重复执行已经完成的反向命令。现在命令实际分派前记录其动作编号，得到回执后持久化成功的动作。重新打开同一份数据库只重试未完成的动作。命令结果未知时保留发送记录；人工核实生效后可在面板结案，不会再次调用工具。

覆盖用例见 `test_revert_execution.py` 和 `test_revert_capture_and_permissions.py`。其中包含同名对象类型变化、父路径校验、真实磁盘上的部分重试、进程信号结果和新轮次等待人工撤销。

macOS 上只剩待回收僵尸的进程组仍可能返回 `EPERM`。Shell 在释放进程组时复核存活成员，空组回收守护进程，只要仍有存活成员便保留失败结果。

复审增加工作区键隔离、确认前跨实例认领锁、按对象传递跳过原因，以及 npm/pnpm 策略变化时拒绝旧单。不可读子树不产生文件删除动作。逐项恢复复用路径索引，备份与恢复支持克隆；轮末保存完整基线。测试同时覆盖两个工作区同名文件、回执超时后人工结案、0000 目录、部分失败的三层操作和正常 shell 输出。

第二轮复审的四个端到端用例位于 `test_revert_confirmation_flow.py`。脚本化模型驱动真实 DeepAgent 和本地 Bash，覆盖命令先写入后超时、修改子文件后收紧目录权限、执行中 SDK 切换工作区、模型中断中按动作编号取消命令。断言同时核对执行次数、实际文件内容、权限以及模型或人工收到的结果。该文件另覆盖有完整调用前备份的外部目录在确认后恢复读权限、子文件和权限。

确认失败只释放新认领的锁。后台进程按所有权句柄参与连带，失效句柄与文件混合时保留文件动作编号。Node 动作先模拟本单要写回的清单与锁文件，再固定环境策略。外部文件按已打开的父目录读取并核对身份，已完成路径的查询使用集合。

### 结果反馈和批量恢复复验

命令已经发送、回执丢失时，结果说明按 `UNKNOWN` 单列“执行结果未知，需人工核实”。`PENDING` 表示工具明确回执已受理。两种情况整单都为 `PARTIAL`。超时后只执行一次的用例同时覆盖中、英文，cron 用例也核对了下一轮模型收到的完整说明。混合操作里无法观察到的部分以“未能撤销或核实”列出。

文件批量写回后，通过集合查询失败与缺少原内容的路径。三文件用例中，两项成功、一项暂时无法写入。人工在两次确认之间改动一个已成功的文件，重试只恢复上次失败的文件。

2026-12-08 在 macOS 本地 APFS 上，以真实记录和动作运行单项撤销执行器。替换文件执行和持久化后，各重复 9 次，半数动作返回失败或缺失。1,000 / 4,000 项的调度中位数分别为 1.35 / 5.16 ms。另用同一份 4 KiB 内容批量写回实际文件，各 3 次，中位数为 192 / 751 ms，逐文件核对内容。单个 1 GiB 文件恢复时，APFS 克隆调用未进入复制分支（0.22 ms），禁用克隆后逐字节复制（249 ms）；两个结果单独核验 SHA-256，校验耗时未计入恢复。上述数字仅描述该机与该文件系统。

本轮 Core 撤销、Shell、进程、权限与 cron 相关测试共 529 项通过，14 项 Windows / PowerShell 专属测试在当前环境跳过。
