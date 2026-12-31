---
id: B_20261228_2227_schema-array-item-annotation
title: SchemaUtils 将数组元素类型传给 Field 引发 Pydantic 警告
type: B
author: freyalx
author_email: 229619024+freyalx@users.noreply.github.com
modules: [tooling]
files:
  - openjiuwen/core/common/utils/schema_utils.py
  - tests/unit_tests/core/common/utils/test_schema_utils.py
designs: []
design_note: 依照原有 JSON Schema 的 items 与长度约束修正模型构建。
---

# 数组元素类型的传递

在 develop 的 be1a18f、Python 3.12.16 和 Pydantic 2.13.4 中，将含整数数组的对象转换成模型，
会在构建 Field 时收到 PydanticDeprecatedSince20。把该警告作为错误运行新用例，修改前失败。
原实现将元素类型放入 Field 的 annotation 额外参数，模型实际登记的是未指定元素类型的 List。

对具有对象形式 items 的显式 array，沿用原类型映射，递归构建元素注解。
Field 仍负责长度约束。现在直接使用生成的模型也会校验元素，原本传入不符合声明的元素可能被拒绝。
未调整枚举、邮箱和 uniqueItems 等其他字段。

在上述环境运行两个 SchemaUtils 测试文件、foundation/tool 和 test_tool_comp.py，
368 项通过，1 项跳过。新用例核对生成模型的元素类型、有效值、无效元素、空列表和超长列表。
未运行全仓系统测试。
