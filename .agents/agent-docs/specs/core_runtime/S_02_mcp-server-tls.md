---
id: S_02_mcp-server-tls
title: 远程 MCP 服务端证书校验
type: S
author: kdgmpw
author_email: lishuqi4@huawei.com
modules:
  - openjiuwen/core/foundation/tool/mcp
  - openjiuwen/core/runner/resources_manager
files:
  - openjiuwen/core/foundation/tool/mcp/base.py
  - openjiuwen/core/foundation/tool/mcp/tls.py
  - openjiuwen/core/foundation/tool/mcp/client/mcp_client.py
  - openjiuwen/core/foundation/tool/mcp/client/streamable_http_client.py
  - openjiuwen/core/runner/resources_manager/tool_manager.py
---

# 远程 MCP 服务端证书校验

SSE 和 Streamable HTTP 使用 McpServerConfig.params 决定单向 TLS 校验策略。
调用方使用 resolve_mcp_tls_verify(config) 获取可传给 HTTPX 的 verify 参数。

| 按顺序匹配 | 生效策略 |
|---|---|
| server_tls_verify 为布尔 False | 关闭该服务的证书校验，客户端无法确认服务端身份 |
| use_system_truststore 为布尔 True | 使用系统信任库，保留主机名和证书链校验，初始化失败时报告错误 |
| 其他 | 保留 SDK 和 HTTPX 默认行为 |

连接和重连遵循相同策略。若同一 server_id 已注册，切换生效策略必须先移除旧注册。
系统信任库仅作用于所选客户端，不修改全局 SSL 配置。容器内的调用方需确保系统已信任企业根 CA。
