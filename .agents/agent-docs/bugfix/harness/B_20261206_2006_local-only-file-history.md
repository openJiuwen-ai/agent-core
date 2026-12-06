---
id: B_20261206_2006_local-only-file-history
title: 文件操作历史限定在本地执行
type: B
author: jackqian-mac
modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/tools/filesystem.py
  - openjiuwen/harness/tools/shell/bash/_tool.py
  - openjiuwen/harness/tools/shell/powershell/_tool.py
  - tests/unit_tests/harness/tools/test_file_op_history.py
designs: []
design_note: 依据工具契约修正宿主文件历史的执行范围。
---

# 文件操作历史限定在本地执行

文件写入、编辑及 Shell 删除记录共用宿主的文件操作历史。原路径只检查会话是否存在，因此沙箱工具仍会进入宿主历史流程。Shell 的历史扫描也会按宿主文件状态判断删除。

文件工具写入历史前检查 `SysOperation.mode`。Bash 和 PowerShell 在普通及流式入口生成历史路径前使用相同检查。因此预读与历史扫描只随本地执行发生，沙箱操作由配置的 `SysOperation` 执行。约束见 [S_05 工具契约](../../specs/harness/S_05_tools-contract.md)。

## 验证

在 macOS、Python 3.11 中使用工作树源码运行文件历史、文件工具、Bash 和 PowerShell 四组单测。基线通过 209 项。新增的 10 项用例在基线上通过 5 项本地模式检查，5 项沙箱模式检查失败。候选通过 219 项，覆盖两种执行模式的文件历史，以及两类 Shell 普通和流式入口的历史扫描。PowerShell 的 7 项平台用例在 macOS 跳过。新增 Shell 用例以执行边界替身驱动工具入口。
