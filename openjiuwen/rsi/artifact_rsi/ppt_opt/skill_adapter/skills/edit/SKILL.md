---
name: pptx-edit
description: 按 Brief 编辑已有 pptx。原件只读，结果写到产物目录。
---

# 编辑

输入只有本次指令中的 Brief。不要再读宿主 `{skill_directory}/SKILL.md` 全文，不要另写计划文件，不要追问主题、页数或风格。

原件只读。先把它复制到产物目录，只改这份副本，不覆盖原件。沿用宿主技能的模板克隆：打开副本，测量要改页面的可用区（`slide.shapes` 与 `slide.slide_layout.shapes`），在可用区内重绘。未点名的页保持副本里的原内容。

用户点了页码就只改这些页。没点页码就按原话处理，不要编页码。

## 脚本

工作副本路径记为 `{working_pptx}`，放在产物目录。声明式重绘：

```bash
python "{skill_directory}/scripts/engine_runner.py" --data data.json --layout layout.json --theme theme.json --out "{working_pptx}"
```

`data.json` 只写入本轮要改的页。版式和主题从原件继承，不另起一套风格。

需要直接调用原语库时，使用 `{skill_directory}/scripts/pptx_flex_engine.py` 的 Branch B：`template_path` 为 `{working_pptx}`。保存前对改过的页执行 `validate`。越界或跨组重叠有错误就不交付。

指令没有给出 HTML 时不要调用 `{skill_directory}/scripts/html2ppt.py`。没有画布 JSON 时不要调用 `{skill_directory}/scripts/ardot2ppt.py`。
