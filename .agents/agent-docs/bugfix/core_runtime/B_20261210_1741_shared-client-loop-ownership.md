---
id: B_20261210_1741_shared-client-loop-ownership
title: 多个事件循环共用 LLM 连接配置时的连接池回收
type: B
author: wangjianyu
author_email: wangjianyuweg@gmail.com
modules:
  - core/foundation/llm
files:
  - openjiuwen/core/foundation/llm/utils/shared_client_lifecycle.py
  - openjiuwen/core/foundation/llm/model_clients/openai_model_client.py
  - openjiuwen/core/foundation/llm/model_clients/anthropic_model_client.py
  - tests/unit_tests/core/foundation/llm/test_shared_client_event_loops.py
designs: []
design_note: 修复 OpenAI 和 Anthropic 共享异步客户端的生命周期。
---

# 多个事件循环共用 LLM 连接配置时的连接池回收

## 复现与根因

在 #2984 的提交 `7268bb01f` 上，用两个线程各运行一个事件循环 A、B，通过同一个 `Model` 调用本地 HTTP/1.1 keep-alive 服务。两个循环使用相同连接配置，按 A、A、B、B、A、B 发起请求，A 执行 `shutdown_asyncgens()` 后 B 再请求一次。OpenAI 和 Anthropic 各完成 7 次请求，各创建 4 个 SDK 客户端、使用 4 条 TCP 连接。两个循环都执行 `shutdown_asyncgens()` 后，每个 provider 都只关闭了最后一个客户端。

缓存为每份连接配置只保留一个客户端，切换到另一活跃循环时就会覆盖前一个循环的条目，导致前一个客户端从清理范围中消失。若 A 已筛出待清理的键，B 在 A 删除该键前写入新客户端，A 还可能取出并关闭 B 的客户端。用同一基线控制这个执行顺序，两个 provider 都观察到 B 的客户端在 A 上被关闭。

直接 `loop.close()` 还会绕过异步生成器的清理。全局弱键字典把清理生成器作为值强引用，生成器的闭包又持有作为键的 loop。调用方释放 loop 并执行垃圾回收后，旧 loop 仍然存活。

## 修复与验证

每个事件循环持有自己的连接配置缓存与清理钩子，进程级索引只保留弱引用。正常退出会在所属循环内关闭该循环的客户端。显式按配置或全量关闭会从缓存移除匹配项，再交由各自的循环关闭。暂停的循环在恢复执行后处理关闭请求。直接调用 `loop.close()` 时，缓存不会阻止旧循环被垃圾回收。需要有序关闭 HTTP 连接时，调用方应在关闭循环前等待客户端清理或执行 `shutdown_asyncgens()`。

在 Python 3.11 上，`test_shared_client_event_loops.py` 通过两种 provider 覆盖活动循环之间的连接复用、直接关闭和正常退出后的回收、按配置或全量关闭、已暂停循环的清理，以及同步创建客户端后认领或显式关闭。基线 `7268bb01f` 上 14 项失败，2 项既有兼容行为通过。本次修复后 16 项均通过。

相同的本地 HTTP/1.1 验证中，OpenAI 和 Anthropic 各完成 7 次请求，每种 provider 均使用 2 个 SDK 客户端和 2 条 TCP 连接。A 退出后 B 继续复用原连接。两个客户端各在所属线程关闭一次。
