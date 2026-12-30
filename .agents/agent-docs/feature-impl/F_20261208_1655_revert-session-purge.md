---
id: F_20261208_1655_revert-session-purge
title: 按会话持有和回收撤销数据
type: F
modules: [openjiuwen/harness]
files: [openjiuwen/harness/revert/manager.py, openjiuwen/harness/revert/store.py, tests/unit_tests/harness/revert/test_session_purge.py]
designs: [D-20261129-1937-tool-undo]
author: Song Haoran
author_email: song.haoran@h-partners.com

path_date: '2026-12-08'
path_topic: revert-session-purge
path_date_note: 保留原文件名、稳定 ID 或正文建档日期；固定 Git 原稿见 migration_revision / migration_blob。
path_time: '16:55'
path_time_note: 保留原稳定 ID 和原文件名的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261208_1655_revert-session-purge.md
  migration_revision: 4cab76da58e07e865b5425385f11385ee5222dc7
  migration_blob: 388f37990060815892d5d62c3e8b4222cc8029c2
  migration_sha256: 1702d63cbe108a8dc2615db9bfbea5751fa79759095cc15c4bddd92f71855831
- migration_source: .agents/agent-docs/features/F_20261208_1655_revert-session-purge.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 388f37990060815892d5d62c3e8b4222cc8029c2
  migration_sha256: 1702d63cbe108a8dc2615db9bfbea5751fa79759095cc15c4bddd92f71855831
migration_source: .agents/agent-docs/features/F_20261208_1655_revert-session-purge.md
migration_revision: 517d3dffb1a7368ed02e4a32b9d00109243743d0
migration_blob: 388f37990060815892d5d62c3e8b4222cc8029c2
migration_sha256: 1702d63cbe108a8dc2615db9bfbea5751fa79759095cc15c4bddd92f71855831
---

# 按会话持有和回收撤销数据

2026-12-08，设计见 [D-20261129-1937-tool-undo](../designs/active/D-20261129-1937-tool-undo/design.md)，契约见 S_20。原先两个会话在同一工作区按内容共享备份，删除一段操作历史后仍会留下文件内容、确认单和基线。

宿主在构造管理器时指定稳定的聊天 ID 作为存储所有者。独立使用 Core 时默认以 Core 会话为所有者。SQLite 保持共享，确认单、实际 Core ID、基线与其它记录按所有者分组。每个所有者使用自己的内容目录，同一会话内内容相同的文件只存一次。这样可以直接释放一个会话的备份，无需枚举其它会话，也避免了在另一个会话写入文件和保存操作记录之间回收它的备份。

宿主受理删除时封住新轮次和确认，销毁 agent 前等候已进入执行的确认。停轮后 Core 等待该会话尚在写盘的备份任务，删除对象目录和元数据，释放工作区锁。两步之间发生故障后，宿主可用同一聊天 ID 重试。功能尚未上线，不读取也不迁移按工作区共享的旧布局。

一轮结束不等首次扫描：没有工具调用的一轮（如只说"你好"）回答完即结束，扫描在后台继续；删除该会话时等它写完再删目录。

回归覆盖两个聊天使用同一个 Core ID、同内容工作区文件和外部文件、旧确认单、待写说明、取消调用时仍在执行的文件复制、确认与删除并发、用 Core ID 删除被拒绝，以及一轮在首次扫描完成前结束、删除等扫描写完。验证直接读取文件字节、实际 SQLite 键和对象目录。WorkSwarm 的删除进度由宿主维护。

撤销模块 129 项通过；变异检查 4 项全部发现（一轮结束又等扫描、删除不等后台复制、键前缀改动、不核对所有者）。
