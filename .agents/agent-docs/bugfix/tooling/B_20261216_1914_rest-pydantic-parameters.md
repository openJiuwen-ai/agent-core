---
id: B_20261216_1914_rest-pydantic-parameters
title: RestfulApiCard忽略Pydantic模型中的参数位置
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules: [tooling]
files:
  - openjiuwen/core/foundation/tool/service_api/restful_api.py
  - tests/unit_tests/core/foundation/tool/test_restfulapi.py
designs: []
design_note: 恢复RestfulApiCard已有的模型类输入支持，保留原有路径校验和请求参数校验。
---

# RestfulApiCard忽略Pydantic模型中的参数位置

## 现象与根因

[Issue #2814](https://atomgit.com/openJiuwen/agent-core/issues/2814)中，传入模型生成的JSON Schema字典可以创建带路径参数的工具卡片。传入同一个Pydantic模型类时，卡片初始化报182100。即使URL没有占位符，按位置查询参数也会得到空列表。

卡片的路径校验和参数分组都将模型类当成空字典。带占位符的URL在创建卡片时就会失败，请求阶段的参数映射器没有机会处理字段。

## 修复与验证

两个入口共用同一个读取函数。字典直接使用，模型类通过`model_json_schema()`读取字段、别名和必填信息。卡片保留模型类，实际请求仍由原模型校验。只标为query的同名字段依旧不能填充路径占位符。

在Windows 11、CPython 3.11.14、Pydantic 2.12.5和develop的db5528fb上复现。新增的路径别名和查询参数用例修复前失败，错误位置的拒绝用例修复前后均通过。运行`python -m pytest -o addopts="" -q -rs tests/unit_tests/core/foundation/tool tests/unit_tests/core/common/utils/test_schema_utils.py tests/unit_tests/core/component/test_tool_comp.py`，325项通过，1项按已有标记跳过。

另用`RestfulApi.invoke`访问本机aiohttp服务。传入字典和模型类时，服务端均收到`/items/7?page=2`，查询参数使用默认值。未执行全仓系统测试或外部服务联调。
