---
id: F_20261126_1111_minimal-read-file
title: Minimal 复用 read_file 的分页与图片修复
type: F
author: MengHan18
author_email: hanmeng22@huawei.com
modules:
- openjiuwen/harness
files:
- openjiuwen/harness/tools/filesystem.py
- openjiuwen/harness/prompts/tools/filesystem.py
- openjiuwen/harness/schema/deep_agent_spec.py
designs: []
design_note: 依据跨仓 docs_design/F-极简模式开发/02_方案/01_JiuwenSwarm极简模式方案.md v2，未另分配仓内 D 编号。
path_date: '2026-11-26'
path_topic: minimal-read-file
path_date_note: 原稿 .agents/agent-docs/features/F_20261126_1111_minimal-read-file.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '11:11'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261126_1111_minimal-read-file.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: c7a1fa4bc191034c4f4273573a07e0bacfea6b18
  migration_sha256: 5eb41f258ef655f5817e1815ff273e48c01644eeaccc1f426ea078f356651528
- migration_source: .agents/agent-docs/features/F_20261126_1111_minimal-read-file.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: c7a1fa4bc191034c4f4273573a07e0bacfea6b18
  migration_sha256: 5eb41f258ef655f5817e1815ff273e48c01644eeaccc1f426ea078f356651528
migration_source: .agents/agent-docs/features/F_20261126_1111_minimal-read-file.md
migration_revision: 348ea4d2accf5d2122a728b02be9c56cd983904e
migration_blob: c7a1fa4bc191034c4f4273573a07e0bacfea6b18
migration_sha256: 5eb41f258ef655f5817e1815ff273e48c01644eeaccc1f426ea078f356651528
---

# Minimal 所需公共工具修复

日期：2026-11-26。依据为已确认的 JiuwenSwarm 极简模式 v2；本记录只描述 SDK 改动。

## 背景与决定

Minimal 直接复用 ReadFileTool，不新造分页工具。原工具从第二页重新编号，offset 说明写成从 1 开始，显式 limit 还会绕过选中正文的 256 KiB 检查。这些是公共工具问题，修复对所有调用方生效。

保留 offset=0 的 skip 语义和默认/最大 2000 行。正文显示原始行号，结果补充 start_line、end_line、next_offset 和继续读取提示；读取覆盖记录仍只统计真实正文，不计提示行。空行保留。超过选中正文上限返回工具错误，由模型缩小范围。

图片仍走现有解码、1536 长边缩放和 800/400 压缩链。以前“原始编码更小就保留原图”的优化会绕过尺寸与方向规范化；现在始终发送处理后编码。输入限制为 50 MiB、6400 万像素、单边 65535，解码失败或缺少 Pillow 不发送原始字节。透明图片压缩使用 WebP，避免 JPEG 丢失透明度。

DeepAgentSpec 增加 enable_model_anomaly_detection_rail，默认 True，透传已有工厂开关；宿主可显式关闭异常提醒 Rail，其他模式保持原默认。

## 未采用的做法

- 不改为 1-based offset，避免改变既有调用方。
- 不照搬 DSH 的默认 200 行或另加 Minimal 专属返回协议。
- 不在 SDK 添加产品模式、Skill 附件组装或 UI 路由。
- 不把 base64 字节估算解释成模型视觉 token 计量。

## 验证与限制

Windows、Python 3.13.5、Pillow 11.1.0；通过下游 jiuwenswarm/.venv，PYTHONPATH 指向三个候选仓库。

- test_filesystem_tools.py：read/write/edit/image 专项 100 通过。
- 与 test_deep_agent_cold_build.py、test_leaf_spec_build.py 合跑：114 通过、5 个 Grep 失败。以 HEAD 中原 filesystem.py 构建基线 GrepTool、同环境执行 6 项 Grep 用例，得到同样 5 失败、1 通过；本次未修改 Grep 实现。
- 新增开关用例后，test_deep_agent_cold_build.py 单独复验 7 项通过，覆盖默认启用及显式关闭。
- 最终三个 SDK 测试文件以 `-k 'not grep'` 合跑，115 项通过、6 项 Grep 用例取消选择；上述同条件基线单独保留。
- 下游本地 OpenAI-compatible HTTP 测试核对实际图片请求、绝对行号和三工具，不调用外部模型。

真实远端沙箱及在线模型由后续联调验证。

## 2026-11-30：检视修正

续写本记录，补齐同一公共工具修复的兼容边界，不新增工具或改变分页协议。

- offset/limit 在校验前兼容整数字符串，保持旧调用方的输入容错；只接受 int/string，布尔值、浮点数、小数字符串和非法范围仍返回错误。拒绝直接对任意值调用 int()，避免 1.5 被静默截断。
- 先归一化，再分别校验 offset 和 limit，拆开嵌套条件，消除本次新增的四项布尔组合。
- 图片重编码前按目标格式处理图像模式，CMYK、浮点 TIFF 转为可编码的 RGB；PNG 可表示的灰度、透明和 16 位模式保留。仍始终发送经过尺寸和预算处理的结果，不恢复原图回退。
- 将解码与编码异常分开，编码器失败明确报告编码错误，不误报损坏图片。
- RSI planner 的 3 例失败来自分页提示混入 data.content，使已有证据正文的断言失败。将提示移到 render_for_llm，结构化正文与模型展示分离；保留起止行号和 next_offset，不修改 RSI 的既有断言或执行逻辑。
- 配套超时修复的动态占位对象回归见 [追踪超时故障记录](../bugfix/core_runtime/B_20261127_1737_traced-tool-timeout.md)。

本轮环境为 Windows / Python 3.13.5 / Pillow 12.3.0，使用现有 Swarm 虚拟环境并指向配套源码。

- 新增回归在修复前选跑：13 失败、4 通过，覆盖整数字符串、CMYK/F TIFF、编码错误分类与超时返回值。
- 最终文件工具、超时与 ReAct 三文件：195 通过，6 项既有 Windows Grep 用例取消选择。
- Spec 装配、追踪及 Bash 预算五文件：53 通过；RSI、工具渲染与分页分离用例：25 通过。
- 三组共有一项分页用例重复执行，去重后为 272 项通过，截图中的 6 项原用例全部通过。未修改或跳过这 6 项用例。

未运行 Linux/Python 3.11.5 全量流水线；本地定向通过不能替代流水线结果。未执行格式化或静态检查工具。

## 2026-12-01：迁入 develop

将发布线最终提交 `cee59fc6a498ea6f80111b3cefe6d1119ee3315c` 迁入 develop，基线为
`d1b19f6c5e8abb3dc3bb14c6aa1c0e213c7f2a6f`。保留 develop 的 Todo 整表写入、工具说明及参数传递实现；
offset 的英文说明沿用简洁表达，明确跳过行数、默认 0 和下一页起点，分页协议不变。

本轮使用独立环境：Windows / Python 3.12.12 / Pillow 13.0.0 / pytest 9.2.0。结果如下：

- 文件工具、Spec 冷构建、调用预算、ReAct、RSI、Todo 六个文件：247 通过、5 项 Grep 失败；
  原始 develop 同环境为 186 通过、相同 5 项失败。迁入的 61 项新增回归和此前流水线的 6 项原用例全部通过。
- 叶子 Spec、工具渲染和追踪装饰器扩展回归：56 通过。
- 加入真实 Bash 子进程后，十二个文件合跑共 309 通过、14 失败，其中 5 项为上述 Grep，9 项为 Bash。
  Bash 的 15 项短时限用例另做同环境对照：原始 develop 和候选单跑均为 7 通过、8 失败，失败参数有变化。
  本机这组进程时序用例尚未稳定通过，需要 Linux CI 复验；没有放宽时限或跳过失败项。
- 补充真实追踪 Bash 冒烟通过：命令期限 30 秒，经追踪代理解析出的调用预算为 60 秒；
  stdout 和独立读取的落盘标记均符合预期，追踪开始/完成事件各触发一次。
  该写文件并打印的本地命令实际耗时约 3.84 秒，短时限组仍单独保留为待 CI 复验项。

完整命令、依赖版本、JUnit 和运行栈保存在本次工作区的
`../build_artifacts/m1201_minimal_develop/logs/`，不随源码提交。
