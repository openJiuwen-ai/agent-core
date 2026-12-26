---
id: B_20261223_1458_kvc-terminal-evict
title: 复用进行中的会话驱逐并限制亲和管理请求的生成量
type: B
author: MengHan18
author_email: hanmeng22@huawei.com
modules:
  - openjiuwen/core/kv_cache
  - openjiuwen/core/foundation/llm
files:
  - openjiuwen/core/kv_cache/kv_cache_runtime.py
  - openjiuwen/core/foundation/llm/model_clients/openai_model_client.py
  - tests/unit_tests/core/kv_cache/test_kv_cache_runtime.py
  - tests/unit_tests/core/foundation/llm/test_openai_affinity_gateway.py
designs: []
design_note: 修正亲和管理已有的终态清理及输出边界，不增加公开接口。
---

# 复用进行中的会话驱逐并限制亲和管理请求的生成量

## 1. 现场与复现

两组实验中有三对相同的主会话驱逐请求，发送时间差约 86 至 581 毫秒，首条仍在途。管理响应还出现数百个输出 Token。代理日志能确认 HTTP 重复，无法还原每次的调用栈。

在 `30ee1a88d` 上用阻塞的模型替身分别验证两条路径。第一条取消正在等待驱逐的调用者，再次释放同一身份。第二条在已发出驱逐后调用 `close()`。两条路径都能造成重复调用。普通并发释放原本就能复用尚在执行的同类操作。

## 2. 原因与修改

1. 等待者取消会通过 `gather` 传递给正在执行的动作。远端可能已收到请求，本地却失去了可复用的任务。现在同一个 Runtime 对同一身份共享有超时预算的释放任务，等待者仍收到取消，清理结束后移除记录。不同模型控制域各自发送，后续重新绑定与失败后重新发起的清理不受影响。
2. `close()` 过去先取消动作，再按根会话发送驱逐。现在它复用同一控制域下的终态根驱逐，子会话的操作不能代替根会话清理。关闭仍受原有时限约束。
3. 会话管理原先移除了输出上限，范围管理还可能继承业务生成配置。OpenAI 兼容亲和客户端现在只对明确的管理操作指定 `max_tokens=1`，清理相冲突的上限参数。业务生成、随生成附带的编辑和压缩正文保留原有预算。操作结果仍由原有响应校验决定。

## 3. 回归与边界

Windows Python 3.11.15，使用仓库虚拟环境执行以下测试，共 113 项通过。

```text
python -m pytest -q tests/unit_tests/core/kv_cache tests/unit_tests/core/foundation/llm/test_openai_affinity_gateway.py tests/unit_tests/agent/react_agent/test_react_agent_kv_cache_affinity.py
```

补充回归用例 `test_close_cancels_inflight_child_evict_and_evicts_root_once`。仅注册子会话，待模型收到子会话驱逐请求后调用 `close()`。验证子任务被取消，随后根会话恰好驱逐一次，两个会话 ID 都为根 ID。Windows Python 3.13.5 复跑上述范围，114 项通过。

在 Linux 安装版用同一运行时的两个 Session 实例和模拟 SDK 复查取消、并发和关闭，分别观察到一次驱逐。另检查 5 类管理参数、普通生成与压缩正文。未做真实推理复测，不能由此推断缓存实际释放块数或时延改善。不同进程、不同 Runtime 或完成后的独立清理不共享结果。未引入时间窗口或永久成功记录。
