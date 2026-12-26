# F_02 DeepAgent 扩展运行时

| 项 | 值 |
|---|---|
| 类型 | feature |
| 日期 | 2026-12-26 |
| 关联规约 | [Events S_01](../../../core/events/docs/specs/S_01_events-contract.md) |

invoke、stream、单轮运行与长驻交互按会话 ID 和 Agent 卡片 ID 绑定。嵌套持有者分别释放，同会话的不同成员独立解析。主动调用 agent.register 与 prompt.compose 进入实际子代理与提示词构建方法。

轮次起止在 DeepAgent，模型步骤在 ReAct，分区改写应用于最终系统消息。存在启动注册订阅时，指定 Core 搜索、抓取、图像、音频工具与默认子代理在异步初始化时处理。宿主自有提供者仍沿用原注册入口。

附件投影缓存比较事件订阅版本并随会话或附件清除。旧会话停用插件后下次渲染使用原文。验证入口为 test_deep_agent_extensions_v2.py 和 test_prompt_attachment_manager.py。
