# 图片全局准备（主控，阶段 2.3）

> main agent 逐页执行时，图片「用哪张」由 main agent 在研究后自取（见 [pptx-writer](../pptx-writer.md) §八）；主控在本步只做三件全局的事，不做任何页面级匹配。

## 1. 来源可用性判定（{image_sources}）
- `local`：用户散图 `{image_paths}` 或文档内嵌图（经视觉理解回填的 `source_material_map.json`）。
- `wikimedia`：显式启用时先跑探测脚本，不可用即从 {image_sources} 剔除并记录。
- `network`：禁用（保持不变）。
- `ai`：主控探测生图能力并把结果写 `{output_dir}/imagegen_status.json`；`supported !== true` 时从 {image_sources} 剔除。

## 2. 本地图 stage
用户散图与文档内嵌选中图统一复制校验进 `{output_dir}/images/`（stage-ai-image CLI 同一校验口径），清单作为阶段 3 输入交给 main agent。

## 3. 门控结论
- 全部来源不可用 → {image_sources} 置空，main agent 走无图布局，不阻断流程。
- 本步失败重试 1 次，仍失败降级无图并警告。
- 本文件只覆盖**原生构图**路线。模板复用（`fill` / `fill-direct`）的缺图不走无图重排：版式槽位是固定的，按 [模板复用](../routes/template-fill.md) 阶段 5.5 退成主题图表或内容框替代，同样不问用户。
