# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Per-server HTTPS verification for MCP clients and connection probes."""

import ssl

from openjiuwen.core.foundation.tool.mcp.base import McpServerConfig


def resolve_mcp_tls_verify(config: McpServerConfig) -> bool | ssl.SSLContext:
    """Return the HTTPX verify argument without changing process-wide TLS defaults."""
    if not config.use_system_truststore:
        return config.server_tls_verify

    import truststore

    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
