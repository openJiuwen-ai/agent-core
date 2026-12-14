---
id: B_20261214_1712_preserve-form-scalars
title: RestfulApi丢弃表单中的False和数值零
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules: [tooling]
files:
  - openjiuwen/core/foundation/tool/service_api/api_param_mapper.py
  - tests/unit_tests/core/foundation/tool/test_api_param_mapper.py
designs: []
design_note: 按已有表单参数映射规则保留布尔值和数值，不改变处理器接口。
---

# RestfulApi丢弃表单中的False和数值零

## 现象与根因

[Issue #2760](https://atomgit.com/openJiuwen/agent-core/issues/2760)中，调用方通过POST表单设置`enabled=False`和`retries=0`。两个必填字段都通过校验，服务端却收到空JSON对象。若另传`note="paused"`，服务端只收到`note`。

`APIParamMapper.map`用真值判断是否添加表单字段，导致False、0和0.0在分派给表单处理器之前丢失。没有其他表单字段时，`RestfulApi._async_request`按普通POST发送JSON。仅调整默认表单处理器无法恢复已丢失的字段。

## 修复与验证

映射阶段保留布尔值和数值，沿用原有的处理器选择、字符串转换和空值过滤规则。自定义处理器现在也能收到这些值。如果希望省略可选字段，调用方应省略该参数。

Windows 11、CPython 3.11.14、aiohttp 3.14.5下，在develop的82ff036c上复现。回归测试检查三个字段的值、类型及自定义处理器标识。更新到b8c600b9并应用修复后，运行`python -m pytest -o addopts="" -q -rs tests/unit_tests/core/foundation/tool tests/unit_tests/core/common/utils/test_schema_utils.py tests/unit_tests/core/component/test_tool_comp.py`，323项通过，1项按原标记跳过。

用`RestfulApi.invoke`向本机aiohttp服务发送请求，确认服务端收到`enabled=False&retries=0`，与文本字段混合提交时三个字段均可读。未验证外部服务或全仓系统测试。
