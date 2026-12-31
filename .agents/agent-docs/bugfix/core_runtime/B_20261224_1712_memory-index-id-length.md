---
id: B_20261224_1712_memory-index-id-length
title: SimpleMemoryIndex 静默丢弃非 24 字符长度记忆 ID 修复
type: B
author: fww111
author_email: 255940790@qq.com
modules:
  - openjiuwen/core/foundation/store/index
files:
  - openjiuwen/core/foundation/store/index/simple_memory_index.py
  - tests/unit_tests/core/foundation/store/test_simple_memory_index.py
  - tests/unit_tests/core/foundation/store/test_base_memory_index.py
  - tests/unit_tests/core/memory/test_long_term_memory_codec_integration.py
designs: []
design_note: 对既有 SimpleMemoryIndex 定宽 ID 编码机制的小范围防御性修复，读取路径与旧存储格式保持零变化，未形成独立设计文档。
---

# SimpleMemoryIndex 静默丢弃非 24 字符长度记忆 ID 修复

## 现象与根因

现象：`SimpleMemoryIndex` 用单个拼接字符串维护全部记忆 ID，隐式假设每个 ID 固定 24 字符（`_BYTE_NUM_PER_ID = 24`）：`_append_id` 直接字符串拼接（无分隔符无校验），`_parse_all_ids` / `_remove_id` 按固定 24 字符切片。任何长度不是 24 的 ID（如 `uuid4().hex` 是 32 字符）写入后，下次解析切片错位——不只坏 ID 本身丢失，其后追加的所有正常 ID 也会错位损坏。参考 issue：https://atomgit.com/openJiuwen/agent-core/issues/2938

最小复现（修复前，依次写入 24/32/24 字符三个 ID 后解析）：

```
raw tracking value len=56 (expect 56 if both appended)
parsed ids: ['aaaaaaaaaaaaaaaaaaaaaaaa', 'bbbbbbbbbbbbbbbbbbbbbbbb']
good id recovered: True
bad  id recovered: False
after appending good2: parsed=['aaaaaaaaaaaaaaaaaaaaaaaa', 'bbbbbbbbbbbbbbbbbbbbbbbb', 'bbbbbbbbcccccccccccccccc']
good2 recovered: False
```

根因：写入入口对 ID 长度零校验，编码格式（无分隔符定宽拼接）本身无法容纳变长 ID；损坏是静默的，读回时不报错，只丢数据。

## 修复与边界

修复（openjiuwen/core/foundation/store/index/simple_memory_index.py）——选择 fail-fast 方案，理由：

1. 调用方排查确认：内部唯一的 ID 生成器 `DataIdManager.generate_next_id` 产出 12 字节 hex，恰好 24 字符，与既有格式吻合；但 `MemoryDoc.id` 是自由字符串字段，公共 API `add_memories` 无法在类型上约束长度，任何外部调用方都可能传入变长 ID。
2. 分隔符方案虽可无损支持任意长度，但会破坏旧存储格式兼容（旧数据是无分隔符的定宽拼接串，需要双格式解析），且该类已标记 deprecated、仅服务旧架构数据迁移，扩展格式收益低、回归风险高。
3. 具体改动：新增 `_validate_mem_id`（长度非 24 时 `build_error(MEMORY_ADD_MEMORY_EXECUTION_ERROR)`）；`add_memories` 开头在任何写操作前校验全部 `doc.id`（保证原子性，vector store 不留半写状态）；`_add_id_to_tracking` 底层兜底校验（覆盖非 add_memories 的内部路径）。

边界（行为保持不变的部分）：

- 读取路径 `_parse_all_ids` / `_remove_id` 零改动：旧架构写入的定宽拼接串照常解析。
- `delete_memories` 不追加 ID，`_remove_id` 对不匹配 ID 本就是无害 no-op，不加校验。
- KV 里已存在的损坏跟踪串（长度非 24 的倍数）按原行为截断解析，本次不扩大到存量数据修复。
- `update_memories` 内部走 `add_memories`，自动被校验覆盖。

测试同步：既有测试中 `"m1"`（2 字符）、`f"test{i:022d}"`（26 字符）等不符合旧格式约定的 ID 统一改为 24 字符等价格式（`_CODEC_MID`、`_fid()` 补齐），这些短 ID 在旧机制下单条写入"碰巧能用"、多条混合时同样会触发本 bug。

## 验证

最小复现（修复后）：32 字符 ID 写入显式报错，24 字符 ID 正常往返：

```
TRACKING: raised as expected: [158002] failed to add tracking index memory, reason:
memory id must be exactly 24 characters (got 32): the legacy tracking index encodes
ids as a fixed-width concatenation and cannot store other lengths
GOOD ID: recovered=True
```

回归测试（仓库根目录）：

```
$ PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m pytest tests/unit_tests/core/foundation/store/test_simple_memory_index.py tests/unit_tests/core/foundation/store/test_base_memory_index.py tests/unit_tests/core/memory/test_long_term_memory_codec_integration.py tests/unit_tests/core/memory/manage/mem_model/test_user_mem_store.py tests/unit_tests/core/memory/migration/migrator/test_index_migration_integration.py tests/unit_tests/core/memory/test_long_term_memory_register_plugin.py -p no:cacheprovider
======================= 103 passed, 1 warning in 3.13s ========================
```

新增用例（tests/unit_tests/core/foundation/store/test_simple_memory_index.py，`TestMemIdLengthValidation`）：`test_24_char_id_roundtrip`（24 字符 ID 读写删既有行为）、`test_add_rejects_non_24_char_id_before_any_write`（32 字符 ID 报错且 KV/vector 零残留）、`test_update_rejects_non_24_char_id`、`test_tracking_append_rejects_non_24_char_id`（底层兜底）、`test_legacy_fixed_width_payload_still_parsed`（旧格式拼接串照常列出）。

格式检查：`uv tool run ruff format --diff <改动文件>`，新增行均未被标记（文件中原有代码的既有风格差异与改动前一致，未顺手改动）；`ruff check` 错误数与基线持平（均为既有 import 排序问题）。
