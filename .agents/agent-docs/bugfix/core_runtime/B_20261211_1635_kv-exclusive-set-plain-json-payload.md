---
id: B_20261211_1635_kv-exclusive-set-plain-json-payload
title: exclusive_set 在键持有普通 JSON 值时崩溃或错误接管
type: B
author: chenghui0417
author_email: 1013409155@qq.com
modules:
- openjiuwen/core/foundation/store/kv
files:
- openjiuwen/core/foundation/store/kv/db_based_kv_store.py
- tests/unit_tests/core/foundation/store/kv/test_db_based_kv_store.py
designs: []
design_note: 对既有 exclusive_set 契约的防御性修复，与同仓 get() / ShelveStore 的既有口径对齐，无独立设计。
---

# exclusive_set 在键持有普通 JSON 值时崩溃或错误接管

现象有两类：

- 键此前经普通 `set()` 写入标量或数组（如 `"42"`、`"[1, 2]"`）后，对它调用
  `exclusive_set` 抛 `AttributeError`，排他锁加不上。
- `exclusive_expiry` 传入字符串、`null`、数组抛 `TypeError`；布尔、NaN 因
  Python 数值比较规则被误判为「已过期」，错误接管并覆盖持锁方的原值；
  `±Infinity` 碰巧被拒绝，但语义靠巧合而非契约。

根因：`DbBasedKVStore.exclusive_set` 假定存量值一定是
`{exclusive_value, exclusive_expiry}` 信封，`json.loads` 后直接调
`.get(EXCLUSIVE_EXPIRY_KEY)`。非对象载荷解析成 `int`/`list`，没有 `.get()`，
`AttributeError` 逃出 `JSONDecodeError` 守卫。过期时间未做类型与有限性校验：
`bool` 是 `int` 子类，比较不报错；NaN 与任何数比较恒 `False`；NaN/Infinity
虽非标准 JSON 常量，`json.loads` 默认仍解析为 float 进入比较。

修复对齐同仓既有防御口径：`get()` 与 `ShelveStore` 的排他逻辑早已把非对象
载荷当作「无信封」处理。`exclusive_set` 遇非 dict 载荷直接拒绝接管；过期
时间经 `_blocks_exclusive_takeover` 归一：布尔、非数值、非有限浮点视为无
有效信封，拒绝接管；有限数值保留普通比较（未过期拒绝、已过期放行）；超大
整数不转 float、留在比较路径，避免溢出。

验证：新增 `tests/unit_tests/core/foundation/store/kv/test_db_based_kv_store.py`
（12 个用例），覆盖标量/数组载荷接管不抛异常、六类非法 expiry 全部返回
`False` 且断言原值未被覆盖、未过期拒绝/过期接管/新键加锁的正常路径不变。
关联 issue：#2666。
