---
id: B_20261229_1135_windows-bash-utf8-encoding
title: 中文 Windows 下 Bash 文件写成 GBK 且 UTF-8 输出乱码
type: B
author: chenran0522
author_email: chenran0522@gmail.com
modules:
  - system-operations
files:
  - openjiuwen/core/sys_operation/_output_decoder.py
  - openjiuwen/core/sys_operation/local/shell_operation.py
  - openjiuwen/core/sys_operation/local/utils.py
  - openjiuwen/core/sys_operation/managed_shell.py
  - tests/unit_tests/core/sys_operation/test_output_decoder.py
  - tests/unit_tests/core/sys_operation/local/test_shell_encoding.py
designs: []
design_note: 恢复本地 Shell 的 UTF-8 文件与输出行为，不改变公开接口，无独立设计。
---

# 中文 Windows 下 Bash 文件写成 GBK 且 UTF-8 输出乱码

## 现象与影响

GitCode #7658。系统代码页为 936 时，Bash heredoc 写出的中文文件是 GBK 字节，按 UTF-8 读取的下游无法解码；`cat` UTF-8 文件返回乱码。

## 根因与修复决策

`ShellOperation` 用系统代码页设置 `LANG=C.GBK`。Git Bash 据此重编码命令行，heredoc 内容随之变成 GBK。输出也固定按系统代码页解码。

- Windows 下 Bash/sh 改用 UTF-8 locale。继承的非 UTF-8 `LC_ALL`、`LC_CTYPE`、`LANG` 会被清除，因为前两者优先于 `LANG`；调用方显式传入的值保留。
- Bash/sh 输出逐行按 UTF-8 解码，无效时改用系统代码页。`ping` 等原生程序不受 locale 影响，仍输出代码页字节，一条命令可能混合两种编码，因此不能对整段输出只选一种编码。
- cmd 和 PowerShell 的 locale 与输出解码都使用系统代码页。它们的输出不受 locale 影响，而“目录”等 GBK 字节恰好是合法 UTF-8，优先尝试 UTF-8 会乱码；locale 也须一致，否则 cmd 中嵌套的 `bash -c` 会输出 UTF-8。判断依据是解析后的实际 shell，因为 `auto` 会按命令选择。
- 代码页取自 `locale.getencoding()`。`getpreferredencoding()` 在 Python UTF-8 模式下返回 UTF-8，会使原生程序输出乱码。
- 未设置 `PYTHONIOENCODING` 或 `PYTHONUTF8`：前者会影响 PowerShell 管道对 Python 输出的解码，后者会改变用户脚本 `open()` 的默认编码。

## 回归证据与适用范围

Windows 11、代码页 936、Python 3.12、Git Bash。前台、流式、受管和后台执行均用真实 Git Bash 验证；这组 Bash 用例在修复前的实现上全部失败。cmd、PowerShell 和 `auto` 另用真实进程验证“目录”等歧义文本。解码器另行覆盖任意分块边界、混合编码和截断字符。未启动桌面端或调用模型。

## 遗留与后续

- Bash 中的原生程序输出整行恰好也是合法 UTF-8 的 GBK 文本（如单独一行“目录”）时，会被判为 UTF-8。
- cmd 和 PowerShell 中输出 UTF-8 的程序仍按系统代码页解码；经 cmd 启动的 `bash -c` 写文件仍使用系统代码页。
- Python 脚本自行输出或写文件时的默认编码不变，重定向到文件仍可能是 GBK。
- 已写成 GBK 的历史文件不会自动转换。
