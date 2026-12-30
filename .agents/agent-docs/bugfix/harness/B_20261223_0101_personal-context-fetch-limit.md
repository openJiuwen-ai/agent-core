---
id: B_20261223_0101_personal-context-fetch-limit
title: PersonalContext 无法区分服务数超限和其他配置错误
type: B
author: Rio Yu
author_email: 52408936+rioyu123@users.noreply.github.com
modules:
  - openjiuwen/harness/personal_context
files:
  - openjiuwen/harness/personal_context/config.py
  - tests/unit_tests/harness/personal_context/test_config.py
designs: []
design_note: 沿用现有服务数上限与配置错误类型，修复诊断信息丢失。
---

# PersonalContext 服务数超限的错误诊断

[问题 #2127](https://github.com/openJiuwen-ai/agent-core/issues/2127) 中，同一来源超过 20 条服务时，
`validate_semantics` 能识别超限，但 `from_dict` 将其与其他配置错误统一成了“配置无效”。
宿主无法告诉用户该精简哪一组配置。

只识别顶层的单个 `fetch_service_limit` 错误。首次超限时才统计该来源总条数，避免把 23 条误报成 21 条。
原始校验异常可能带有输入数据，因而保留异常链隔离，仅传递诊断所需的字段。
具体字段见 [S_17](../../specs/harness/S_17_personal-context.md)。

在 Windows、Python 3.12 下，通过 `test_config.py` 复现修改前缺少超限原因的情况。
回归覆盖单来源 21 条、23 条 GitHub 服务混入另一来源、两个来源各 20 条、重复 ID 及错误序列化。
此次未修改宿主的启动或降级策略。
