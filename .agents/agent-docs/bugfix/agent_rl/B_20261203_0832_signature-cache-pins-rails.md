---
id: B_20261203_0832_signature-cache-pins-rails
title: 回调签名缓存以 bound method 为 key，钉住 rail 导致长跑 OOM
type: B
author: TronZhang
author_email: zhangzhaochuang@huawei.com
date: 2026-12-03
designs: []
design_note: 迁移期定位到的宿主内存泄漏，与 verl 版本无关，随离线 RL 迁移一并修复。
modules:
  - openjiuwen/core/runner/callback
files:
  - openjiuwen/core/runner/callback/framework.py
  - openjiuwen/core/runner/callback/decorator.py
  - tests/unit_tests/core/runner/callback/test_signature_cache_no_retention.py
---

## 现象

**缺陷本身存在于基线代码**（`914ea370d` 的 `framework._get_signature` 即以传入
callable 作为 `lru_cache` 的 key），与 verl 版本无关。

该缺陷位于共享回调层，**不是离线 RL 专属**：只要把短生命周期对象的 bound method
交给回调框架，其 owner 就会被缓存持有。用纯回调层复现（不含 RL、不含 verl）：
300 个一次性 handler，各带 1 MiB 负载，走 `_narrow_call` 与 `_sig_param_info`，
GC 后基线仍保留 **301 MB**，修复后为 **1 MB**（RSS 37→339 MB vs 38→39 MB）。

真正造成"无界增长"的是**按次创建 handler** 的调用模式：本仓目前只有离线 RL 如此
（每次 rollout 新建一个 `RLRail`，`offline/runtime/collector.py:54`）；在线 RL 的
rail 在 runner 构造时创建一次（`online/backends/rl/rail.py:81`），不会持续新增。

长跑表现（数据来源：迁移前一轮长跑的观测记录，**本次未复现**）：离线 RL 跑到
`ray::OfflineTaskRunner.start_trainer` 单进程 RSS 单调上升，最终触发 ray 的节点
OOM 策略批量杀 worker、训练终止；同期 `rails_alive` 每步 +128，6 步内从 40 涨到
776。

本次改动没有重跑 79 步以上的长跑去复现该峰值，改为在单元层证明引用不再被持有
（见「回归证据」），并在 23 步整跑中确认 RSS 非单调。

## 根因

`framework._get_signature` 与 `decorator._sig_param_info` 都用
`@lru_cache(maxsize=4096)` 缓存签名，但 cache key 是**传入的 callable 本身**。

RL 每次 rollout 都会注册一个新的 `RLRail`，它暴露的
`before_invoke` / `after_invoke` 等是 bound method。以 bound method 作 key 时，
`__self__`（即 rail 实例）被缓存强引用；4096 的容量只让 entry 缓慢轮换，每条
仍钉住一个 rail，并沿 `EvolutionRail._active_captures`、`_scope_windows` 等闭包
引用链锁住 rail / agent / processor 的整个对象图。

## 修复

把"取 key"与"取签名"拆开，缓存只保存 instance-free 的 key：

- `framework.py`：新增 `_signature_cache_key(func) -> (key, drop_first)`，bound
  method 取 `__func__`，可调用实例取 `type(func).__call__`；缓存函数改名
  `_signature_from_source`；`_get_signature` 在命中后按需去掉首个参数（`self`）。
- `decorator.py`：同构地新增 `_sig_cache_key`，原函数改名
  `_sig_param_info_cached`，`_sig_param_info` 作为薄封装保留原有
  `(param_names, has_var_keyword, has_session)` 语义（`param_names` 仍在首个
  `*args` 处截断）。

两个文件各自保留私有实现：`_narrow_call` 与 `_bind_args_no_duplicate` 的导出面
和缓存语义互不依赖，抽公共模块会改变导出面。

## 回归证据

`tests/unit_tests/core/runner/callback/test_signature_cache_no_retention.py`：

1. `_narrow_call` 对 32 个临时 holder 的 bound method 调用后 `gc.collect()`，
   弱引用全部 dead；
2. `_sig_param_info` 同上；
3. bound method 的签名解析结果不含 `self`，且 `has_session` 正确。

在基线 `914ea370d` 的工作区上运行同一文件：**2 failed / 1 passed**
（两个保留性断言均为 `assert 32 == 0`，即 32 个 holder 全部存活）；修复后
**3 passed**。这三个用例是本缺陷的直接回归门禁。

端到端（本次实测）：8 卡整跑 23 步，trainer RSS 在 2.11-2.34 GB 间上下波动而非
单调增长，`OOM kill` 计数为 0。

未覆盖：长跑（79 步以上）下的峰值与 `rails_alive` 曲线未在本轮重测；该部分沿用
迁移前的观测记录。
