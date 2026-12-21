---
id: B_20261218_1144_windows-uac-result
title: Windows 授权启动与子进程结果混淆
type: B
author: ShowHsiang
author_email: xiangxiaoneng@h-partners.com
modules:
  - openjiuwen/harness/tools/shell
  - openjiuwen/harness/prompts/tools
  - openjiuwen/core/sys_operation
files:
  - openjiuwen/core/sys_operation/local/shell_operation.py
  - openjiuwen/core/sys_operation/local/windows_elevation.py
  - openjiuwen/harness/tools/shell/_windows_elevation.py
  - openjiuwen/harness/tools/shell/bash/_tool.py
  - openjiuwen/harness/tools/shell/powershell/_tool.py
  - openjiuwen/harness/prompts/tools/bash.py
  - openjiuwen/harness/prompts/tools/powershell.py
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
再按原程序和参数通过 Windows 的 RunAs 动词启动一次，等待直接子进程退出。
省略 `-Wait` 也不再于启动时返回。启动 Win32 码与子进程退出码分开，普通非零退出不触发提权。
等待超时或缺失状态不能证明用户拒绝，也不证明子进程已经停止。取消调用仍向上传播。
不引入常驻管理员进程或临时特权脚本。启动异常保留可用的错误信息；不重定向管理员窗口中的输出。

## 回归证据与适用范围

Windows / Python 3.11.5，基于 release/v0.1.23。首次回归 337 通过、10 跳过，但模拟异常没有复现
Windows PowerShell 5.1 的实际行为。真实弹窗选择“否”时，`Start-Process` 抛出
`InvalidOperationException`，没有保留原始 Win32 异常，最初返回了 `unknown`。
改用 `ProcessStartInfo`（`UseShellExecute=true`、`Verb=RunAs`）保留系统同意弹窗及原生错误码；
不解析本地化报错，不二次启动。脚本和读取端统一使用 UTF-8 传输状态 JSON。

使用非管理员进程调用本地 `BashTool`，通过真实 UAC 对 Windows PowerShell 进程做只读管理员身份检查：

| 场景 | 实测结果 |
|---|---|
| 不提权运行相同检查 | 退出码 1 |
| 允许 | `exited_ok`，子进程退出码 0，无启动错误码 |
| 拒绝 | `cancelled`，Win32 1223，无子进程退出码，未自动重试 |

原超时用例虽改为 `Write-Output` 和 `Start-Sleep`，但本机 `auto` 仍选择 cmd。
现显式使用 PowerShell，同时断言超时报错与超时前标准输出。回归覆盖
`test_windows_elevation.py`、`test_bash`、`test_powershell`、`test_shell_operation.py`
及 `test_tool_descriptions.py`，370 通过、10 跳过。自动化测试不触发 UAC。

## 遗留与后续

手测未修改开机项，未验证常驻图形程序。宿主应在获用户明确授权后才发起操作，取消后停止；
其他结果只读复核。直接进程退出不证明其派生任务已完成。任意复合脚本、非本地执行不套用本契约。
