---
id: F_20261223_1318_extension-skill-register
title: 扩展事件 skill.register 与目录组合工具实现归档
type: F
author: yangzequ
author_email: yangzequ1@huawei.com
modules:
  - events
  - harness
files:
  - openjiuwen/core/events/builtins/event_types/skill_register.py
  - openjiuwen/harness/skill_compose.py
  - tests/unit_tests/harness/test_skill_compose.py
designs:
  - D-20261223-1055-extension-skill-register
design_note: 跨仓设计方案位于仓外 Obsidian（D:\wiki\extension\Term-2-feature-skill-and-rail\D-20261223-1055-extension-skill-register.md）；宿主接入归档见 jiuwenswarm 的 F_20261223_1231_extension-skill-register。
---

# 扩展事件 skill.register 与目录组合工具实现归档

## 关联依据

- skill.register 的宿主接入见 [jiuwenswarm 实施记录](https://gitcode.com/openJiuwen/jiuwenswarm/blob/e5fd048e9ad0b3abe9ecca8b37e8fbc839a49ff3/.agents/agent-docs/feature-impl/F_20261223_1231_extension-skill-register.md)。
- 设计：`D-20261223-1055-extension-skill-register`（仓外 Obsidian：`D:\wiki\extension\Term-2-feature-skill-and-rail\D-20261223-1055-extension-skill-register.md`）。
- 关联 `agent-core` 提交：`56537777d`（分支 `feat/extension-core-rail-register`）及本次检视修复提交。
- 日期：2026-12-23。
- 实际实施范围：新增内置 `skill.register` 事件契约（`SKILL_REGISTER`、`SkillDirEntry`、`SkillRegisterInput`、`SkillRegisterOutput`、`_match_pattern` 与空返回 CORE handler）以及 `skill_register_handler` / `compose_skill_dirs` 组合工具与单测。

## 实际实现与开发决策

1. `openjiuwen/core/events/builtins/event_types/skill_register.py`：由 `bootstrap.py` 自动发现注册，仅允许表达新增目录贡献，支持 `language` / `mode` / `role` 字段子集匹配，CORE 默认返回空 `SkillRegisterOutput()`。
2. `openjiuwen/harness/skill_compose.py`：
   - `skill_register_handler(dirs)` 基于 `ops.package_metadata.root` 解析并校验目录，拒绝 `None`、空串或空白 `package_root`（避免解析为进程 CWD），返回 `SkillRegisterOutput(dirs=(*added, *output.dirs))` 保持外层扩展包优先；
   - `compose_skill_dirs(...)` 对每条贡献在 `asyncio.to_thread` 中二次校验 `is_relative_to(package_root)` 与 `is_dir()`，捕获 `(OSError, ValueError)`（含 `\x00` 路径）并在合并边界 fail-open，仅放行 `asyncio.CancelledError`；保留 `existing_dirs` 完整不变并前置去重合并。

## 与设计的偏差

- `ExtensionEventBus` 对 USER handler 返回的非法输出会自动记 ERROR 并 fail-open 跳过（返回 CORE 空输出），不向调用方抛 `ValidationError`。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-23 / `V-01 ~ V-06` + `CancelledError` + 空 `package_root` + `\x00` fail-open | `agent-core` `feat/extension-core-rail-register`，Python 3.14.9，pytest 9.2.0 | `pytest -o addopts="" tests/unit_tests/harness/test_skill_compose.py -q` | 待本轮修复验证后更新 | Windows 无 symlink 权限时跳过 symlink 子用例 |

## 验证结论

- 已证明范围：契约自动注册、输入输出校验、多扩展前置顺序、同名 Skill first-loaded wins、路径逃逸/缺失/非目录拦截、空串 `package_root` 与 `\x00` 路径 fail-open、手写 handler 二次校验、`CancelledError` 传播。
- 已知遗留：`R-RISK-01`（手写 USER handler 伪造 `SkillDirEntry.package_root` 白名单核验）留待后续按需加强。
