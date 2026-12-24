---
title: 日志类别独立文件、多进程安全写入与统一行格式
slug: log-category-file-and-multi-process-rotation
type: F
status: implemented
author: hh0205

created: 2026-12-08
updated: 2026-12-22
modules:
- openjiuwen/core/common/logging
files:
- openjiuwen/core/common/logging/default/config_provider.py
- openjiuwen/core/common/logging/default/default_impl.py
- openjiuwen/core/common/logging/default/constant.py
- openjiuwen/core/common/logging/CLAUDE.md
- tests/unit_tests/core/common/log/test_logger.py
- tests/unit_tests/core/common/log/test_safe_rotating_handler.py
- tests/unit_tests/core/common/log/test_log_line_format.py
- tests/unit_tests/core/common/log/test_multi_process_rotation.py
designs: []
design_note: 按 JiuwenSwarm 仓库的《日志整改方案-第一二步》实施（用户已确认的方案，未在本仓登记设计文档），无独立设计。
id: F_20261208_0105_log-category-file-and-multi-process-rotation
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261208_0105_log-category-file-and-multi-process-rotation.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 7fe000fb255c8e6faa24087a3df27e2051be1167
  migration_sha256: 2a53ded69423dc111fbf285d4522ea18411d7f18f316ccac27756765948d6cdb
migration_source: .agents/agent-docs/features/F_20261208_0105_log-category-file-and-multi-process-rotation.md
migration_revision: 719e49cdb05c2bfa988c4ddcae158da2125cd54d
migration_blob: 7fe000fb255c8e6faa24087a3df27e2051be1167
migration_sha256: 2a53ded69423dc111fbf285d4522ea18411d7f18f316ccac27756765948d6cdb
---

# 日志类别独立文件、多进程安全写入与统一行格式（F_20261208_0105）

## 背景

JiuwenSwarm 的日志整改要求 15 个主要日志使用同一种行格式和轮转规则，其中 4 个 JiuwenSwarm 自己的日志也改由本仓的 LogManager 创建文件 handler；`gateway.log`、`channel.log`、`agent_server.log`、`permissions.log` 会被几个进程同时写，在 Windows 上会互相覆盖。本仓做三处通用改动，不为 JiuwenSwarm 写专门逻辑。

## 实际实现与开发决策

- **每个类别可以带自己的文件和输出。** `loggers:` 下除了 `level`，还可以写 `log_file` 和 `output`，它们优先于配置根部的同名设置。`log_file` 是绝对路径时原样使用，是相对路径时接在 `log_path` 后面。类型不对（`log_file` 不是字符串、`output` 不是字符串列表）在加载配置时报 `COMMON_LOG_CONFIG_INVALID`。值写成空（YAML 里的 `null`）等于没写，用共享的设置。内置的四个类别同样适用。
- **新增根键 `lock_path`。** 指定轮转锁文件所在的目录，锁文件名为 `<日志文件名>.lock`；不设置时锁文件放在日志文件旁边。这个目录经过敏感路径校验：加载配置时校验一次，直接构造 `DefaultLogger` 时在建文件 handler 之前再校验一次；建这个目录时权限是 `0o750`。
- **`SafeRotatingFileHandler` 可被多个进程安全地同时使用。**
    - Windows 上以追加方式打开文件时，在 `_open` 里用 `FILE_APPEND_DATA` 打开，由系统保证每次写入都接在文件末尾；换行和编码行为与文本模式的 `open()` 一致。其他模式照标准库的做法，其他平台沿用 `O_APPEND`。
    - 追加持共享写入锁。轮转锁用非阻塞加重试，最多等 1 秒，超时后继续追加，过 1 秒再尝试轮转。轮转拿到锁后再独占写入锁，覆盖复制、归档就位和截断。
    - 拿到锁以后先看文件有没有被别的进程清空：文件比发现它写满的时候小，或者比拿锁之前小，说明别的进程刚轮转过，本次不再轮转。否则会把只剩几行的文件再归档一次，得到一份不完整的归档。
    - 锁库可能将锁竞争报成 `AlreadyLocked` 或普通的 `LockException`，两种竞争都会按等待策略处理。文件系统不支持写入锁时继续追加，暂缓轮转。
    - 等锁等到超时，打开的锁文件会关掉。
    - 复制当前文件并就位后再清空当前文件。复制失败时保留当前文件，截断失败时回滚本次归档。轮转持续失败时，当前文件再长大一倍以前不重复尝试。
    - 默认按轮转时的机器本地时间命名，例如 `gateway_20261222_090000.log`。归档名已被占用时继续追加到当前文件，等到下一秒再尝试轮转。`backup_count` 统计符合该命名格式的归档，成功截断后按文件修改时间从旧到新清理超额归档。已有 `.1`、`.2` 文件留在原处。显式 `backup_file_pattern` 继续支持 SDK 自定义编号归档。
- **默认的每行格式统一。** 为 `时间.毫秒 | 级别 | 类别名 | 关联键 | 消息`。`ContextFilter` 为每条记录补上 `correlation` 字段：上下文里绑定了 trace id 时为 `session_id=<trace id>`，否则为空；占位值 `default_trace_id` 不写进日志。控制台和文件使用同一格式。用户在配置里自定义的 `format` 不受影响，`trace_id`、`log_type` 等字段照常可用。

loguru backend 的类别配置仍然只接受 `level`。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-21：日志模块的单元测试（`tests/unit_tests/core/common/log`），包括类别文件与空值、`lock_path` 的校验、行格式、锁的等待与超时后的暂停、被占用的锁、不支持的锁、补末尾后清空、文件被别的进程清空后不再轮转、Windows 上的打开方式、多进程共写一个文件 | 本地工作区，Windows 11，Python 3.11 | `.venv/Scripts/python.exe -B -m pytest tests/unit_tests/core/common/log -q --no-cov` | 通过：159 passed | Linux、macOS 上没有在本地运行 |
| 2026-12-21：每一项行为都由用例检查 | 同上 | 脚本逐个去掉一项行为，运行检查它的用例，再恢复代码 | 去掉以后检查它的用例都失败：补末尾时只补末尾、超时后的暂停、被占用的锁、超时后关闭锁文件、Windows 上按打开方式打开、`lock_path` 的校验、类别设置的空值、文件被别的进程清空后不再轮转、行格式用例开始前的会话重置 | — |
| 2026-12-21：行格式的用例不受同一进程里先前绑定的会话影响 | 同上 | 在同一个进程里先绑定会话 `recover_ckpt_…`，再运行 `test_log_line_format.py` | 通过：9 passed；运行结束后，先前的会话恢复原值 | — |
| 2026-12-21：`tests/unit_tests/core/common` 全量 | 同上 | `.venv/Scripts/python.exe -B -m pytest tests/unit_tests/core/common -q --no-cov` | 通过：437 passed，1 skipped。跳过的是文件权限的用例，它只在 Linux 和 macOS 上运行 | — |
| 2026-12-22：初版时间戳归档（带序号） | 本地工作区，Windows 11，Python 3.11 | `pytest tests/unit_tests/core/common/log --no-cov` | 165 项通过，覆盖按时间保留、旧编号文件、显式自定义编号、截断失败及多进程共写 | Linux 和 macOS 未复跑 |
| 2026-12-22：归档名使用精确到秒的时间戳 | 同上 | 同一组日志用例，单独复跑归档保留用例 | 首轮 164 项通过，修正预置手工文件的测试断言后，余下 1 项复跑通过。覆盖时间戳命名、同名归档受保护和原有编号文件保留 | Linux 和 macOS 未复跑 |

多进程用例 `test_three_processes_share_one_file_without_damaging_lines` 让 3 个进程同时向一个文件写带编号的记录并触发多次轮转，检查归档和当前文件中每条记录完整且恰好出现一次，以及各进程的记录顺序。

## 验证结论

- Windows 回归覆盖类别独立文件、路径校验、行格式、共享追加和独占轮转、失败时保留当前文件，以及新的时间戳归档和保留规则。
- Linux、macOS 上的追加写与轮转锁未随这次时间戳改动复跑。JiuwenSwarm 构建需要带有本次改动的 agent-core 依赖。
