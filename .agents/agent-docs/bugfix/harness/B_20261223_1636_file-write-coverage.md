---
id: B_20261223_1636_file-write-coverage
title: 修复完整写入后再次覆盖被误拒
type: B
author: MengHan18
author_email: hanmeng22@huawei.com
modules:
- openjiuwen/harness
files:
- openjiuwen/harness/tools/filesystem.py
- tests/unit_tests/harness/tools/test_filesystem_tools.py
designs: []
design_note: 修复文件工具现有读写记录，无独立设计。
---

# 完整写入后再次覆盖被误拒

原版新建两行文件后，立即再次调用 `write_file` 会报已读取 0/0 行。写后只保存了内容、大小和修改时间，遗漏了总行数和覆盖范围。

写入成功后保存写入者和已知范围。精确编辑可能只基于局部读取，不能因为工具内部读到了整个文件就认为调用者也知道全文。覆盖检查见 [S_05](../../specs/harness/S_05_tools-contract.md)。

`test_filesystem_tools.py` 通过真实文件读写验证连续写、完整读取后编辑、局部读取后编辑、跨会话和保留时间戳的外部改写。未改变后端条件写策略，普通写入仍存在校验与写入之间的竞争窗口。
