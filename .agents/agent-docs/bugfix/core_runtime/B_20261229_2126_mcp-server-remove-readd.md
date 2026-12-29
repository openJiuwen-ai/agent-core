---
id: B_20261229_2126_mcp-server-remove-readd
title: MCP 服务注销期间重新注册导致新工具丢失
type: B
author: xry
author_email: hsueiichi@gmail.com
modules:
  - runner
files:
  - openjiuwen/core/runner/resources_manager/tool_manager.py
  - tests/unit_tests/core/runner/test_tool_manager_mcp_dedup.py
designs: []
design_note: 修复 ToolMgr 同一服务的注册与注销竞态，沿用既有接口和按服务 ID 加锁的方式。
---

# MCP 服务注销期间重新注册导致新工具丢失

## 现象与根因

[Issue #4638](https://github.com/openJiuwen-ai/agent-core/issues/4638) 报告旧工具占用 ID 导致注册失败。
在 develop 基线 `e94868363`，注册会直接替换工具。注销先移除服务资源，再等待客户端断开。
此时同 ID 的注册能成功返回工具卡，但旧注销的 `finally` 按复用的工具 ID 删除了新工具，
导致 `get_mcp_client` 返回新客户端而 `get_mcp_tool` 返回 `None`。

## 修复决策

注销与注册共用服务 ID 对应的锁，从移除资源一直持有到工具和名称索引清理完成。
仅在注册时清理旧工具仍会让旧注销误删新工具。全局锁会让慢连接阻塞无关服务。
断开失败时用日志器支持的 `warning` 记录异常，避免 `warn` 引发额外的 `AttributeError`。

## 回归证据与边界

Windows、Python 3.12.12，以模拟客户端和事件控制断开时机。修复前正常断开和异常断开两例均失败。
修复后 `test_readd_waits_for_same_server_removal` 覆盖正常、异常和取消三种结果，
验证同 ID 注册等待、同名不同 ID 可独立注册、取消向上传播、名称索引无重复且新工具可调用。
执行 `python -m pytest -q -o addopts="" tests/unit_tests/core/runner --ignore=tests/unit_tests/core/runner/test_spawn_agent.py`，
552 项通过，2 项跳过。未连接真实 MCP 服务。若断开长期挂起，同 ID 操作也会等待。
