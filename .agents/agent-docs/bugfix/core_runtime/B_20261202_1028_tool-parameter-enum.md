---
id: B_20261202_1028_tool-parameter-enum
title: 工具参数在类型转换后仍须满足已声明的枚举
type: B
author: wangjianyu
author_email: wangjianyuweg@gmail.com
modules:
  - openjiuwen/core/common
files:
  - openjiuwen/core/common/utils/schema_utils.py
  - tests/unit_tests/core/common/utils/test_schema_utils.py
  - tests/unit_tests/core/foundation/tool/test_local_function_enum.py
designs: []
design_note: 修复字典型工具参数已声明的枚举校验契约。
---

# 工具参数在类型转换后仍须满足已声明的枚举

## 现场与根因

下游为一个会话挂载多个 Skill，将可选名称写入工具卡的 `capability.enum`。在
`openjiuwen==0.1.20` 的开发验证中，`LocalFunction.invoke()` 将集合外的名称
传给了记录参数的回调。在上游 `develop@57ee9380` 上，独立的颜色示例声明
`red`、`green`，回调却收到 `blue`。该实验的副作用只有一次内存记录。
同一入口拒绝了缺失必填参数的请求。

`validate_with_schema` 捕获原始 JSON Schema 校验异常后，允许动态 Pydantic
模型执行类型转换和默认值填充。普通 `str` 或 `int` 字段上的 `enum` 元数据
可以描述枚举，无法约束字段取值。整数枚举 `[1, 2]` 收到字符串 `"3"` 时，
第一次错误还可能是 `type`，仅检查首次错误会漏掉转换后的越界值。

## 修复与回归

字典输入在启用校验时，以实际格式化的值复核原 schema 报告的枚举错误，再交给调用方。
复核使用序列化别名，纳入显式默认值，保留 schema 可能约束的额外输入。
Pydantic 为缺省可选字段产生的隐式空值不作为调用者提交的字段。
类型转换、Python 二进制参数和框架已有的可空类型继续使用原有约定。

入口回归覆盖普通调用、首次拉取流式结果以及装饰器从 `Literal` 生成的工具卡。
非法字符串和转换后的非法整数均在回调前抛出框架 `ValidationError`，
合法的 `"1"` 仍以整数 `1` 进入回调。共享层用例另覆盖别名、显式默认值、
嵌套枚举、额外属性、JSON 对布尔值与数值的区分，以及显式跳过校验。
原始字符串与整数输入的逐项观察及运行环境见 [上游 issue](https://github.com/openJiuwen-ai/agent-core/issues/3209)。

## 复核补充

Pydantic v2 将单值 `Literal` 导出为 `const`，Core 的顶层 `@tool` 参数则可生成单元素 `enum`。
两种形式均按 schema 指定的草案复核格式化后的值。字典字段模型在往返转换时保留 `const` 元数据。

字段可省略与字段可取空值是两项独立约定。普通 `enum: [red, green]` 的字段可以省略时，
显式传入的 `null` 仍须满足它的取值约束。Core 从 Python 可空注解生成的 `nullable: true`
允许空值；必填的可空字段仍须提供键。该规则也适用于数组中的可空枚举项。

当回退成功且调用方要求格式化时，工具接收深拷贝输入的格式化结果，避免工具修改调用方的可变对象。
纯校验无需复制。入参验证失败使用 `189001`，合法入参无法复制时使用格式化错误 `189002`。
