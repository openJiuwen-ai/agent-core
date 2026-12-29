---
id: B_20261229_1540_git-bash-discovery
title: Windows 上 Git Bash 查找不全且命中 launcher
type: B
author: chenran (L)
author_email: chenran0522@gmail.com
modules:
  - openjiuwen/core/sys_operation
files:
  - openjiuwen/core/sys_operation/shell_discovery.py
  - openjiuwen/core/sys_operation/local/shell_operation.py
  - tests/unit_tests/core/sys_operation/test_shell_discovery.py
designs: []
design_note: 用户确认按现有 shell 执行契约修复，无独立设计。
---

# Windows 上 Git Bash 查找不全且命中 launcher

## 现象与影响

JiuwenSwarm GitHub #16585 / GitCode #8756 报告提示词与命令执行各自查找 Git Bash，结果不一致。
agent-core 的 `shell_operation.py` 是第三份实现，主 `bash` 工具使用它，存在同类缺陷：

- PATH 中是 `mingw64/bin/git.exe` 时找不到 Git Bash；只有 `usr/bin/bash.exe` 时也找不到。
- 选中的 `bin/bash.exe` 只是 launcher。只结束它的 PID 时，真正的 shell 继续运行并占用输出管道。
- WSL 判断遗漏 `Sysnative\bash.exe`。

## 根因与修复决策

查找逻辑没有公共入口，各处独立演化。新增 `shell_discovery.py` 作为唯一实现，供执行端和 JiuwenSwarm 共用。

- 每个安装目录优先 `usr/bin/bash.exe`；`GIT_BASH` 或 PATH 指向 launcher 时也换成同一安装的真实 shell。
- 从 `git.exe` 向上逐级推断安装目录，不要求目录名为 `Git`；不探测盘符根目录。
- 绕过 launcher 会丢失它设置的 `MSYSTEM`，`/etc/profile` 因此不把 `mingw64/bin` 加入 PATH，
  Git 不在 PATH 时 bash 内找不到 `git`。启动时按安装的工具链目录补回该变量。
  以 `cmd/git.exe` 识别 Git for Windows，缺少 launcher 的安装也会补。
  不能只看工具链目录：MSYS2 也可能有 `mingw64/bin`，应保持其默认环境。
- 显式指定 `shell_type=bash` 且没有原生 bash 时仍可使用 WSL，保持既有行为。

未采用“保留 launcher、改为结束整个进程树”：agent-core 的 Windows Job 已能做到，但不使用 Job 的调用方仍受影响。

## 回归证据与适用范围

Windows 11 / Python 3.12 / 本机 Git for Windows，基于 develop `df953ed45`：

- 只结束 PID 后，输出管道关闭耗时：launcher 6.86 秒（等命令自行结束），`usr/bin/bash.exe` 0.00 秒。
- 最小 PATH 下，补 `MSYSTEM` 后与 launcher 的环境只差 `EXEPATH`、`PLINK_PROTOCOL` 和 PATH 重复项，工作目录一致。
- 真实 Git Bash 用例在 Git 不在 PATH 时能找到 `git`、`ls`、`grep`；去掉 `MSYSTEM` 后该用例失败。
- 复制本机 Git 并去掉 `bin/bash.exe`，最小 PATH 下补 `MSYSTEM` 前 `git` 报 command not found，补后正常。

其余安装布局用临时目录模拟。未在 ARM64、32 位 Git 或 MSYS2 真机上验证。

## 防错模式与资料同步

在 Git Bash 中运行测试会继承 `MSYSTEM`，掩盖启动环境缺失；相关用例必须显式清除它。

## 遗留与后续

JiuwenSwarm 的 `shell_environment.py` 和 `command_tools.py` 需改用本模块并更新 agent-core 版本，提示词与执行端才会一致。
