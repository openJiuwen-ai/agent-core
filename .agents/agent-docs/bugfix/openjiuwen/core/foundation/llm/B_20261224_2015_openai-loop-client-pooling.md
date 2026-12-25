---
id: B_20261224_2015_openai-loop-client-pooling
title: OpenAI 异步客户端跨事件循环复用
type: B
author: yangzequ
author_email: yangzequ1@huawei.com
modules:
  - openjiuwen/core/foundation/llm
files:
  - openjiuwen/core/foundation/llm/model_clients/openai_model_client.py
  - openjiuwen/core/foundation/llm/utils/responses_transport.py
  - openjiuwen/core/foundation/llm/utils/shared_loop_clients.py
  - tests/unit_tests/core/foundation/llm/test_openai_client_pooling.py
  - tests/unit_tests/core/foundation/llm/test_model_stream_close.py
designs: []
design_note: 修复既有异步 HTTP 连接生命周期与事件循环归属问题，沿用 Responses 的连接身份和循环隔离设计，无独立设计文档。
---

# OpenAI 异步客户端跨事件循环复用

## 现象与根因

[JiuwenSwarm #8959](https://gitcode.com/openJiuwen/jiuwenswarm/issues/8959) 报告企业版多轮文本请求中读取模型响应头时出现 asyncio Event 跨事件循环异常，框架随后进行重试。PR [#10690](https://gitcode.com/openJiuwen/jiuwenswarm/pull/10690) 将 DeepAgent 初始化移入独立持久事件循环，图片能力缓存为空时异步探测会在该循环建立 HTTP 长连接。正文使用 AgentServer 主循环，OpenAIModelClient 原来的进程级连接身份缓存未区分两个循环，导致正文可能复用探测的连接。

## 修复决策

- Chat 与 Responses 共用 SharedLoopClients，以连接身份及事件循环共同决定客户端归属。同一循环继续共享客户端和 HTTP 连接池，单请求客户端的开关及超时规则保持原有行为。
- 连接配置变化时按原有连接身份淘汰所有循环中的对应客户端，关闭工作交给拥有连接的循环。淘汰记录保留到关闭完成，并在等待本地关闭之前派发所有循环的关闭任务，防止调用取消时遗漏远端循环。
- 循环退出时先保护已安排的连接关闭任务，再取消其他后台任务，最后通过 aclose_current_loop 排空该循环仍持有或正在淘汰的客户端。JiuwenSwarm 的 _PersistentAgentEventLoop 接入这一生命周期接口。
- 选择循环隔离而非回退 #10690 或关闭连接池，以保持冷启动事件循环响应性及同循环复用。

## 回归证据

基线为 core develop 517d3dffb 和 JiuwenSwarm develop 31d13681d0。Windows Python 3.12.12，JiuwenSwarm 专用虚拟环境通过本地源路径加载本次 core worktree。

- 修复前 Core 用例断言两个循环获得不同客户端时失败，实际两者为同一对象。
- 修复前 JiuwenSwarm 用例使用真实初始化 worker、后台图片能力探测和 HTTP/1.1 200 mock，首次文本流式请求在 httpcore _receive_response_headers 出现 Event is bound to a different event loop，随后 APIConnectionError。没有人为注入网络异常。
- 修复后连续三次流式请求均返回 PONG，单次调用无额外模型请求。主循环与探测循环的 TCP 连接隔离，同循环的两次完整非流式请求复用同一端口，流式请求共享同一 SDK 客户端。
- 补充红灯验证了 worker 退出时未关闭自身客户端、退出时取消尚未完成的淘汰关闭，以及淘汰调用取消时遗漏其他循环。修复后均通过。
- 最终 Core 定向用例 214 passed（OpenAI pooling、Responses pooling、流提前关闭、OpenAI 模型、请求编码和 Affinity gateway），JiuwenSwarm 定向用例 30 passed（跨循环、模型编译及 DeepAdapter rail 构建和初始化）。红绿测试输出保留在本地 JiuwenSwarm worktree 的 .venv 下。
- 未进行真实企业版 K8s Pod 或外部真实模型验证。

## 企业版 release 回合验证

在 `release/v0.1.0_enterprise` 的 `7ee8d6ac` 上移植 [agent-core #4792](https://gitcode.com/openJiuwen/agent-core/pull/4792)。保留 release 的请求参数和超时处理，未引入 develop 专有的超时测试。

- macOS、Python 3.11.15，使用 release 的初始化事件循环类和本地 HTTP/1.1 模型服务。移植前图片探测与首次正文请求共用同一条连接，复现跨事件循环异常。移植后两者连接隔离，三次流式回复均为 PONG，未发生额外请求，同循环的两次非流式请求复用了连接。
- 使用 [JiuwenSwarm #13274](https://gitcode.com/openJiuwen/jiuwenswarm/pull/13274) 的初始化事件循环类另行验证了线程退出只关闭所属客户端，以及等待正在淘汰的连接关闭。未启动完整 JiuwenSwarm 服务。
- `python -m pytest -o addopts='' -q -rs tests/unit_tests/core/foundation/llm tests/unit_tests/symphony/retrieval/build/tree/test_native_model_loop.py tests/unit_tests/harness/test_image_modality_probe.py tests/unit_tests/core/common/clients/test_llm_client.py` 通过 1418 项，跳过 3 项需真实 DashScope 凭据的集成用例。未使用企业集群或真实模型。

## 维护约束

异步连接只在建立它的事件循环上复用和关闭。宿主独立事件循环退出前应保留连接关闭任务并调用循环级清理接口，不能全局清除其他循环的缓存。跨循环配置淘汰与异步关闭必须保留相同连接身份的选择性清理语义。
