---
id: F_20261201_2008_shell-sandbox-validator-hook
title: 本地 shell 沙箱宿主校验器扩展点
type: F
author: CharlesWang2030
author_email: 93426525@qq.com
modules: [core/sys_operation]
files:
  - openjiuwen/core/sys_operation/local/shell_operation.py
  - tests/unit_tests/core/sys_operation/local/test_shell_operation.py
  - tests/unit_tests/harness/security/test_posix_shell_paths.py
designs: []
design_note: 无独立 D；解决宿主必须继承 ShellOperation 才能补充沙箱校验、而子类会让 BashTool 本地路径分析失效的问题，属于现有沙箱契约上的加法式扩展。关联 GitCode issue #2464 / PR #4081。
---

# 本地 shell 沙箱宿主校验器扩展点

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-01 |
| 范围 | `ShellOperation` 本地 shell 沙箱 |
| 关联 | GitCode `openJiuwen/agent-core` issue #2464、PR #4081 |
| 测试 | `tests/unit_tests/core/sys_operation/local/test_shell_operation.py`、`tests/unit_tests/harness/security/test_posix_shell_paths.py` |

## 背景

`restrict_to_sandbox=True` 时，内置校验只覆盖调用方传入的 `cwd` 和命令中的绝对路径字面量。宿主需要补充相对路径、命令内 `cd`、`%VAR%`/`$env:` 等校验，此前只能继承 `ShellOperation` 并覆盖 `_check_shell_sandbox`。

继承方案会破坏 SDK 自己的路径分析：`BashTool.analyze_local_paths()` 只在 `operation.__class__ is ShellOperation` 时继续分析，子类直接返回 `None`。依赖该结果的调用方拿不到路径证据，只能退回按参数推测。SDK 单测 `test_posix_shell_paths.py` 也明确固定了“自定义子类返回 None”的行为。

## 扩展点契约

`ShellOperation.register_sandbox_validator(validator, *, key=None)` 注册校验器，`unregister_sandbox_validator(validator=None, *, key=None)` 反注册。

校验器签名：

```python
(command: str,
 resolved_cwd: Path,
 resolved_sandbox_roots: tuple[Path, ...],
 environment: Mapping[str, str]) -> str | None
```

- 在内置 cwd/绝对路径校验之后执行，只在 `restrict_to_sandbox` 生效时运行。
- 返回非空字符串拒绝，`None` 放行；抛异常、返回协程或返回非字符串结果一律拒绝（fail-closed）。
- `environment` 是最终传给子进程的环境，包含 execution scope、per-call 覆盖；`execute_cmd` 和 `execute_cmd_stream` 还包含 TUI 缓解变量与 Windows `LANG` 调整，后台执行维持原行为。传给校验器的是只读视图，校验器不能改写子进程环境。
- `resolved_cwd` 与沙箱根使用同一套 resolve 语义，避免符号链接/junction 路径在校验器和内置检查之间结论不一致。

## 注册与判重

注册表是模块级元组，进程内共享，由 `threading.Lock` 保护读改写；不挂在 `ShellOperation` 类上，因此通过子类调用不会生成子类副本，也不会遮蔽基类注册。

- 不带 `key`：按 `is` 或 `==` 判重。绑定方法 `obj.method == obj.method` 成立，可幂等注册和反注册。
- 带 `key`：按 callable 相等或 key 判重。每次新建的 lambda、`functools.partial` 用固定 key 注册，也能反注册。
- 校验器按注册顺序执行，首个拒绝即停止。

## 与 analyze_local_paths 的关系

扩展点不改变 `ShellOperation` 的类身份。宿主注册校验器后，`BashTool.analyze_local_paths()` 仍按原生 `ShellOperation` 继续分析；子类仍然会被精确类检查拒绝。宿主迁移时直接删除子类，改为在 `ShellOperation` 上注册校验器。

## 验证

- `test_shell_operation.py`：72 passed。覆盖上下文传递、拒绝/放行、环境优先级、非沙箱跳过、内置校验优先、异常 fail-closed、绑定方法幂等、key 反注册、跨子类注册、resolved cwd、TUI 环境可见性、环境不可变、异步/非字符串返回值拒绝。
- `tests/unit_tests/core/sys_operation`：357 passed，3 skipped。
- `test_posix_shell_paths.py` 新增“注册校验器后 analyze_local_paths 仍返回完整分析”用例；文件沿用模块级 `skipif(os.name == "nt")`，Windows 本地跳过，CI Linux 执行。
- ruff 无新增告警。

## 边界与遗留

- 校验器是宿主代码，和宿主同信任域。扩展点保证校验器只能读环境、不能改写子进程环境，但不构成对恶意宿主的隔离。
- 静态校验仍只覆盖命令文本能推导出的路径；动态拼接、运行时变量求值不在范围内。
- 注册表是进程级，没有按 agent/session 隔离的校验器作用域；需要隔离时应注册一个读取上下文自行判断的校验器。
- 卸载校验器由宿主负责；进程退出时注册表随进程结束。
