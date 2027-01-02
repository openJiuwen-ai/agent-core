---
id: F_20261223_2119_extension-rail-register
title: 扩展事件 rail.register 契约与 DeepAgent 装配拦截实现归档
type: F
author: yangzequ
author_email: yangzequ1@huawei.com
modules:
  - events
  - harness
files:
  - openjiuwen/core/events/builtins/event_types/rail_register.py
  - openjiuwen/harness/deep_agent.py
  - openjiuwen/harness/factory.py
  - openjiuwen/harness/schema/config.py
  - openjiuwen/harness/schema/deep_agent_spec.py
  - tests/unit_tests/core/events/test_rail_register.py
designs:
  - D-20261222-1956-extension-rail-register
design_note: 跨仓设计方案位于仓外 Obsidian（D:\wiki\extension\Term-2-feature-skill-and-rail\D-20261222-1956-extension-rail-register.md）；宿主接入归档见 jiuwenswarm 的 F_20261223_2119_extension-rail-register。
---

# 扩展事件 rail.register 契约与 DeepAgent 装配拦截实现归档

## 关联依据

- rail.register 的宿主接入见 [jiuwenswarm 实施记录](https://gitcode.com/openJiuwen/jiuwenswarm/blob/e5fd048e9ad0b3abe9ecca8b37e8fbc839a49ff3/.agents/agent-docs/feature-impl/F_20261223_2119_extension-rail-register.md)。
- 设计：`D-20261222-1956-extension-rail-register`（仓外 Obsidian：`D:\wiki\extension\Term-2-feature-skill-and-rail\D-20261222-1956-extension-rail-register.md`）。
- 分支：`feat/extension-core-rail-v2`（基于 `origin/develop` `86cec350a`）。
- 日期：2026-12-23。
- 实际实施范围：新增内置 `rail.register` 事件契约与 `validate_rail_entries` 校验，扩展 `DeepAgentConfig` / `DeepAgentSpec` / `factory.py` 元信息透传，在 `DeepAgent` 实现 `_apply_rail_registration_event()`、INV-06 新增扩展 Rail 初始化故障隔离与 INV-07 同批幂等 `apply_pending_rails_for_reload()` 入口。

## 实际实现与开发决策

1. **`openjiuwen/core/events/builtins/event_types/rail_register.py`**：由 `bootstrap.py` 自动发现注册；采用 `frozen=True, slots=True` 定义 `RailEntry`、`RailRegisterInput`、`RailRegisterOutput`、`RailRegisterTriggerContext`；Matcher 支持 `phase`、`profile`、`mode`、`role` 字段子集匹配；`validate_rail_entries(original, candidate)` 统一校验 `INV-01`（`protected=True` 身份/顺序/标记/名称类型不变）与 `INV-02`（合法 `AgentRail` 且 `id(rail)` 唯一），失败回退 `original`。
2. **契约透传**：`DeepAgentConfig`、`DeepAgentSpec`、`resolve_deep_agent_parts` 与 `create_deep_agent` 新增 `rail_registration_mode`（默认 `"legacy"`）与 `rail_registration_meta`；`DeepAgentSpec._resolve_with_context()` 在 `extension_bus is None` 时自动降级 `"legacy"`，并在 `role` 为空时由 `BuildContext.role` 补齐。
3. **`DeepAgent` 拦截与隔离**：
   - 在 `_ensure_initialized()` 清理 `_stale_rails` 后、按 priority 排序执行 `init_rail()` 前触发 `_apply_rail_registration_event()`，并对返回结果做二次 `validate_rail_entries()` 防短路绕过；
   - **INV-06**：对 `rail.register` 新增的非 `original` Rail 逐条捕获非取消异常，记录错误日志后经 `_cleanup_failed_extension_rail()` 执行 best-effort `unregister_rail()` / `uninit()` 清理并继续初始化后续宿主 Rail；
   - **INV-07**：新增 `apply_pending_rails_for_reload()` 供 `work` 热重载显式触发 `phase="reload"` 并立即初始化新增扩展 Rail，宿主待重装 Rail 保留在 `_pending_rails`，同批 `_rail_registration_applied` 防止后续 `ensure_initialized()` 重复触发；`configure()` 重置 `_rail_registration_applied = False`。
4. **R-RISK-03 修复（protected Rail 原地篡改防护）**：
   - `build_rail_entries(..., protected=True)` 自动记录 `capture_rail_state(rail)` 不可变快照（覆盖 `name` / `priority` / `__dict__` / `__slots__`，类型敏感比较 `bool` vs `int`、`nan`、`tuple`/`list`/`dict`/`frozenset`/`set` 及运行时对象身份）；`validate_rail_entries(original, candidate)` 校验快照差异并拒绝原地改写、新增、删除属性及容器变更；
   - `DeepAgent._apply_rail_registration_event()` 在事件派发前用 `wrap_protected_rail_entries()` 将 `protected` Rail 包装为 `_ReadOnlyRailProxy`（阻断直接 `__setattr__`/`__delattr__` 并保持 `isinstance(proxy, AgentRail)` 为 `True`），通过 `RailRegisterTriggerContext.protected_proxy_map` 在 CORE 与 `DeepAgent` 侧还原真实实例；
   - 同时保留 `capture_rail_backup()` 浅备份，在代理被外部引用绕过且校验拒绝（或触发异常/取消）时经 `restore_rail_backup()` 恢复宿主受保护 Rail 原值。

## 与设计的偏差

- 事件输入字段按 `agent-core` 真实 `ExtensionEventBus` 契约使用 `event.event_input`、`event_next`、`ops.trigger_context` 与 `bus.trigger(event, trigger_context=...)`（设计稿草案中的 `event.value` / `next_handler` 为占位写法）。
- `validate_rail_entries` 使用 `AgentRail`（`DeepAgentRail` 的基类）校验实例类型，兼容普通 `AgentRail` 与 `DeepAgentRail`。
- `DeepAgent.apply_pending_rails_for_reload()` 在 `work` 热重载时仅立即初始化并移出本次新增扩展 Rail，宿主既有待重装 Rail 留在 `_pending_rails` 以保持原有热重载生命周期语义。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-23 / `V-01 ~ V-06`、`V-13`、`V-14`、Matcher、配置校验、R-RISK-03 + 事件总线回归 | `agent-core` `feat/extension-core-rail-v2`，Python 3.14.9，pytest 9.2.0 | `pytest tests/unit_tests/core/events/test_rail_register.py tests/unit_tests/core/events/test_event_bus_registration.py tests/unit_tests/core/events/test_event_bus_execution.py -v --no-cov --basetemp=<scratch>` | `55 passed in 7.21s` | 最小探针返回 `ok=False`, `field='attr:priority'` |

## 验证结论

- 已证明范围：`rail.register` 自动注册、多扩展串联、`protected` 完整性防删改/替换/乱序/降级、非法输入与重复实例拒绝、USER Handler 异常 fail-open、短路二次兜底、新增扩展 Rail `init()` 异常隔离与 best-effort 清理、`apply_pending_rails_for_reload()` 后 `ensure_initialized()` 单次幂等触发、Matcher 过滤及事件总线回归。
- 已知遗留：真实 `work` `_PersistentAgentEventLoop` / `code` 线程池跨事件循环下带主 loop 对象的自定义 USER Handler 行为尚未做端到端联调；极深层嵌套自定义对象（超过快照深度 4）仅校验对象身份。
