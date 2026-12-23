---
id: B_20261223_1108_offline-trajectory-always-empty
title: Session 离线轨迹提取恒为空
type: B
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules: [agent-evolving, session]
files:
  - openjiuwen/core/session/tracer/span.py
  - openjiuwen/agent_evolving/trajectory/offline/extractor.py
  - openjiuwen/agent_evolving/trainer/trainer.py
  - tests/unit_tests/agent_evolving/trajectory/test_offline_session.py
designs: []
design_note: 恢复 Trainer.forward 返回可用轨迹的既有行为，无独立设计。
---

# Session 离线轨迹提取恒为空

## 现象与影响

`Trainer.forward` 从每个用例的 Session 提取轨迹，得到的 span 数恒为 0，依赖轨迹的优化器拿到空输入。
在 develop@87f9cf21 和 develop@b6db658b 上用真实 Session 调一次带追踪的工具即可复现：span 管理器中有 2 条记录，提取结果为 0。

## 根因与修复决策

两处原因叠加：

1. `TrajectoryExtractor` 调用 `SpanManager.get_all_spans`，该方法不存在，`getattr` 兜底返回空列表。
   原单测用带此方法的替身，未覆盖真实对象。
2. span 结束且事件发出后，`SpanManager.end_span` 会清空输入输出（控制会话内存占用）。只补方法会得到没有内容的 span。

修复：`SpanManager` 增加 `get_all_spans` 与按需开启的 `retain_payloads`；默认仍释放。`Trainer` 为自己创建的
Session 开启保留。从未收到事件的 Session 根 span 不进入轨迹。

未采用：全局停止释放（会退回长会话内存问题）；从 trace 流回收内容（需要消费流，改动大）。

## 回归证据与适用范围

Windows 11、CPython 3.11，以及 Linux 容器、CPython 3.12。`test_offline_session.py` 三项修复前失败、修复后通过。
另用本机假 OpenAI 服务跑 `ReActAgent` + `Trainer.forward`：修复前轨迹为空，修复后含工具 span。

## 遗留与后续

`ReActAgent` 自行发起的模型调用未经过 Session tracer，离线轨迹仍不含模型往返；本次不处理。
