---
id: B_20261224_1848_inference-affinity-kv-cache-mode
title: InferenceAffinity 默认配置归一化崩溃修复
type: B
author: fww111
author_email: 255940790@qq.com
modules:
  - core/foundation/llm/utils
  - core/foundation/llm/schema
files:
  - openjiuwen/core/foundation/llm/utils/endpoint_profiles.py
  - tests/unit_tests/core/foundation/llm/test_model_client_profile_routing.py
designs: []
design_note: 别名表改用 schema 既有合法值，未改动公开校验契约，无独立设计。
---

# InferenceAffinity 默认配置归一化崩溃修复

## 触发条件与根因

不传 `extensions` 构造 `client_provider="InferenceAffinity"` 的模型客户端配置时，`normalize_model_client_config` 必然抛 `ValidationError`。根因是 `openjiuwen/core/foundation/llm/utils/endpoint_profiles.py` 的 `LEGACY_PROVIDER_ALIASES` 别名表给 InferenceAffinity 注入默认扩展 `extensions.kv_cache.mode="release"`，而 `openjiuwen/core/foundation/llm/schema/config.py` 中 `KVCacheExtensionConfig.mode` 是 `Literal["none", "affinity"]`，`"release"` 不在允许值内。默认路径（最常见的不带扩展配置的构造方式）无法完成配置归一化，模型客户端创建失败。

## 修复边界

将别名表中 InferenceAffinity 的注入值改为 schema 既有合法值 `"none"`。语义等价：代码中唯一消费该字段的位置按 `mode == "affinity"` 判断是否支持 KV cache 亲和，`"release"` 从未被任何逻辑读取；InferenceAffinity 作为亲和 provider 家族中的非亲和（普通推理）形态，`"none"` 正是 schema 表达该语义的方式。不选择把 `"release"` 加入 Literal——它没有独立语义也没有消费者；也不选择放宽校验——公开 schema 的 `Literal` 契约保持不变。AscendAffinity 的 `"affinity"` 注入与显式传入合法扩展时的深合并行为均不改动。

根因 issue：https://atomgit.com/openJiuwen/agent-core/issues/2929

## 回归证据

- 新增 `test_inference_affinity_provider_normalizes_without_extensions`：不传 extensions 时归一化成功，`kv_cache.mode` 归一到合法值 `"none"`，协议/端点档案/legacy 提供方元数据正确。
- 新增 `test_inference_affinity_alias_keeps_explicit_kv_extension`：显式传入 `extensions={"kv_cache": {"mode": "affinity"}}` 时不被默认值覆盖，深合并行为不回归。
- 修复前最小复现：`ValidationError: extensions.kv_cache.mode Input should be 'none' or 'affinity' [type=literal_error, input_value='release']`；修复后同一脚本输出 `OK: normalization succeeded, kv_cache.mode = none`。
- `tests/unit_tests/core/foundation/llm/` 目录回归 1691 例（含相关路由/推理/Responses 测试 117 例全过）；既有 5 个失败经对照确认为与本改动无关的存量失败。
- `uv tool run ruff check` 与 `ruff format --diff` 对两个改动文件全部通过（存量导入排序与格式问题一并修复）。
