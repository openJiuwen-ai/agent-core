---
id: F_20261204_1654_mcp-server-tls
title: MCP 传输按服务校验证书
type: F
author: hemxzp
author_email: asxMgz8pPVaRV2gu.hemxzp@noreply.gitcode.com
modules:
  - openjiuwen/core/foundation/tool/mcp
files:
  - openjiuwen/core/foundation/tool/mcp/client/mcp_client.py
designs: []
design_note: 按公仓 issue 7795 确认的范围直接实施。
path_date: '2026-12-04'
path_topic: mcp-server-tls
path_date_note: 原稿 .agents/agent-docs/features/F_20261204_1654_mcp-server-tls.md 的原日期；固定
  Git 来源见 migration_revision / migration_blob。
path_time: '16:54'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261204_1654_mcp-server-tls.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: f562a91e35795bdf0eb0ec63384ff27344a0dfc3
  migration_sha256: c5cf68b6826c49378adc795e5de43e723ec5d1c14bb332502b90209afdbff387
- migration_source: .agents/agent-docs/features/F_20261204_1654_mcp-server-tls.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: f562a91e35795bdf0eb0ec63384ff27344a0dfc3
  migration_sha256: c5cf68b6826c49378adc795e5de43e723ec5d1c14bb332502b90209afdbff387
migration_source: .agents/agent-docs/features/F_20261204_1654_mcp-server-tls.md
migration_revision: 517d3dffb1a7368ed02e4a32b9d00109243743d0
migration_blob: f562a91e35795bdf0eb0ec63384ff27344a0dfc3
migration_sha256: c5cf68b6826c49378adc795e5de43e723ec5d1c14bb332502b90209afdbff387
---

# MCP 传输按服务校验证书

企业内网部分 MCP 服务使用私有 CA。管理员需要按服务配置 TLS 校验，默认开启。需求及验收范围见 [JiuwenSwarm #7795](https://gitcode.com/openJiuwen/jiuwenswarm/issues/7795)。

SSE、Streamable HTTP 默认使用 SDK 的证书校验。只有 `McpServerConfig.params["server_tls_verify"]` 为布尔 `False` 时，才给该客户端传入独立的 HTTPX 工厂。新 SDK 的 Streamable HTTP 接口直接接收 HTTP 客户端。重连复用相同策略。相同 `server_id` 的重复注册若改变校验策略，会返回配置错误，避免复用旧连接。

在 OpenShift AgentServer 容器的独立进程中，使用临时私有 CA 签发有效和过期证书，以真实 SSE、Streamable HTTP 验证探活、注册、列举、工具调用、重连以及恢复校验。将 CA 加入测试进程信任库后，有效证书可在默认设置下连接，过期证书仍会被拒绝。
