---
id: S_01_taxonomy-build-budget
title: 分类索引构建预算
type: S
author: lin-xiaoyu
author_email: xiaoyu.lin.work@outlook.com
modules: [openjiuwen/symphony]
files: [openjiuwen/symphony/tree_engine.py, openjiuwen/symphony/discovery/skillfs.py]
---

# 分类索引构建预算

`runtime.retrieval.status()["build_supported"]` 表示宿主是否可按候选预算启动构建。检索关闭时返回假。检索开启时，对构树清单中的技能及可用专家按行估算候选元数据 token，两类同名记录各占一行。记录标识使用能力自身 ID，描述归一化空白，换行计入总长度。总量达到配置预算即返回真。

读取状态不调用模型或发布产物。直接调用 Core 的 `retrieval.build()` 仍可构建显式请求的集合。会话的技能可见性、提示快照和固定版本由检索会话独立维护。
