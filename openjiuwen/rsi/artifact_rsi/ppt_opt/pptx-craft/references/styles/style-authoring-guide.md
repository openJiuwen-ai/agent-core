# 预置风格编写指南

本指南用于新增或维护 17 套预置风格。free 路由不使用预置目录以外的图库。

## 交付物

每套 `<id>` 必须提交以下文件：

```text
references/styles/<id>.md
references/styles/<id>/preview/sheet.png
references/styles/<id>/preview/chrome.png
references/styles/<id>/template.pptx
references/styles/<id>/template.json
```

`ai-101-explainer-deck` 可在同目录增加 `assets/`，插画与素材规则由其人格文件自述。每套人格文件包含铁律、起手、色板、可选明度阶、成品样张（参考图和页型表）、字体、铬层。样张是 3×3 九格：1 封面、2 结束、3–9 内容母版；7 个内容格互不雷同，优先图形、图表、表格、流程、关系图和时间线，避免目录、纯文字清单和来源页。

## 选格和合成图

每格在人格文件的「参考图」节写一条 `- 第 k 格：<骨架描述>`，页型表只引用第 3 格起的内容格；首选格与备选格不同，每个内容格至少被引用一次。描述版式骨架、信息密度、比例和家具位置，不抄样张文字、数字、logo 或案例。合成图由人工看图后制作，不用脚本批量生成描述或看图记录。

## 人格文件

标题使用 `# <中文名>（\`<id>\`）`。色板角色至少包含 `primary`、`kpi`、`accent`、`bg`、`surface`、`textPrimary`、`textMuted`、`hairline`、`series1…`、`风险 / 负向`、`onPrimary`、`onPrimaryMuted`、`onAccent`，并写行高与字体。

必须有 `## 字体` 表，列出用途、西文字体、中文字体、字号 px、字重，至少覆盖封面主标题、内容主标题、副标题、正文、数字与 KPI、栏目与页码、来源注释；有手写或批注再加一行。西文字体允许 Microsoft YaHei、Arial、Calibri、Cambria、Georgia、Times New Roman、Segoe UI、Segoe Print、Consolas、Courier New、Tahoma、Verdana、Trebuchet MS，以及 Impact、Arial Black、Arial Narrow。中文字体只允许 MiSans、SimSun、KaiTi、Microsoft YaHei。族名不能写 Bold 或 Italic；粗斜体通过 `bold: true`、`italic: true` 表达。运行时西文写 `fontFamily`，中文写 `eaFont`；MiSans 可只写 `fontFamily`。样张字体不在清单时映射到最接近字体并记录 Mac 回退。`

## 铬层 PPTX

`template.pptx` 只放一页原生铬层和占位字段，不保留品牌或栏目原文。`template.json` 使用 `category: "preset"`，不声明 `style`，列出 `chrome.contentRegion`、`chrome.fields`、`chrome.preview` 和实际占位符。固定家具、页脚和页码规则写入人格文件。制作后用 `scripts/prepare-assets.mjs` 复制测试，并用 `scripts/check-style.mjs` 检查结构、色板、字体、模板和预览路径；`scripts/render_chrome_preview.py` 由有 LibreOffice 的环境渲染 `template.pptx` 为 `preview/chrome.png` 并回填 JSON，沙箱中只运行代码检查。

## 辅助校验

```bash
node office-claw-skills/pptx-craft/scripts/check-style.mjs
node office-claw-skills/pptx-craft/scripts/prepare-assets.mjs \
  --template-dir office-claw-skills/pptx-craft/references/styles/<id> \
  --output /absolute/output/topic.pptx --request-id style-copy-001
python3 office-claw-skills/pptx-craft/scripts/render_chrome_preview.py --style <id>
```

对比度、合成图和模板页面应由人工复核；脚本 PASS 不能替代实际 PNG 检查。

## 注册路由

新增风格必须同步 `SKILL.md` 阶段 2 路由表，写清场景词、受众词、视觉词和易混边界，并在对应人格文件中登记页型表。预置选择优先级固定为用户点名风格 > 场景词 > 受众词 > 视觉词 > 主题最接近；无法判断时用 `business-classic`。free 只用于用户明确自定义、用户上传版式参考图或硬条件与全部预置冲突。
