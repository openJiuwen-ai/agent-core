---
id: B_20261207_1419_windows-rg-invocation
title: Windows 本地 grep 的 PowerShell 调用和错误识别
type: B
author: "NickFuryXXX"
author_email: "huhuanran2@huawei.com"
modules: [openjiuwen/harness/tools]
files: [openjiuwen/harness/tools/filesystem.py, tests/unit_tests/harness/tools/test_rg_binary.py, tests/unit_tests/harness/tools/test_filesystem_tools.py]
designs: []
design_note: 修复现有 GrepTool 本地 Windows 路径和错误呈现。
---

# Windows 本地 grep 的 PowerShell 调用和错误识别

本地 Windows 工具选择已安装的 rg 时，PowerShell 会把带引号的路径解析成字符串。缺少调用运算符导致参数解析失败，退出码 1 携带诊断。GrepTool 原先将该退出码一律视为无匹配。

Windows 本地固定路径使用 PowerShell 调用运算符。子进程脚本读取 `$LASTEXITCODE`，把 rg 的无匹配结果单独标记，再由 GrepTool 还原为退出码 1。这样，rg 无匹配时即使输出告警也仍是成功结果。PowerShell 解析失败或 rg 搜索失败都会保留诊断。POSIX、JiuwenBox 动态候选和 Select-String 的判定沿用原实现。

修复初版的定向回归为 53 项通过、6 项跳过。Windows 普通执行和 DLL Guard 均用 WinGet rg 命中了第四轮验证文件。

处理检视意见后，从 `test_rg_binary.py`、`test_grep_select_string.py` 和 `test_filesystem_tools.py` 定向执行 grep 相关用例，48 项通过、6 项跳过。Windows 本地和 DLL Guard 均在配置 rg 白名单的条件下实测命中、有 stderr 诊断的无匹配、非法正则和 PowerShell 解析失败。无匹配用例启用 rg 的 `--debug` 产生真实的 stderr 输出。

## 第五轮复测发现的单文件路径标签

rg 搜单文件时默认省略文件名，原始输出以行号开头，内容中的冒号进一步干扰了路径解析。rg 和 GNU grep 都显式输出文件名，GrepTool 用已知的单文件路径识别内容行和上下文行的来源。单文件计数同样携带文件名。

新增用例覆盖默认行号、关闭行号、上下文、单文件计数和文件列表。修复前 4 项失败、1 项通过，修复后 5 项全通过。上述三文件定向回归共 53 项通过、6 项跳过。用原 `verify5.txt` 验证了 Windows 本地和 DLL Guard 的单文件标签、目录内同名文件、文件列表和计数。

## 目录搜索的上下文路径

`rg` 和 GNU grep 在带上下文的内容搜索中用 NUL 标记文件名结束位置，并保留行号供 Core 区分命中行和上下文行。Core 将两类路径都转换为相对于搜索目录的路径，保留命中的 `:` 和上下文的 `-`。关闭行号时，只省略展示中的行号。

用 `logs/report-2026-final.txt` 覆盖文件名中的 `-数字-`，上下文文本也包含相似分隔符。两个 Windows 回归用例在修复前均失败，修复后通过。Windows 本地和 DLL Guard 的真实 rg 调用，以及 GNU grep 输出的格式化，都验证了开启和关闭行号的结果。三个测试文件定向回归共 55 项通过、6 项跳过。
