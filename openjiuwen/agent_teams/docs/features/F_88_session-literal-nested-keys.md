# Session 值内部 dict key 按字面保存

## 元信息

| 项 | 值 |
|---|---|
| 类型 | feature |
| 日期 | 2026-12-23 |
| 范围 | `openjiuwen/core/session/utils.py`、`tests/unit_tests/core/session/test_session.py`、`tests/unit_tests/agent_teams/runtime/test_metadata.py`、`openjiuwen/agent_teams/docs/specs/S_04_session-and-recovery.md`、`openjiuwen/agent_teams/docs/specs/S_11_models-pool-and-allocation.md` |
| 关联 spec | `S_04_session-and-recovery.md`、`S_11_models-pool-and-allocation.md` |
| 关联 bug | E-1219-1138-cc0a 专家团激活 `persist_leader_config` 时 `TypeError: 'NoneType' object does not support item assignment` |

## 背景

`persist_leader_config` 把完整 `spec` / `context` dump 进 session。
`session.update_state` 经 `update_dict` 写入。更新字典的**顶层 key** 按
nested-path 解析，这是既有契约，`update_dict({"a.b.nums": ...})` 必须继续展开。

出错的是值内部：`expand_nested_structure` 和嵌套 dict merge 又把值里的每个
key 交给 `root_to_path`。带 `.` / `[` 的数据键会被拆成路径；当前缀撞上已有
非 dict 中间节点，或路径先写出 `None` 再赋值时，会在
`current[current_key] = ...` 抛 TypeError。单独出现的 `"glm-5.3"` 不崩溃，
但会被改写成 `{"glm-5": {"3": ...}}`，恢复 spec 时结构已坏。

F_16 和后续工具名 JSON 编码都是调用方绕开，底层一直没修。

## 决策

1. `expand_nested_structure` 按字面键递归保存 dict / list，不再对值内部 key
   调用 `root_to_path`。
2. 嵌套 dict merge 走 `merge_literal_dict`：字面键深合并，`None` 仍表示删除。
   不再对值内部 key 递归调用 `update_dict`。
3. 顶层 `update_dict` 的路径 key 语义保持不变。

只改展开、不改 merge 不够：第一次 `teams` 不存在时走展开，第二次
`write_team_namespace` 会 merge，字面键和被拆开的路径会并存。

## 拒绝的方案

1. **只给 `expand_nested_structure` 第 218 行加空判断**：能停这次 TypeError，
   单独的 `"glm-5.3"` 仍被改写。
2. **只改展开、不改 merge**：首次 persist 看起来正确，第二次 persist 把新值
   写进拆开的路径，旧字面键残留。
3. **只在 `persist_leader_config` 把 spec JSON 字符串化**：能绕开这次入口，
   其它 `update_state` 仍会踩同一缺陷。
4. **改掉顶层 `update_dict` 的路径语义**：会破坏 `a.b.nums` 这类既有更新契约。

## 验证

`pytest tests/unit_tests/core/session/test_session.py tests/unit_tests/agent_teams/runtime/test_metadata.py tests/unit_tests/agent_teams/models/test_allocator.py tests/unit_tests/harness/goal/test_goal_manager.py tests/unit_tests/core/session/checkpointer/test_step_delta.py tests/unit_tests/core/session/checkpointer/jsonl/test_jsonl_checkpointer_agent.py tests/unit_tests/core/context_engine/test_context_engine.py tests/unit_tests/harness/test_deep_agent_session_state.py`

结果：244 passed, 3 skipped。覆盖路径契约、首次写入与二次 merge 的字面键、
三类崩溃输入、`None` 删除字面键、`write_team_namespace` 连续两次写入。

## 已知遗留

- 旧 checkpoint 经 `set_state` 恢复，不会重新展开。历史上已被改写成嵌套结构
  的点号键，再次 persist 字面键时可能与旧嵌套键并存。
- jsonl / step checkpoint 在 state 含点号键时走已有 full-state 回退。
- VCS `apply_state` 仍按 `.` 拆路径，且没有 dotted-key 回退。
- `get_state("box.glm-5.3")` 仍按路径读取；字面键需要先取整桶再按 dict 读。
