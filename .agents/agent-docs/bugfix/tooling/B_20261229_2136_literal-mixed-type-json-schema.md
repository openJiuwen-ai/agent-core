---
id: B_20261229_2136_literal-mixed-type-json-schema
title: Literal混合类型参数按首值推断JSON类型导致合法输入被拒
type: B
author: 蒋先生
author_email: 1240991948@qq.com
modules: [tooling]
files:
  - openjiuwen/core/foundation/tool/utils/type_schema_extractor.py
  - tests/unit_tests/core/foundation/tool/test_literal_schema.py
designs: []
design_note: 无独立D；本次沿用同模块 get_enum_schema 对混合枚举值的既有约定。
---

# Literal混合类型参数按首值推断JSON类型导致合法输入被拒

## 现象与影响

[Issue #3051](https://gitcode.com/openJiuwen/agent-core/issues/3051)：通过 `@tool` 注册带混合类型字面量参数的函数时，声明顺序决定哪些合法值可用。

`Literal["auto", 1, 2]` 生成的参数 Schema 为 `{"type": "string", "enum": ["auto", 1, 2]}`，字符串 `"auto"` 可调用，整数 `1`、`2` 均报 `189001`；仅把注解改成 `Literal[1, 2, "auto"]` 后结果反转，整数可用而 `"auto"` 被拒。Schema 同时列出合法整数又要求输入为字符串，模型侧按该 Schema 生成的调用参数同样会命中失败路径。

影响范围为所有经 `@tool` 或 `CallableSchemaExtractor` 生成输入 Schema 的混合类型 `Literal` 参数，同类型字面量不受影响。

## 关联设计与当前契约

无独立 D。当前契约由 `openjiuwen/core/foundation/tool/utils/type_schema_extractor.py` 的提取器实现，以及同一模块 `CallableSchemaExtractor.get_enum_schema` 对混合枚举值的既有处理确定：值类型统一时给出单一 `type`，`int`/`float` 归一为 `number`，类型混合时省略 `type`、只保留 `enum` 限定合法值。

`LiteralSchemaExtractor` 与 `get_enum_schema` 是两条独立提取路径，本次只修复前者的类型推断，未改动后者的行为。

## 根因与修复决策

`LiteralSchemaExtractor.extract` 用 `type(args[0])` 为全部枚举值生成单一类型约束，混合声明时该类型只能覆盖首值。`SchemaUtils.validate_with_schema` 先做 jsonschema 校验，失败后再回退到由 Schema 生成的 pydantic 模型；该模型的字段类型取自 `type` 推出的 `str`，`enum` 作为 `Field` 扩展参数被 pydantic 忽略，因此整数被字符串类型直接拒绝，表现为与声明顺序强相关的失败。

修复为按全部字面量值推断类型：值类型唯一时保留 `type`（`Literal["text", "bytes"]` 仍是 `string`，既有卡片 Schema 不变）；`int` 与 `float` 组合归一为 `number`；类型混合时只输出 `enum`，不再附加会拒绝部分声明值的类型约束。同时补齐 `None` 到 `null` 的映射，原实现将无法识别的类型一律回落为 `string`，`Literal[None]` 生成的 Schema 必然拒绝自身声明值。

备选方案与取舍：输出 `type` 数组（如 `["string", "integer"]`）在 JSON Schema 语义下可行，但仓库已有混合枚举采用省略 `type` 的约定，且部分模型供应商对 `type` 数组支持不一致；用 `anyOf` 按类型分组 `const` 会扩大 Schema 体积，且不影响回退到 pydantic 的路径。因此选择与 `get_enum_schema` 一致的省略 `type` 方案。

## 回归证据与适用范围

候选为 `issue_3051` 分支（基于 `develop` 提交 `001947de1`），环境为 Windows 11、CPython 3.11.14、pydantic 2.14.4、jsonschema 4.26.0。

同一组字面量分别加载 `HEAD` 版与修复版 `LiteralSchemaExtractor`，用 `Draft202012Validator` 观察生成 Schema 对声明值的判定：

| 声明 | 修复前 | 修复后 |
| --- | --- | --- |
| `Literal["auto", 1, 2]` | `{"type": "string", "enum": ["auto", 1, 2]}`，`"auto"` 通过，`1`、`2` 拒绝 | `{"enum": ["auto", 1, 2]}`，三个值全部通过 |
| `Literal[1, 2, "auto"]` | `{"type": "integer", "enum": [1, 2, "auto"]}`，`1`、`2` 通过，`"auto"` 拒绝 | `{"enum": [1, 2, "auto"]}`，三个值全部通过 |
| `Literal[None]` | `{"type": "string", "enum": [null]}`，`None` 被拒 | `{"type": "null", "enum": [null]}`，`None` 通过 |

从公开装饰器入口观察 `ToolCard.input_params` 并调用 `invoke`：混合类型参数传入字符串与整数时均返回原值，整数不再被转成字符串，`"manual"`、`3`、缺省参数在 Schema 层被拒。

实际执行命令与结果（仓库根目录）：

```text
python -m pytest -o addopts="" -q tests/unit_tests/core/foundation/tool/test_literal_schema.py
11 passed

python -m pytest -o addopts="" -q tests/unit_tests/core/foundation/tool tests/unit_tests/core/common/utils/test_schema_utils.py
394 passed, 3 skipped, 11 subtests passed
```

未验证部分：测试运行在用户级 site-packages 手动补齐依赖的 Python 3.11 环境，不是仓库 `uv sync` 的锁定环境；未运行静态检查与格式化（仓库规则明确不运行），未运行全仓测试与系统测试。依赖或 pydantic 版本变化后需重跑上述两个命令。

## 防错模式与资料同步

同模块 `get_enum_schema` 已固化"混合类型不附加统一类型约束"的约定，本次未新增规范文档；回归用例与枚举用例放在同一测试目录，便于后续同类实现对照。

## 遗留与后续

`SchemaUtils.validate_with_schema` 的回退路径仍忽略 `enum`（见 #2467），jsonschema 判定失败后由 pydantic 接手时，枚举外的值可能通过校验。本次未改变该回退行为。
