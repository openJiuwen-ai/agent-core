---
id: B_20261212_1248_optional-otlp-exporter
title: 基础安装释放工作流会话时导入可选OTLP导出器
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules: [observability]
files:
  - openjiuwen/extensions/observability/otlp_codec.py
  - tests/unit_tests/extensions/observability/test_import_boundary.py
designs: []
design_note: 修复可选依赖的加载时机，沿用现有编码格式和接口。
---

# 基础安装释放工作流会话时导入可选OTLP导出器

## 现象与根因

[问题#2686](https://atomgit.com/openJiuwen/agent-core/issues/2686)报告了基础安装导入Harness失败。在Windows和Python 3.12.12上，安装openjiuwen 0.1.22且未选择observability扩展，普通工作流经交互恢复已返回COMPLETED，随后Runner.release仍抛出ModuleNotFoundError，缺少opentelemetry.exporter。

释放会话时检查团队运行时会导入轨迹处理器。处理器从otlp_codec读取ADDRESSED_ATTRIBUTE_KEYS，模块级导入连带加载了OTLP编码器。单纯读取属性键就要求安装导出器，违反了观测扩展的依赖边界。

## 修复与验证

两个编码入口共用内部函数，在实际编码时加载编码器和protobuf JSON转换器。保留标识符十六进制转换、可读值展开与序列引用各自的处理顺序。基础依赖和公开符号保持原状。

以develop的32920868为基线，新增子进程用例在禁用导出器时复现导入失败。修复后导入边界、内容寻址、序列引用和文件导出四个测试文件共46项通过。另在仅安装0.1.22基础依赖的环境以候选源码运行交互恢复及会话释放，进程正常退出。在有编码依赖的环境核对可读和序列引用两种OTLP JSON均可解析。未连接外部采集服务。
