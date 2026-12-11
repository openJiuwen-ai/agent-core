---
id: B_20261211_1126_extension-hot-load-cancel-rollback
title: 插件热加载取消后回滚已绑定资源
type: B
author: liangfuqi
author_email: liangfuqi1@h-partners.com
modules:
- openjiuwen/harness
files:
- openjiuwen/harness/extension_binder.py
- tests/unit_tests/harness/test_extension_binder_cancellation.py
designs: []
design_note: 对现有 S_13 绑定/撤销契约内失败语义的小范围修复，未建立独立 D 文档。
---

# 插件热加载取消后回滚已绑定资源

## 现象与影响

AgentOS 现场（`jiuwenswarm` 0.2.10 + ADX 0.1.0rc20）上，某会话在插件加载阶段被用户中断后，
此后每条消息都失败，前端只看到一行：

```
[123026] deepagent load plugin error, reason: Tool already bound: document_exporter
```

会话无法自行恢复，必须重建 agent。同一插件包（现场为 `content-creation`，含
`document_exporter`、`citation_formatter` 两个 tool）在首次加载成功时不报错，只有“加载被
中断、随后再次加载”这一条路径会触发。

## 根因

`openjiuwen/harness/extension_binder.py` 的 `apply_extension_hot` 按 tools → mcps → rails →
prompt_sections → skills → subagents 顺序绑定，失败时通过 `except Exception:` 调
`unapply_extension_hot` 逆序回滚。但 `asyncio.CancelledError` 自 Python 3.8 起继承
`BaseException`，不进该分支，于是：

1. tools 阶段已把 `document_exporter` 等卡片加入 `ability_manager` 与 `deep_config.tools`；
2. 加载进入 skills 阶段，`_bind_skill` 的 `await target.reload_skills()` 需要数秒；
3. 用户中断，`chat.send` 任务被取消，取消点落在该 await 上，已绑 tool 不回滚；
4. `DeepAgent._apply_extension_parts` 因异常未执行 `self._load_records[...] = record`，
   这次加载在账本里没有记录，事后也无法 `unload_extension` 反解；
5. 下一条消息在同一 DeepAgent 上重新加载同一插件，`_bind_tool` 的重复检查
   （`ability_manager.get(card.name) is not None`）直接抛 `Tool already bound`；
6. 该异常被 `DeepAgent.load_plugin` 包成 `StatusCode.DEEPAGENT_LOAD_PLUGIN_ERROR`
   （123026），再被上层转成 `chat.error` 呈现给用户。

同文件的 `_bind_mcp`（已注册 MCP server / 已打 tag）和 `_bind_skill` 的 `reload_skills()`
保护（`SkillUseRail.skills_dir` / `enabled_skills` 已被改写）也写成 `except Exception:`，
取消时同样留下半完成状态。绑定阶段的取消在语义上等价于失败，三处都该走已有的回滚逻辑。

## 修复决策与边界

`extension_binder.py` 三处 `except Exception:` 改为
`except (Exception, asyncio.CancelledError):`，并补 `import asyncio`、
`apply_extension_hot` docstring 说明取消语义：

- `apply_extension_hot`：取消时 `unapply_extension_hot(agent, refs)` 逆序撤销本次调用已绑
  的全部 ref，再 re-raise；
- `_bind_mcp`：取消时 `_unbind(agent, ref)` 撤销本次调用自建的 server/tag；
- `_bind_skill`：`reload_skills()` 被取消时恢复 `skills_dir` / `enabled_skills`、
  清除技能缓存，再 re-raise。

这些回滚路径只做同步簿记或卸载本次调用自己创建的资源，在已取消状态下执行是安全的。
`CancelledError` 不会被吞掉，仍继续向上传播，因此调用方看到的仍然是取消而不是 123026。

不改变绑定顺序、`ResourceRef` 结构、`LoadRecord` 账本和成功路径行为；不引入后台回滚任务或
全局加载锁；不处理取消之外的其他失败路径。

## 遗留

以下为代码检视提出、本次明确未处理的边界：

- 取消分支里的 `unapply_extension_hot` 未做 `asyncio.shield`。若回滚过程中的挂起点
  （`reload_skills()` / `remove_mcp_server` / `unregister_rail`）再收到一次取消（连续点中断、
  外层 `asyncio.timeout` / `TaskGroup.__aexit__` 批量清理），逆序循环会中途退出，最先绑定的
  tool ref 恰好最后处理，`Tool already bound` 仍可能在重复取消场景下复现。
  同仓库 `openjiuwen/core/single_agent/ability_manager.py:1411-1419` 已对同类清理使用 shield，
  后续可按同样方式处理。
- 回滚自身抛错会顶替 `CancelledError`，用户中断仍可能被包成 123026 并留下部分回滚。
- `_ensure_subagent_rail_ready` 里的 `await agent.register_rail(rail)` 无取消保护，新建的
  `SubagentRail` 也不在回滚清单里；是否真的存在挂起点未核实，未修改。
- 新用例覆盖了 tool 阶段泄漏和 skill rail 状态恢复，未覆盖 `_bind_mcp` 被取消的分支。

## 回归证据

新增 `tests/unit_tests/harness/test_extension_binder_cancellation.py`：

- `test_cancel_during_skill_phase_unbinds_bound_tools`：把 `_bind_skill` 换成挂起协程，在
  skill 阶段取消后断言 `ability_manager.get("document_exporter") is None` 且
  `deep_config.tools is None`；
- `test_cancel_during_skill_binding_restores_skill_rail`：`reload_skills()` 挂起时取消，
  断言 `skills_dir` / `enabled_skills` 回到调用前的值。

本机 python 3.11 + `uv sync --group test --no-dev --extra observability` 环境：

```bash
pytest tests/unit_tests/harness/test_extension_binder_cancellation.py \
       tests/unit_tests/harness/test_deep_agent.py \
       tests/unit_tests/harness/test_deep_agent_expert_role.py \
       tests/unit_tests/harness/test_extension_loader_bom.py \
       tests/unit_tests/rsi/auto_harness/test_runtime_extension_loader.py \
       -o addopts='' -q -p no:cacheprovider --no-cov
```

- `develop`（`d93e7268a`）：**110 passed**。
- `v0.1.22.agent_os`（从 `6ecff9853` cherry-pick 同一 commit）：新用例 **2 passed**，
  相邻用例 **93 passed**。
- 把 `extension_binder.py` 还原为目标分支原版后，新用例 **2 failed**，确认回归覆盖有效。

AgentOS 现场隔离复现（真实 `content-creation` 包、真实 `apply_extension_hot`）：在 skill
阶段取消后，原版代码的 `ability_manager` 仍留有 `['citation_formatter',
'document_exporter']`，打补丁后为 `[]`。该现场验证使用临时补丁完成，验证后已回滚，
未在生产实例上长期保留改动。

## 契约同步与适用范围

失败语义当前由 `specs/harness/S_13_resources-packages.md` 第 4、5 条界定
（“失败时回滚本批已绑 ref”“已存在则抛，整批失败”）；本次将“取消”纳入“失败”，
不改变该契约的其余部分。同源改动已在 `develop`（!4362）与 `v0.1.22.agent_os`（!4375）
两条分支提交，缺陷单 #2687。
