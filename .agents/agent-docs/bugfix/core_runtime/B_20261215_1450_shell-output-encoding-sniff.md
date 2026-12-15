---
id: B_20261215_1450_shell-output-encoding-sniff
title: shell 子进程输出按字节嗅探解码，替换固定编码
type: B
author: gunner_beat
author_email: gunner_heart@163.com
modules:
  - openjiuwen/core/sys_operation
files:
  - openjiuwen/core/sys_operation/local/utils.py
  - tests/unit_tests/core/sys_operation/local/test_shell_output_encoding.py
designs: []
design_note: 日常明确修复，未命中 jw-design 触发条件（无契约变化、单模块、无备选取舍），直接进入 jw-dev。
---

# shell 子进程输出编码嗅探修复记录

## 现象与影响

中文 Windows 环境（ANSI 代码页 cp936/GBK）下，agent 通过 shell 工具执行命令，子进程输出为 UTF-8 字节时展示为 GBK 语义乱码：`python -c "import sys; sys.stdout.buffer.write('中文输出'.encode('utf-8'))"` 在下游产品（jiuwenswarm 1101 线）的 agent 聊天里显示为「枈枈枈」形态的错位汉字。反向同样成立：一切固定编码在另一侧编码的输出上必然乱码，且随孙进程不同而方向不定。

受影响链路（openjiuwen 0.1.16.post2 与 0.1.19 逐行同款）：`ShellOperation.execute_cmd/execute_cmd_stream/execute_cmd_background` → `OperationUtils.create_handler` → `AsyncProcessHandler` 的三处固定解码点：

- `invoke()` 内 `_decode` 闭包（阻塞式全量输出）；
- `_reader()` 的 `codecs.getincrementaldecoder(self._encoding)`（流式增量解码）；
- `_drain_background_stderr()` 的 `retained.decode`（后台早期 stderr）。

下游工具层（jiuwenswarm `command_tools`）的同形态缺陷已有独立修复，但 agent 主用 shell 工具是 core 的 BashTool，不经该层，core 侧修复才能闭环。

## 关联设计与当前契约

无独立设计文档。`execute_cmd` 的 `encoding` 参数与 `options.encoding` 逃生口的契约不变：显式指定时该值从"唯一解码"变为"嗅探失败后的兜底解码"，本仓内无任何调用方显式指定（全链路走 `_detect_shell_encoding()` 默认值），行为变化仅发生在默认链路。

## 根因与修复决策

根因：管道字节流不携带编码元数据，输出编码取决于孙进程（node/Git Bash 工具链输出 UTF-8，cmd 内建命令输出 ANSI 代码页），捕获端以单一固定编码解码必然误判一半场景。

修复决策：捕获端字节嗅探——完整缓冲场景（invoke、background stderr）按「严格 UTF-8 → 配置的 fallback 编码 → replace」顺序解码；流式场景新增 `_SniffingIncrementalDecoder`，缓冲前导字节做严格 UTF-8 探测（尾部截断序列视为继续缓冲而非失败），锁定后委托标准增量解码器，保留跨 chunk 多字节重组能力（issue #1997 回归不回退）。

备选及拒绝：① 在各消费方（BashTool 等）修——解码单点在 core，逐点修属重复建设且遗漏沙箱外调用方；② 运行时 monkeypatch（下游仓补丁模式）——被下游团队否决，core 缺陷应在 core 正式修复；③ 环境变量强制 UTF-8（PYTHONUTF8 等）——只影响 python 子进程，cmd 内建命令与第三方 exe 不可控，且 GBK 输出场景反向乱码。

## 回归证据与适用范围

候选版本：`fix/shell-output-encoding-sniff`（基 origin/develop 68ffe5816），Windows 11 中文环境，`uv run pytest`。

- 新增 `tests/unit_tests/core/sys_operation/local/test_shell_output_encoding.py` 14 用例全绿：完整缓冲嗅探 5 项、流式嗅探解码器 4 项（含跨 chunk 截断重组与 EOF flush）、`_reader` 流式端到端 2 项、真子进程 `invoke` 端到端 2 项（UTF-8 输出与 GBK 输出双向）、`background` stderr 嗅探 1 项。
- 既有回归全绿：`test_stream_decode.py` 4 用例（issue #1997 多字节跨 chunk）、`test_background_process.py` 4 用例。
- 红证：stash 修复后以基线代码跑同一条 UTF-8 子进程命令，`invoke().stdout` 含 U+FFFD（固定 cp936 解 UTF-8 字节，与下游 agent 实测乱码同源）。
- PR 检视（atomgit-bot 自动审查，2026-12-15）确认流式嗅探解码器两项阻塞问题并已修复（追加提交 1d0bed89e）：①嗅探期扣留 ≤4096 字节使 `execute_cmd_stream` 对短 UTF-8 输出退化为批式（打掉 #1997 实时语义）——改为 ASCII 连续段立即下发（ASCII 字节在 UTF-8 与 ANSI 代码页中语义相同）+ 嗅探窗口缩至 1024 字节；②取消/超时分支不 flush 导致扣留文本静默丢弃——解码器提升至 `stream()` 作用域，三个错误分支在 ERROR 事件前 `final=True` flush（`GeneratorExit` 为消费者主动关闭保持丢弃）。补用例：ASCII 前缀即时下发、取消 flush 端到端（子进程需 `-u` 无缓冲，否则写入滞留子进程 stdio 缓冲、管道无数据可扣留——调试教训）；#1997 回归适配 `_reader` 新签名后 24/24 通过。
- 未验证范围：Linux/macOS 真实 shell 场景（单测逻辑跨平台等价，未跑真实环境）；嗅探对全合法 UTF-8 的 GBK 短流存在固有误判边界（与 UTF-8 结构嗅探的理论极限一致，与既有 jw 侧修复口径相同）。

## 防错模式与资料同步

复用性结论：**修复缺陷先核对真实触发链路**——下游复现装置曾直接调用 jw 侧函数并红绿闭合，但用户可见症状走的是 core BashTool 链路，修复点与触发点错位导致两条线"函数层修复、主链路未闭环"。下游 jiwenswarm 仓 2026-10 的 shell_proxy_env_patch 文档中已记载该链路事实，同类修复前应先沿调用链定位真实入口。

## 遗留与后续

- `execute_cmd` 显式传 `options.encoding` 的语义从"唯一解码"弱化为"兜底"，公共契约以 `create_handler`/`AsyncProcessHandler` docstring 更新为准；如需保留"强制指定编码"能力，后续可在显式传参时跳过嗅探（当前无调用方，未实现）。
- 下游 jiwenswarm（1101 线）升级依赖至含本修复的 core 版本后，agent 主链路乱码闭环；0806 线（0.1.16.post2）同款实现，升级后同步受益。
