---
id: B_20261203_0012_windows-test-env-platform-gating
title: Windows 上四组单测误报：环境变量槽位、子进程探针环境、POSIX-only 特性缺 gating、git 路径分隔符
type: B
author: linghb
author_email: 957733934@qq.com
modules:
  - openjiuwen/core/common/security
  - openjiuwen/core/session/checkpointer
  - openjiuwen/harness/security
  - openjiuwen/harness/tools/worktree
files:
  - tests/unit_tests/core/common/security/test_security_url_utils.py
  - tests/unit_tests/core/session/checkpointer/test_inmemory_checkpointer.py
  - tests/unit_tests/harness/security/test_literal_shell_permissions.py
  - tests/unit_tests/harness/tools/worktree/test_backend.py
  - tests/unit_tests/harness/tools/worktree/test_manager.py
  - openjiuwen/harness/tools/worktree/git.py
designs: []
design_note: 平台特定测试修复与一处返回值归一，不改变公开契约，无需独立设计。
---

# Windows 上四组单测误报修复记录

## 现象与影响

Windows（Python 3.11）上以下单测持续失败，共 20 例，均与产品逻辑无关：

1. `test_security_url_utils.py` 4 例：`should_bypass_proxy` 返回 False。
2. `test_inmemory_checkpointer.py` 2 例：子进程探针无输出，断言前崩溃。
3. `test_literal_shell_permissions.py` 11 例：字面量授权路径全部返回 ASK。
4. worktree 三文件 3 例：git 根路径比较不等 / mock 路径形态不符 / 期望异常类型不符。

Linux CI 不受影响；这些失败掩盖了 Windows 开发环境的真实回归信号。

## 根因与修复决策

1. **环境变量槽位**：Windows `os.environ` 大小写不敏感，`monkeypatch.delenv("no_proxy")` 会把刚 `setenv` 的 `NO_PROXY` 一并删除（实测 pop 前后 NO_PROXY 从有值变 None）。Windows 上单一槽位意味着 setenv 已完全控制输入，delenv 仅在 POSIX 需要保留（两个独立键可能同时存在）。修复：`_clear_lowercase_no_proxy` 辅助函数按 `os.name` 条件执行 delenv。
2. **子进程探针环境**：探针 env 只含 PATH/HOME/PYTHONPATH。Windows 上缺 `SYSTEMROOT` 使 `import asyncio`（WinSock 初始化）抛 WinError 10106，缺 `USERPROFILE` 使 `Path.home()` 抛 RuntimeError，探针在报告前崩溃（实测补齐两变量后探针正常）。修复：`os.name == "nt"` 时补 `SYSTEMROOT` 与 `USERPROFILE`。
3. **POSIX-only 特性缺 gating**：`parse_literal_shell` 首行 `if os.name == "nt": return None`（fail-closed 设计，提交 2f24b478c 引入即如此），所有基于字面量证据的断言（ALLOW、deny 标记、路径补充）在 Windows 上必然失败。修复：模块级 `pytestmark = pytest.mark.skipif(os.name == "nt", ...)`，与 `test_lsp_client.py` 的既有先例一致。
4. **git 路径分隔符**：`git rev-parse --show-toplevel` 在 Windows 输出正斜杠（实测 `C:/Users/...`），`find_git_root` 原样返回，调用方与测试用原生反斜杠比较。产品修复：返回 `os.path.normpath(r.stdout)`（POSIX 上 no-op）；`find_canonical_git_root` 委托它，同步修正。测试侧：`test_manager` 的 mock workspace 经 `Path.resolve()` 后变为盘符绝对路径，期望值改用解析后形态；`test_backend` 的期望异常按平台选择（POSIX `FileNotFoundError` / Windows `NotADirectoryError` WinError 267，两者都是 OSError 子类，测试本意即"缺目录时报错"）。

## 回归证据与适用范围

基线 `86be81e32`（develop HEAD），Windows 10、Python 3.11.15、uv 环境。

```text
uv run pytest tests/unit_tests/core/common/security/ -q          # 4 passed（修复前 4 failed）
uv run pytest tests/unit_tests/core/session/ -q                  # 472 passed（修复前 2 failed）
uv run pytest tests/unit_tests/harness/security/ -q              # 295 passed 111 skipped（修复前 11 failed）
uv run pytest tests/unit_tests/harness/tools/worktree/ -q        # 174 passed（修复前 3 failed）
uv run pytest tests/unit_tests/agent_teams/ -q                   # 失败集与基线完全一致（10 例预存在，与本修复无关）
```

core 全量：24 failed / 7508 passed——失败集即本机 MAX_PATH=260 环境限制（22 例 context_engine 归档路径 262>260，注册表确认 LongPathsEnabled=0）加 1 例锁清理 mtime 竞态 flake（单跑通过），均非本修复引入。harness tools 全量中 grep 相关 6 例为"无 rg 的 Windows + allowlist"设计缺口（Select-String 回退命令以 `$ErrorActionPreference=` 开头，不匹配任何可执行文件前缀），见遗留。

## 防错模式与资料同步

平台差异断言模式：Windows 上 (a) `os.environ` 键大小写不敏感；(b) 子进程最小 env 需 `SYSTEMROOT`/`USERPROFILE`；(c) `Path.resolve()` 会把 POSIX 风格绝对路径变成盘符路径；(d) 缺目录的 subprocess cwd 抛 `NotADirectoryError` 而非 `FileNotFoundError`。已写入本记录，供后续 Windows 相关测试参考。

## 遗留与后续

1. 无 rg 的 Windows 上 GrepTool 的 Select-String 回退与 `shell_allowlist` 不兼容（命令以 PS 赋值前缀开头），涉及安全敏感的 `_check_allowlist` 语义，建议单独立项设计后再修。
2. `_release_lease` touch 与 `cleanup_expired_locks` mtime 检查存在浮点舍入竞态（量化约 13% 触发窗口，实测 55 次出现 2 次），修复需设计取舍，建议另立 issue。
3. 本机 MAX_PATH=260 导致的 22 例失败为环境限制，建议 CI 保持 Linux 并在贡献文档注明 Windows 开发环境需开启 LongPathsEnabled。
