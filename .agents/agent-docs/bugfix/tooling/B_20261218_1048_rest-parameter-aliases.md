---
id: B_20261218_1048_rest-parameter-aliases
title: RestfulApi按输入参数名查找序列化结果时丢失或交换字段值
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules: [tooling]
files:
  - openjiuwen/core/foundation/tool/service_api/restful_api.py
  - tests/unit_tests/core/foundation/tool/test_restfulapi.py
designs: []
design_note: 保持现有REST输入参数约定和模型校验，按输入Schema中的字段名分派已序列化的值。
---

# RestfulApi按输入参数名查找序列化结果时丢失或交换字段值

## 现象与根因

[卡片参数读取修复](B_20261216_1914_rest-pydantic-parameters.md)后，Pydantic模型类可以通过路径校验。[Issue #2840](https://atomgit.com/openJiuwen/agent-core/issues/2840)发生在请求阶段。普通`alias`可正常替换路径，只设置`validation_alias`或`serialization_alias`时，服务端却收到未替换的路径占位符。

`SchemaUtils.format_with_schema`以序列化名称输出字段，而`APIParamMapper`按输入Schema中的名称查值。名称不同时会漏掉参数。如果路径和查询字段的序列化名称刚好互换，两个值也会互换。

## 修复与验证

构造工具时记录不同的顶层字符串别名。分派参数前，从同一份格式化结果一次性还原输入字段名，避免逐个改名时覆盖另一个字段的值。保留原有模型校验、字段值和回调内容。字典输入及名称一致的模型不需要重映射。本次未扩展复合别名或自定义模型序列化器的处理。

在Windows 11、CPython 3.11.14、Pydantic 2.12.5和develop的dede827a上复现。5个调用级用例在修复前4项失败、1项通过，修复后均通过。覆盖普通别名、单独校验别名、单独序列化别名、两者不同以及路径与查询字段交叉命名。运行`python -m pytest -o addopts="" -q -rs tests/unit_tests/core/foundation/tool tests/unit_tests/core/common/utils/test_schema_utils.py tests/unit_tests/core/component/test_tool_comp.py`，333项通过，1项按已有标记跳过。

另用本机aiohttp服务读取实际路径，普通别名、单独校验别名和单独序列化别名三组请求修复后均收到`/items/7`。未运行全仓系统测试或外部服务联调。
