---
id: B_20261224_1710_prompt-dotted-placeholder
title: 点号占位符经 PromptAssembler/PromptTemplate.format 渲染抛 FrameworkError 修复
type: B
author: fww111
author_email: 255940790@qq.com
modules:
  - openjiuwen/core/foundation/prompt
files:
  - openjiuwen/core/foundation/prompt/assemble/assembler.py
  - tests/unit_tests/core/foundation/prompt/test_template_assemble.py
designs: []
design_note: 对既有 PromptAssembler 渲染数据流的小范围实现缺陷修复，对齐 TextableVariable 既有语义，未形成独立设计文档。
---

# 点号占位符经 PromptAssembler/PromptTemplate.format 渲染抛 FrameworkError 修复

## 现象与根因

现象：模板中的点号占位符（如 `{{user.name}}`）直接用 `TextableVariable` 渲染正常，但经 `PromptAssembler.prompt_assemble()` 或 `PromptTemplate.format()` 渲染时抛 `FrameworkError`：`[180000] prompt assembler_variable initialization failed, reason: error parsing the placeholder 'user.name'`。参考 issue：https://atomgit.com/openJiuwen/agent-core/issues/2933

根因（实际代码分叉点，与 issue 描述一致但更精确）：

1. `PromptAssembler._get_variables_with_verify`（assembler.py）按模板的 `input_keys`（点号占位符只取前段，`{{user.name}}` 得到 `user`）为每个缺失 key 补造占位变量 `TextableVariable("{{user}}")`。
2. `prompt_assemble(user={"name": "Alice"})` → `_update` 时该占位变量把 dict 值 `str()` 成字符串 `"{'name': 'Alice'}"`（`TextableVariable.update` 对非标量值的既有转换行为）。
3. `PromptAssembler._format` 用 `{var.name: var.value}` 作为模板 formatter 的输入，模板按 `user.name` 逐级取值时拿到的是这个**已展平的字符串**，第二级 `getattr(str, "name")` 失败，包装为 `FrameworkError` 抛出。

即：`TextableVariable` 本身（`input_keys` 取点号前段、`update` 按点号逐级从 dict/对象取值）语义正确；分叉点在 `_format` 用占位变量渲染后的字符串值替代了原始结构化输入。直接使用 `TextableVariable` 时 `update()` 拿到原始 dict，故正常。

## 修复与边界

修复（openjiuwen/core/foundation/prompt/assemble/assembler.py）：

- `prompt_assemble` 将调用方传入的原始 kwargs 透传给 `_format(raw_inputs=...)`（缺失 key 的占位符填充值不透传）。
- 新增 `_dotted_input_keys()`：从模板 formatter 的 `placeholders` 中收集被点号占位符引用的顶层 key（如 `{{user.name}}` → `user`）。
- `_format` 构造模板渲染输入时，仅对这些点号顶层 key 用原始输入值覆盖变量渲染后的字符串值，保证 `{{user.name}}` 与直接使用 `TextableVariable` 一样从原始 dict/对象逐级取值。

边界（行为保持不变的部分）：

- 无点号的普通占位符 `{{name}}`：渲染数据源不变（仍用变量 value），行为零变化。
- 点号顶层 key 未提供时的部分填充（如 `format({"other": "x"})` 缺 `user`）：仍按原行为抛错，本次不扩大到缺失值容错。
- 构造时显式传入 `Variable` 对象的路径不受影响：其 value 仍参与无点号占位符的渲染。

## 验证

最小复现（修复前）：

```
[direct]     Hello Alice                                  # 直接 TextableVariable 正常
[format]    FAILED: FrameworkError - [180000] ... placeholder `user.name`
[assembler] FAILED: FrameworkError - [180000] ... placeholder `user.name`
```

修复后同脚本：

```
[direct]     Hello Alice
[format]     Hello Alice
[assembler]  Hello Alice
```

回归测试（仓库根目录）：

```
$ PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe -m pytest tests/unit_tests/core/foundation/prompt/ -p no:cacheprovider
======================== 46 passed, 1 warning in 1.84s ========================
```

新增用例（tests/unit_tests/core/foundation/prompt/test_template_assemble.py）：`test_dotted_placeholder_template_format`（字符串模板 / 多级点号 / 消息列表模板）、`test_dotted_placeholder_prompt_assemble`（Assembler 直用 / 同 key 混用普通与点号占位符）、`test_plain_placeholder_not_regressed`（普通占位符完整与部分填充、显式 Variable 路径）。

格式检查：`uv tool run ruff format --diff <改动两文件>`，新增/修改行均未被标记（文件中原有代码的既有风格差异未顺手改动）。
