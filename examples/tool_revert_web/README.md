# 工具撤销测试页

一个 DeepAgent 在你指定的目录里干活。每轮结束后，右侧按轮列出每次工具调用改了什么、怎么撤销；
勾选后看撤销单，确认才执行。模型自己调用 `revert_operations` 请求撤销时，页面弹出撤销单等你同意。
参见[设计方案](../../.agents/agent-docs/designs/active/D-20261129-1937-tool-undo/design.md)和 [SDK 契约](../../.agents/agent-docs/specs/harness/S_20_tool-undo.md)。

```bash
.venv/bin/python examples/tool_revert_web/app.py --workspace ~/revert-demo
# 打开 http://127.0.0.1:8765，在「模型设置」里填厂商、API 地址、模型名和 key
```

保存模型时先用一句短消息试调一次，失败就在设置框里显示原因。key 只留在服务进程的内存里：不写文件，
页面也拿不回来；只换模型名时 key 可以留空，换了厂商或地址就要重填，旧 key 不会发给新地址。
已有对话时换模型会开新会话，旧会话的撤销记录保留。

也可以启动时给模型：`--llm-config path/to/llm.yaml`（`endpoints: [{provider, api_base, api_key, models: [...]}]`），
或环境变量 `OPENJIUWEN_API_BASE`、`OPENJIUWEN_API_KEY`、`OPENJIUWEN_MODEL`。
撤销记录默认存在 `~/.openjiuwen/revert-demo`（`--storage` 可改）。

**注意**：智能体的 shell 不设命令白名单，可以在工作区里执行任何命令。请用一个可以随便改的目录。

可以分三轮试一次文件撤销：

1. 发送「帮我建个 hello.txt，里面写 hello」。
2. 发送「把内容改成 world」，再单独发送「再把 world 改成 world!!」。
3. 在编辑器里把内容改成 draft。勾选第 2 轮的修改，确认单会连带第 3 轮，并标出要覆盖的 hello.txt。确认后内容回到 hello。下一轮询问「你刚才改的文件现在是什么内容」，模型会收到人工撤销的说明。

要试环境恢复，可以让模型在一个原本没有 `.venv` 的项目里创建环境，再单独一轮往里面安装 requests。只撤安装那一轮会按包恢复。选择创建环境的操作会连带后续安装，并删除本次创建的整个环境。让模型「帮我撤销刚才的安装」也会先弹出确认框。
