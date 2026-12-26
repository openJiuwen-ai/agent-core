---
id: F_20261226_2110_mcp-system-truststore
title: MCP 客户端按服务使用系统信任库
type: F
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
designs: []
design_note: 按已确认的 AgentOS 单向 TLS 方案扩展既有 MCP 服务端校验。
---

# MCP 客户端按服务使用系统信任库

## 实现与决策

在 [按服务校验证书](F_20261204_1654_mcp-server-tls.md) 的基础上扩展[远程 MCP TLS 契约](../specs/core_runtime/S_02_mcp-server-tls.md)。
Core 仅解析调用方传入的选项。默认路径保留 SDK 工厂，系统信任路径按客户端创建 truststore.SSLContext，不额外加载 certifi。
连接缓存比较生效策略，避免复用不同信任来源的连接。

## 验证与后续接入

Windows、Python 3.11、MCP 1.30.0 和 truststore 0.10.5 下通过 6 个定向用例。
本机临时 HTTPS 服务分别验证 SSE 和 Streamable HTTP 两种 SDK 接口。探测拒绝未受信任的证书，
向测试上下文加载临时 CA 后连接、列举、调用、重连和再次调用成功。未修改系统信任库。
JiuwenSwarm releases/0.2.10 后续需在 AgentOS 入口传入选项并复用解析方法探活，部署环境的 CA 自动发现待验证。
