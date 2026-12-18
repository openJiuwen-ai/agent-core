---
id: B_20261218_1144_windows-uac-result
title: Windows 授权启动与子进程结果混淆
type: B
author: ShowHsiang
author_email: xiangxiaoneng@h-partners.com
modules:
  - openjiuwen/harness/tools/shell
  - openjiuwen/core/sys_operation
files:
  - openjiuwen/core/sys_operation/local/shell_operation.py
  - openjiuwen/core/sys_operation/local/windows_elevation.py
  - openjiuwen/harness/tools/shell/_windows_elevation.py
  - openjiuwen/harness/tools/shell/bash/_tool.py
  - openjiuwen/harness/tools/shell/powershell/_tool.py
  - tests/unit_tests/harness/tools/test_windows_elevation.py
  - tests/unit_tests/harness/tools/test_bash/test_bash_tool.py
designs: []
design_note: 用户确认按现有工具和权限契约修复，无独立设计。
---

# Windows 授权启动与子进程结果混淆

## 现象与影响

[JiuwenSwarm #10702](https://github.com/openJiuwen-ai/jiuwenswarm/issues/10702) 报告管理自启动项时反复弹窗。
截图不足以确定每次操作的系统返回值。非提权对照实验中，子进程退出 5 时，启动它的 PowerShell 仍报告成功；
据此外推用户拒绝或系统设置已改变都不可靠。

## 根因与修复决策

按 [S_05](../../specs/harness/S_05_tools-contract.md) 保留工具参数和授权边界。
仅观察本地 Windows 上显式的单条字面量 Start-Process -Verb RunAs，先对原命令执行既有检查，
再补足 Wait 和 PassThru。启动 Win32 码与子进程退出码分开，普通非零退出不触发提权。
等待超时或缺失状态不能证明用户拒绝，也不证明子进程已经停止。取消调用仍向上传播。
不引入常驻管理员进程或临时特权脚本。启动异常保留可用的错误信息；不重定向管理员窗口中的输出。

## 回归证据与适用范围

Windows / Python 3.11.5，基于 release/v0.1.23。运行 tests/unit_tests/harness/tools 下的
test_windows_elevation.py、test_bash、test_powershell，以及 tests/unit_tests/core/sys_operation/local/test_shell_operation.py：
337 通过、10 跳过。原 Windows 超时用例被 cmd 当作普通 echo，改用 PowerShell 等待后原断言通过。
模拟启动器验证实际 PowerShell 脚本、原命令白名单、单次调用、调用取消与退出码 5/1223 的不同来源。

## 遗留与后续

未触发真实 UAC 或修改开机项。宿主应在获用户明确授权后才发起操作，取消后停止；
其他结果只读复核。任意复合脚本、非本地执行不套用本契约。
