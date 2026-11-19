# 引擎事实卡（pptx-mcp 已实测行为）

> pptx-writer 必读。这里每一条都是生成轮次里**真实踩过并确认**的引擎行为——首笔写入前过一眼，能省掉前几轮测试反复交的试错学费。与版式无关、无设计处方；新事实（回报里首次确认的引擎行为）由主控沉淀进本表。

## 形状与填充

| 事实 | 说明 |
| --- | --- |
| `setFill` **支持线性渐变** | `{kind:"gradient", stops:[{pos,color},…], angleDeg?}` 直接可用——不要因"op 层只收实色"的误判退化为纯色实色近似（两轮测试各有 agent 误判，实测 stops 在表头条/细线/收口条均成功上屏）。无径向渐变，环形放射用多层同心实色圆近似 |
| 无填充与颜色写法 | 无填充写 `fillColor: null`（或省略）；颜色一律写 `#RRGGBB`。 |
| `setBackground` 必带 `kind` | `{kind:"solid", color:"#RRGGBB"}`；缺 `kind` 整笔事务被拒 |
| 新页**无底色**，白底也要显式设 | 新建页继承不了任何底色，白底风格同样要 `setBackground solid #FFFFFF` |
| 全圆角药丸两条可靠路径 | ① `roundRect` + `adj=50000`（多轮实测引擎受理，视觉效果以 render 确认为准）；② "双圆帽 + 同色矩形"复合（椭圆×2 + rect 同 fill 叠放，结果确定）。OOXML prst 无 stadium 预设，`setShapeGeometry` 收 prst 不收圆角率 |
| 椭圆/圆环用 `setShapeGeometry` prst | ellips/ellipse 半径由框的 w/h 决定，环=大圆上叠小圆（同色系分层） |

## 文本（首笔审计问题的最大来源）

换行用多个段落或真实换行字符，不要在 run 文本里写字面 `\n`。

| 事实 | 说明 |
| --- | --- |
| **字号与几何同坐标系**（画布 px） | `fontSize` 单位是 px，不是 pt：PowerPoint 的「号/磅/pt」×4/3 才是这里的值（24pt → 32px）。中文每字宽 ≈ fontSize px，西文/数字 ≈ 0.55 × fontSize，行高 ≈ 1.4 × fontSize；单行盒容量 = 盒内宽 ÷ fontSize（中文），零余量盒高一折行即溢出 |
| **盒高经验公式** | 高度 ≈ 行数 × 字号 × 1.5 + 上下边距；中文按每字 1 个字号宽估每行容量。**宁可高 1.3 倍，勿小**——盒高给小是历史上最高频的 audit 溢出根源（实测单页最多 18 处，修复全是"加高"）。**例外：小尺寸标签**（rect 内嵌 ≤13.3px 文本的徽章/角标）实际需约 **2.2× 字号**才装得下（T6 实测 12px 文本 18px 高被报溢出、34–36px 才过） |
| 审计器是唯一渲染真值 | 模型无法精确预测折行/字宽；`layoutAudit` 回执报 overflow/overlap/out-of-bounds 就地修：先加高/加宽/去内边距，盒加不动则该盒字号收到下限（正文 13.3 / 来源 12） |
| 标题行最容易溢出 | 页标题、模块标题条、来源行是三大多发位置——首笔直接给足高度 |
| 段落间距字段统一 | `addElement`、`addTable.cells`、`setText`、`setTableCell` 都用 `lineSpacingPct`（百分比）、`spaceBeforePt`、`spaceAfterPt`。旧 `lineHeight/spaceBefore/spaceAfter` 仍接受；同一参数的新旧字段值冲突会拒绝 |
| 文本自动适配 | `autofit:"resize"` 在文字或框变化时按实测结果增高横排文本框，支持顶层元素和顶层组的直接子元素，其他方向或更深分组需显式改框。相邻元素仍需根据审计调整。新设置的 `shrink` 最低缩到原字号的 70%，仍放不下会保留溢出；存量文件缓存的缩放比例照原值渲染 |
| 有意叠层要可辩护 | 卡片与药丸角标等刻意叠放会被报 overlap；确认有意时保留，但卡内文字用 insets 避让，不与叠层元素文字相压 |

## 图表（`addChart`）

| 事实 | 说明 |
| --- | --- |
| **只认九种 kind** | `"bar"｜"barStacked"｜"line"｜"area"｜"pie"｜"doughnut"｜"scatter"｜"radar"｜"comboBarLine"` |
| **白名单外的 kind 不报错，会静默画错** | `addChart` 收到不认识的 `kind` 时不抛异常，而是降级成簇状柱状图——照 `boxplot` / `treemap` 出图，成品是一张柱状图而文档写着箱线图。选型前先对白名单 |
| **`pointColors` 按系列嵌套，`seriesColors` 是平铺** | `pointColors:[["#A","#B",…]]`（外层按系列、内层按点，单系列也要套一层）；`seriesColors:["#A","#B"]` 每系列一个色。`pointColors` 写平铺整笔被拒。图例色读的是 `seriesColors`，只给 `pointColors` 时柱状图图例仍是默认色——逐点着色留给饼/环图 |
| 画不出来的图 | 热力图、第三维用点大小的气泡图（`symbolSize` 不是 `addChart` 参数）、箱线图、树状图、地图。需要它们时改表格或拆维度，不要硬凑 |
| 散点图与直方图 | 散点点色用 `accent` 实色（op 层不支持透明度），坐标轴必须带单位；直方图用 `bar` + 连续分箱（分箱 8–12），轴标写分箱区间 |
| **图表文字色要跟底色走** | `addChart` / `setChart` 的 `textColor:"#RRGGBB"` 一次设定坐标轴、图例、数据标签、标题的默认文字色。页底色为深色时不传也会自动用浅色 `#E6E6E6`；**图表放在浅页上的深色卡片里时要自己传**。`setChart` 传 `textColor:null` 清除。**用户指定了字体时图表也要传 `textFont`**（如 `"SimSun"`），否则坐标轴、图例、图表标题沿用主题字体（2026-09 评测 case 15：全篇宋体，唯独图表是 Calibri/微软雅黑） |
| **中西文字体分槽** | 中文字体用 `eaFont`（如 `"宋体"`/`"KaiTi"`），西文用 `fontFamily`（如 `"Georgia"`）；Microsoft YaHei 可单独用 `fontFamily`（引擎会同时写 latin/ea/cs 三个槽）。同一 run 可同时指定两者。 |
| 图表是静态导出 | PPT 没有 tooltip / hover / 缩放——**图表内标签一旦互压就是永久性信息损坏**，写入前自己排开。图表内文字同守 pptx-writer §四（≥4.5:1、≥12px、不出框） |

> 选什么图由数据形状决定，见 [content-design](./content-design.md) §三；本表只管引擎边界。

## 事务与协作

| 事实 | 说明 |
| --- | --- |
| `apply_ops` 原子 | 任一 op 非法整笔不生效；错误消息**自带该 op 的正确签名与用法**，照改重发整笔即可——据此通常无需 `describe_ops`（全程最多一次） |
| 写入重试 | 写工具可传唯一 `requestId`，同一 live MCP 会话内重试保持该 id 和参数不变，返回原结果；新的修改使用新 id。收到 `effect.status:"committed"` 即操作已完成，诊断失败时先重读，避免重复写入 |
| 修改页面尺寸 | `setSlideSize` 单独成批，成功后重读新画布，再发送其他操作 |
| 写入即检查 | `apply_ops` 省略 `audit` 时，成功回执包含 `auditScope:"absolute"`、`layoutAudit`、`layoutWhitespace` 与 `layoutDensity`（空白/密度不随 `audit` 隐藏；`audit:false` 才是显式静音），按回执 revision 检查受影响页面；首笔与修复按 [pptx-writer](pptx-writer.md) §七直接消费，三项一起构成"通过"。页计划声明了 `blocks` 时回执另带 `pagePlanCheck`（参考块数 / 实际块数，只告警），越过模板正文区下沿时带 `contentRegionCheck`（只告警，但属必收）。写入拒绝和 dry-run 无检查结果；布局问题不回滚已提交操作 |
| **applied:true ≠ 已保住** | run 超时回滚是 **run 级原子**而非笔级：多笔全部 applied 后仍可整页清空（实测 rev6–8 三笔全成功后回滚至 rev9）——回滚发生时 wrapper 写回执毫无征兆，只在下次读类回执的 `aiRun.meta` 见 rolled_back；从写入或读取回执的 meta 确认 run 状态 |
| **`addTable.cells` 是三层数组** | `cells[行][列] = [段落,…]`，每格是段落数组 `[{runs:[{text:"x"}]}]`；写成 `{runs}` 或字符串整笔被拒（`cells row N must contain exactly <cols> paragraph arrays`）。行数、每行格数须与 `rows`/`cols` 相等 |
| `addTable` 网格尺寸 | 建表时 `offset.cx/cy` 不约束最终网格；在同一个 `addTable` op 传 `colWidths:[…]`（长度等于 cols）和 `rowHeights:[…]`（长度等于 rows），单位均为 px，即可原子设定尺寸，无需等表 id 再补笔。`setTransform` 不能用来缩放表格。单元格不支持 fill（`setTableCell` 仅收 `{row,col,paragraphs}`） |
| `apply_ops` 顶层 `target` 不下传 | 页级 op 必须逐个自带 `target.slide`，只写顶层 target 整笔被拒 |
| `describe_ops` 参数名 | 是 `names`（op 名数组），不是 `ops` |
| 普通生成的写入恢复 | main agent 直接逐页写入；写入未知结果先读当前页确认是否提交，确认未提交才按原 requestId 重试，不开启整本 run |
| 元素级 op 的寻址 | `addElement` 回执的 `spnew_*` 临时 id **不可**被后续 op 寻址；元素 op 用 `target:{slide,el:"e_*"}`（持久 id 经 `read_slide` 或错误消息的 Available 列表获得），不收顶层 `elementId` |
| 当前页恢复必核场 | 页面增删会让 index 漂移——main agent 续做前**必须 `get_deck_outline` / `read_slide` 验证实际页位和 slideId**；主控不清页、不逐页派。main agent 首笔前 `read_slide` 核场，残留对象用 `deleteElement` 纳入当前页事务清理 |
| main agent 写工具不带 `expectedRevision` | 并行下串行 revision 链不成立，服务器在提交时刻解析 |
| 单次 ≤100 op | 整页事务与超限处理按 [pptx-writer](pptx-writer.md) §七执行 |
| 普通生成的保存边界 | 不建立整本 `begin_ai_run`；main agent 逐页写入和检查，完成或部分交付后执行 `save_pptx` |
| 文档失效的读写边界 | 文档绑定失效时停止写入；重新 `open_pptx` 并读取实际页序、当前对象和进度后再继续，不把它当作页级失败 |
| slideIndex→slideId 映射在页面增删后漂移 | 同一 index 在两次读取间可指向不同 slide 对象（实测 rev99→rev100 间 index 5 从空白页变为成品页）；按 index 写入前先核元素归属与内容指纹，避免误删他人成品 |
| 引擎 fill 读数验证渐变 | `read_slide` 回执里 fill 标为实色 = 渐变没生效；消失 = 渐变已上屏，可据此自证 |

## 数据沉淀

main agent 回报中**首次确认**的引擎行为（尤其与上表矛盾的），在最终回复末尾加一行 `ENGINE-FACT: …`，由主控核实后更新本表——让下一轮 main agent 首笔即对。
