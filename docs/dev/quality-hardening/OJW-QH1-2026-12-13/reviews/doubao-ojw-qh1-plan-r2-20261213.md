# OJW-QH1 plan R2 外审笔记｜设计批三件套 R2（同引擎第二轮：复核 R1 整改闭合＋终版 SHA 绑定）

审者臂：doubao（本回合实执行）。轮次：plan R2。时间基准：2026-12-13（UTC+8）。
SOP：`~/.claude/skills/review-sop/SKILL.md` 全链（S0→S6 机制化落状态）；私有槽 `REVIEW_HARNESS_HOME=/home/nawenyu/.omo/review-slots/ojw-qh1-r2`。
本轮只核「R1 REJECT 整改是否闭合＋终版能否入库」，不重开全批、不动骨架、不代改任何被审件。

## 一、本次审核对象（S0 实测，逐值对卡）

| 文件（`/home/nawenyu/project/report/plans/`） | SHA256（实测） | wc -m 实测／红线 | H1 |
|---|---|---|---|
| ojw-qh1-md2h-盘点册-r2.md | `505e7fd6fe371e6b`…`3d3e69` | **3991**／4000（余 9） | OJW-QH1-A｜MD2H 可转换盘点册｜R2 外审吸收版 |
| ojw-qh1-代码检视报告-r2.md | `2d6799ce9c05131b`…`bd303` | **4997**／5000（余 3） | OJW-QH1-B｜代码检视报告（实锚 cfbc7678f）｜R2 外审吸收版 |
| ojw-qh1-oop母纲设计-r2.md | `3e9760fe6782b4e5`…`5f76c` | **4351**／6000（余 1649） | OJW-QH1-C｜PR harness 子树质量加固·oop 母纲骨架｜R2 外审吸收版 |

- 三件 SHA 与派发卡逐字一致，**无版本漂移**，R1 结论可继续沿用为基线。
- 被审子树只读实锚：`cfbc7678f6f253434a6486f3dc15b5f292774605`（2026-11-06）。派发时现势分支 `pr-harness`，`git status --porcelain` **空**；全程 `git show cfbc7678f:<path>`／`git grep`／`git ls-tree`，未 checkout、未建分支、未改仓、未碰工作树。
- 票原件 57 行全文读（`~/.hermes/cache/scratch/zcode提示词-…-2026-12-13.md`）：红线①＝设计期只读目标仓、红线⑥＝只列选项不代拍、方法面甲「提示词面特别纪律」、停线「同引擎连 3 轮 REJECT 换引擎并 handoff」均已逐句对照。
- 子树计数实测复算：**172 py／58,448 行／28 md／2,798 行**，四值与三件自述全中（`git ls-tree` × `git show|wc -l`，限定 `openjiuwen/rsi/harness_rsi`）。

## 二、R1 三条阻塞项闭合判定（终版文本 × 源码实锚双读）

### P0-1（immutable 护栏空载）——证据面全中、判据已由「不可达」改为「可达」；但引出一处新的声明面冲突（P1-001）

| 锚 | 终版写法 | 实测（cfbc7678f） | 判 |
|---|---|---|---|
| `schema.py:482` | `immutable_files` 默认空 list | `immutable_files: List[str] = field(default_factory=list)` | 中 |
| `schema.py:618-622` | resolve「空则回退内置 3 件」无人走 | `resolve_immutable_files()` 为 **实例方法**（`config.resolve_immutable_files()` 语法成立）；唯一消费者 `:628 build_project_profile()` | 中 |
| `schema.py:69-75` | （丙:22 写 :70-76）内置三件 | `_default_immutable_files()` 返回 identity.md／ci_gate.yaml／prompt_security_rail.py，**三路径在树中全部存在** | 中（行号微漂 P2-005） |
| `agents/factory.py:187-190` | 传原始字段 | `:188 immutable_files=config.immutable_files`，未走 resolve | 中 |
| `resources/config.yaml:24-26` | 注释示例 | `# immutable_files:` 注释块 | 中 |
| `rails/security_rail.py:73/96-105` | 空即不拦 | `:73 list(immutable_files or [])`；`:96` 命中才 reject，空表直接落到 `:107` high_impact 分支 | 中 |
| `ci_gate.yaml:4-10` | 六件零读者 | 六件在；`ci_gate_runner.py:170-176` 只 `data.get("ci_gates")`（代码级不解析） | 中（但见 P2-004 口径） |
| `ProjectProfile.immutable_files` | 零消费者 | 全树 `immutable_files` 引用仅 schema 自身＋factory＋security_rail＋两份 yaml，无第三消费者 | 中 |

判定：**R1 P0 的「验收判据不可达」已闭合**——丙:23 ⑤ 现文为「SecurityRail 实收清单非空（factory 走 resolve 后）＋内置 3 件逐一注入写必拒；纸面 3 件显名不拒并固化为回归用例（fail-closed 单测，含 abs 路径归一用例）」。按此处方：factory 走 resolve 后实收＝3 件（`:69-75` 实测），三件逐一注入必拒可达；「六件必拒」这个必红的判据已撤。R1 的 P0 定性与处方均已被正确定点改写。

但同一处留下新问题：`ci_gate.yaml` 仍声明**六件** immutable，并按 `factory.py:99 → :245-255 _load_ci_gate_rules → prompts/sections.py:156-161` **全文注入 system prompt**（渲染串 `## CI 门控规则\n\n{ci_gate_rules}`）；而 ⑤ 将「另三件不拒」固化为回归用例。达成本判据后，「声明 6／守护 3」的落差被写进测试，母纲「声明面与实现面脱钩收敛为零漂移」目标仍不成立。详见 **P1-001**。

### P1-1（F-001 单源误判）——已闭合

- 真值链实测：`schema.py:717-729` 读 `budget` 节（`:720-721 session_secs`），模板 `config.yaml:45 session_secs: 900000`（＝10.42 天）、`:49 max_tasks_per_session: 5` → 「整份 ci_gate.yaml 不在配置读链」的归因正确。
- 乙:7 已整段改写为「ci_gate.yaml 三节零读者＋config.yaml 默认 900000/5 过宽」，处方「单源＝config.yaml，:45 改 3600／:49 改 3；死节二选一（删／显名，动它挂 owner）；schema 补非法值告警」与实测一致。
- 乙:13 F-007 已补 5，3／5／10 三值实测成立（identity.md:48＝3、config.yaml:49＝5、ci_gate.yaml:41 与 schema.py:454＝10）。
- 方向倒置（原处方会把 immutable 的 CI 规则文件变成运行时预算源）已消除。残留仅口径与行号（P2-004／P2-005）。

### P1-2（budget_rail 未接线）——已闭合

- `git grep "BudgetRail("` 全树仅类定义 `budget_rail.py:29`，无实例化；`SecurityRail(` 仅 `factory.py:187` 一处；`RevertOnFailureRail(` 仅类定义。乙:23 改口「仅 rails/__init__.py:6/30 导出、未被 factory 实例化」成立。
- 时钟门实测在 `orchestrator.py:139-143 SessionBudgetController(wall_clock_secs=config.session_budget_secs…)`，乙的「时钟面已有承担」结论成立。
- 「rail 是否被 factory 实例化」核对列已在乙:29、甲:38、丙:15 三处齐备且表述一致。残留是落点编号解析错（P2-001）。

## 三、两处硬伤独立复核（不看处置表，直接读终版＋源码）

**硬伤①（丙:23 ⑤ 与处方互斥）——已在文本层闭合，但闭合方式引入新冲突。**
终版 ⑤ 逐字为「内置 3 件（identity.md／ci_gate.yaml／prompt_security_rail.py）逐一注入写必拒；纸面 3 件（agent.py／orchestrator.py／fix_loop.py）显名不拒并固化为回归用例」。与 `schema.py:69-75` 内置集逐一比对：三件在集内、另三件不在集内；factory 走 resolve 后实收恰为 3 件 → **判据与处方自洽，可达**。R1 的「六件必拒」错判据确已撤净（全文 grep 无「六件逐一/六件必拒」残留）。
但「显名不拒并固化为回归用例」把「ci_gate.yaml:7-9 仍声明这 3 件 IMMUTABLE、且该文本进 system prompt」这一事实固化成永久用例，等于以测试为声明面漂移背书 → P1-001。

**硬伤②（:`6/33` 导出锚错指）——已闭合，:`6/30` 正确。**
`rails/__init__.py` 实测：`:6` 为 `BudgetRail,`（import 括号内的符号行，import 起于 `:5`）；`__all__` 内 `:30` 为 `"BudgetRail"`；`:33` 是 `"RevertOnFailureRail"`。乙:23 现文 `:6/30` 与源码逐行一致，错指已消。

## 四、实锚核验表（用户点名项＋抽检，全部逐行 sed/git show 实测）

| # | 锚 | 结论 | 采纳/驳回 |
|---|---|---|---|
| 1 | schema.py:482／618-622／628／675-676／767／454／728-729 | 全部在位且语义如述 | 采纳 |
| 2 | agents/factory.py:187-190（:188 raw 字段）；:99／:245-255 全文注 prompt | 在位 | 采纳（并据 :99 出 P2-004） |
| 3 | resources/config.yaml:24-26／:45／:49 | 在位（900000／5） | 采纳 |
| 4 | rails/security_rail.py:73／96-105／158-164 fnmatch 全串 | 在位；abs 路径不命中仓相对 pattern 成立 | 采纳 |
| 5 | rails/__init__.py `__all__` 行号 | `:6` 符号行、`:30` BudgetRail、`:33` RevertOnFailureRail | 采纳（:6/30 正确） |
| 6 | ci_gate_runner.py:170-176／176／462／772-773／867-868／780-788／1048-1052／1068-1073／1079 | 全中（文件在 `infra/`） | 采纳 |
| 7 | publish_pr.py:40／41-42／160-198（:183/:194 强改 [x]）／:206 `draft.kind or "bug"`／:210-276（:271-273 硬 [x]）／:142-158 | 全中（文件在 `stages/`） | 采纳 |
| 8 | fix_loop.py:90／:125／:128；全文 136 行零 revert | 全中 | 采纳 |
| 9 | verify.py:459-462（discard＋REVERTED）／:530＝3；merge.py:91＝3 | 全中 | 采纳 |
| 10 | infra/gitcode_pr_template.py:27／42／55／62 | 全中（`.zh-CN.md` 经 removesuffix 永不匹配；`""` 后缀恒真） | 采纳 |
| 11 | evaluator/case_backend.py:185 `clean_shell=True` | 在位 | 采纳 |
| 12 | orchestrator.py:139-143 SessionBudgetController | 在位 | 采纳 |
| 13 | `except Exception` 全树 97（35 文件）；裸 except／eval(／exec(／os.system( 均 0；swebench_runtime 0 个 async def | 全中 | 采纳 |
| 14 | 五件行数 573／1090／137／136／116＝2,052；schema.py 901；rsi/harness_rsi/schema.py 104 | 全中 | 采纳（乙:36「evaluator 侧」措辞不准，P2-005） |
| 15 | 甲表 28 行逐件行数（抽 6 件：211／63／48／51／35／38）全中；条款「；」分句 33＋28 行＝61≠57 | 全中 | 采纳 |

## 五、判据可达逐条（「照这个处方改完，这条能判过吗」）

| 窗 | 判据 | 可达 | 依据／缺口 |
|---|---|---|---|
| W1① | 真缺口落点各有落码＋单测，坏样例必拒 | 是 | 十落点均为 checker/stage 类，注入坏样例可判 |
| W1② | 双源对账 checker 上线，零漂移或漂移显名 | 是 | 「漂移显名」为合法出口，不要求字面恒等 |
| W1③ | 覆盖矩阵在卷，不实施落点带既有件证据 | 是 | 前置步已定矩阵落盘后方开工 |
| W1④ | 提示词正文 diff 为零 | 是 | 落点全在代码侧；引用已改标票面方法面甲（红线①＝只读目标仓），P3-3 修复正确 |
| W1⑤ | 五面齐 | 是 | 与红线④同构 |
| W2① | F-001 单源落 config.yaml:45/:49＋非法值告警测试 | 是 | 两行实测在位；告警可在 loader 加 |
| W2② | F-003 后 git 故障注入必 fail-closed | 是 | `_get_changed_files` 异常点 :460-462 可注入 |
| W2③ | F-004 后勾选态由验证事实驱动（未验证不产 [x]） | 是 | `_normalize_self_checklist` :160-196 与 `_build_deterministic_pr_body` :210-276 均可改造 |
| W2④ | F-002 接线 rail／复用 verify 先例兑现，或显名删配置 | 是（但无观测点） | `RevertOnFailureRail.revert()` 真实存在（:63-96 `git reset --hard base`）；但判据未要求「耗尽后工作树净」的用例 → P2-007 |
| W2⑤ | 实收非空＋内置 3 件必拒＋纸面 3 件不拒 | 是 | 与处方自洽；但与 yaml 声明冲突 → P1-001；归一仅 abs → P2-008 |
| W2⑥ | 五件内 except Exception 全补归因码 | 是 | 五件实测 6 处（ci_gate_runner 5＋gitcode_pr_template 1） |
| W2⑦ | run() 合取、空门集 fail-closed 不回退 | 是 | :1068-1073／:1079 为回归锚 |
| WN① | 9 类重跑；97/97 归因码；残量显名豁免 | 是（累积口径） | 6 处在 W2⑥，WN 单独只覆盖 91 → P2-003 |
| WN② | F-013 给成立/不成立结论 | 是 | 单点核验 |
| WN③ | 抽检覆盖率披露 | 是 | 件级清单归任务书 |

结论：R1 那种「判据与处方互斥、必红」的不可达已不存在；余下是口径与观测点级缺口。

## 六、R1 P2×7／P3×4 处置态（11/11 有处置，无静默丢弃）

| R1 项 | 处置 | 核验 |
|---|---|---|
| P2-1 速览 5×P3 | 改 | 乙:4 现「4×P1、4×P2、4×P3、2 撤＝14 条」，逐条抽取 4/4/4+2 相符 |
| P2-2 甲路径基座 | 改 | 甲:3 三前缀句；抽 6 件按新前缀全部打开且行数对 |
| P2-3 丙 IMMUTABLE 点名错/漏 identity.md | 改 | 丙:22 三段（纸面／意向件／现实）与实测一致 |
| P2-4 57 复算路径 | 降级显名 | 甲:37「判定值·不可机械复算」＋「；」分句 61≠57，我复算 33+28＝61 全中 |
| P2-5 ② 选项收窄 | 改 | 丙:17／:40 三选一含 c（P1 全留后批） |
| P2-6 终版失鲜 | 转交接 | momus delta 已跑，但绑的是**点改前** SHA（乙 90674340／丙 4919f50c）；终版两处点改由本轮独立复核闭合 → 见 P3-002 |
| P2-7 停线引擎句 | 改 | 丙:34 与票面「同引擎连 3 轮 REJECT 换引擎并 handoff」字面一致，并注「换引擎≠换模型」 |
| P3-1 空门集锚错 | 改 | 乙:23 改 :1068-1073／:1079，旧锚 :178-184 已删净 |
| P3-2 引用缺目录段 | 改（不彻底） | 乙:10/:11/:36 修了 publish_pr、ci_gate.yaml；ci_gate_runner／fix_loop／gitcode_pr_template／merge／verify／case_backend 仍缺 `infra/`／`stages/` → P2-005（与 R1 同族，复发） |
| P3-3 红线错标 | 改 | 丙:18 改标票面【方法面】甲，并注红线①＝只读目标仓，与票原件一致 |
| P3-4 /kind 措辞 | 改 | 乙:10 收为 `draft.kind or "bug"`，与 :206 实测一致 |

## 七、认可项不回退（逐项复核在卷）

- 四项全量计数 172／58,448／28／2,798：**机读复算全中**，口径未被压字改动（甲:3 只有 md 两项、乙:4／丙:6 承载 py 两项，处置表「甲:3、乙:4」的指认偏糊但事实未丢）。
- F-001～F-008 行号锚：**逐条命中**（见第四节）。F-009／F-012 撤销结论维持（:125 实为 `error_log.append` 非 print；swebench_runtime 0 async def）。
- 甲三计数：28 行表／57 判定值（61 可复算）／首批 10（P0×2＋P1×8 实测）／文档态 6＋对账 2（P3×8 实测）——全对。
- 五面齐（丙:30-31 五项）、停线闭集（丙:33-34）、owner 四决策点（丙:40）**均在**；GO 语义三件各写一句「GO 不触发实施」，入仓语义清楚。
- 乙 4997 字仅余 3 字：逐条比对未见「为压字数丢锚」——14 条 findings 的文件/行号锚全部保留且可打开，删的是覆盖率行区间与冗词（573−112＝461、174+121+139+118＝552，算术自洽）。

## 八、Findings

### P0（0 条）

无。R1 的 P0 已在判据层闭合，未见新的「必然错误放行」项。

### P1（1 条，阻塞）

**P1-001｜W2⑤「纸面 3 件显名不拒」把「声明 6／守护 3」的落差固化为回归用例，母纲「零漂移」目标在达成判据后仍不成立；且该三件脱守护属 owner 裁量（红线⑥不代拍）**

- 现象与证据（cfbc7678f 实锚）：
  - `resources/ci_gate.yaml:2` 写 `# IMMUTABLE: This file is protected by ImmutableFileRail`，`:4-10` 列**六件**（identity.md／ci_gate.yaml／agent.py／orchestrator.py／infra/fix_loop.py／prompt_security_rail.py）。
  - `prompts/identity.md:29-33` 只列**三件**；`schema.py:69-75 _default_immutable_files()` 也只三件 → 系统内本就有 6-vs-3 两套声明。
  - `agents/factory.py:99 → :245-255 _load_ci_gate_rules()` 读 ci_gate.yaml **全文**，`prompts/sections.py:156-161` 以 `## CI 门控规则\n\n{ci_gate_rules}` 注入 system prompt → 六件清单对 agent **文本级可达**（不是「零读者」，是「代码级不解析」）。
  - 丙:23 ⑤ 现文：「内置 3 件…逐一注入写必拒；纸面 3 件（agent.py／orchestrator.py／fix_loop.py）显名不拒并固化为回归用例」。丙:22 ① 进一步断言「改动它们不欠 owner 授权，不必等解登记」。
  - 结果：实施批按 ⑤ 交付后，ci_gate.yaml 仍对 agent 声明六件不可变，SecurityRail 只拦三件，且有一条测试**断言另三件不被拦**。同一系统内「声明＝6、守护＝3、测试背书 3」三态并存。
- 影响与判据：母纲目标 1 是「声明面与实现面脱钩收敛为零漂移」。⑤ 达成本身不产生漂移收敛之外的收益，反而把一处漂移转成「显名并固化」；对 agent 而言仍是「被告知不可改、实际可改」（过度约束而非漏放行，但仍是声明-实现不一致）。更要紧的是：这三件是否应脱离守护，是治理裁量（`ci_gate.yaml` 自述 IMMUTABLE），丙却在正文里单方判定「不欠 owner 授权」，与票面红线⑥「只列选项不代拍」相抵，且丙:40 四决策点未列此项。**何谓解决**：⑤ 的最终用例须断言「声明集 ≡ `_default_immutable_files()` ≡ SecurityRail 实收集」这一致性，不得为「某三件不拒」单独立永久用例；三件的最终归属须显名候 owner 裁。
- 建议方案（二选一，对应 R3 动作 A1）：
  - **(a) 纳守护**：`_default_immutable_files()` 扩到六件，⑤ 改「六件逐一必拒」，同步 `config.yaml:24-26` 注释示例。副作用须显名：`infra/fix_loop.py` 是 W2④ 的待改件，入守护后改它要 owner 当次放行，须在窗次任务书写明放行时序（先授权改 fix_loop，再开守护）。
  - **(b) 撤声明（推荐）**：守护集维持三件；删 `ci_gate.yaml:7-9` 三行与 `:2` 的 `ImmutableFileRail` 残句（ci_gate.yaml 属内置守护件，需 owner 当次授权——正好在 W2 第一步 factory 走 resolve **之前**做，否则守护生效后改它会被自己的护栏拦下）；⑤ 改为「yaml 声明集 ≡ 默认集 ≡ 实收集」一致性用例＋「三件注入必拒」用例。
  - 无论选哪支，把「六件 immutable 归属」作为第 5 决策点显名（或并入 ④），不代拍。

### P2（8 条，登记级；须逐条给处置态，不阻塞单条但须在 R3 消化）

**P2-001｜落点编号 5／9 与甲表行号对不上，且「10 落点」与「11 锚」不自洽。**
甲表按序 1..10＝verify_ext／plan.md／plan-SKILL／implement-SKILL／**implement_ext**／design_ext／verify-SKILL／commit-SKILL／**identity.md**／pr_draft；identity.md 一行同时承载「不变文件守卫」与「预算约束」。故丙:15／甲:38／乙:29 的「落点 5（不变文件守卫）＝security_rail；落点 9（预算约束）＝budget_rail」把同一行拆成两个编号：按表序落点 5 是 implement_ext（产物自校验），落点 9 才是 identity。10 件若拆成两落点即为 11，与「10 落点」矛盾。三份件均无编号对照表。**处方**：甲:38 补一行「落点号↔表行号」对照（或直接把两处都改 9 并注明「同行承载两项」），丙:15／乙:29 随之对齐。

**P2-002｜W2 范围只写「五件 2,052 行」，但判据 ①④⑤ 的落点在外围五处。**
F-001 要改 `config.yaml:45/:49`＋`schema.py`（告警）；F-014 要改 `agents/factory.py:188`＋`rails/security_rail.py:158-164`；F-002 要改 `rails/revert_on_failure_rail.py` 或 `stages/verify.py`。丙:22 只点了 factory.py:188，其余未进「范围」。**风险**：五面齐③「`git ls-tree` 对账窗内声明改动件」会因范围声明与实改清单不符而红。**处方**：W2 范围行补「＋外围五处：resources/config.yaml／schema.py／rails/security_rail.py／rails/revert_on_failure_rail.py／stages/verify.py」，并注明各自的判据号。

**P2-003｜WN①「97/97」是全树累积口径，其中 6 处属 W2⑥，未显名前置依赖。**
实测五件内 `except Exception`＝6（ci_gate_runner 5＋gitcode_pr_template 1），其余 91 在 167 件。WN 独立只能覆盖 91/97。**处方**：WN① 写明「97/97 为全树累积（W2⑥ 6 处＋本窗 91 处）；W2 未完成时本窗按 91 计」，避免 WN 判据在窗序调整（决策② c 支）下变成不可达。

**P2-004｜「ci_gate.yaml 零读者」表述与事实并存两解，且「删节」支会改 system prompt 文本。**
代码级确实不解析（`ci_gate_runner.py:170-176` 只取 ci_gates），但全文经 `factory.py:99/:245-255`＋`sections.py:156-161` 注入 system prompt。乙:7 的「删」支会连带从提示词里删掉 session_budget/task_constraints/immutable 文本，属未披露副作用。**处方**：乙:7 与 F-014 的「零读者」统一改「代码级零解析（文本级可达：全文注入 system prompt）」，并把「删」支标注「改 prompt 文本，须先确认无提示词依赖」。

**P2-005｜行号／目录段微漂移族（R1 P3-2 同族未清）。**
F-005 `ci_gate.yaml:40-41` 应 :40-42（max_files 在 :42）；F-001 `session_budget(:35-37)` 应 :35-38（task_timeout 在 :38）；乙:7「fix_loop(:33)」宜 :29-33（:33 只是 revert 行，momus 已注）；丙:22 `:70-76` 实测 :69-75；乙:36「evaluator 侧另有 104 行」实为 `openjiuwen/rsi/harness_rsi/schema.py`（不在 evaluator/）；乙引用 `ci_gate_runner.py／fix_loop.py／gitcode_pr_template.py／merge.py／verify.py／case_backend.py` 缺 `infra/`、`stages/`、`evaluator/` 目录段（R1 P3-2 只修了两个）。**处方**：乙:36 消歧段一次列全六件目录，其余行号逐点勘正；甲/丙不动（字数紧）。

**P2-006｜丙:22③「现实唯一在生效的是 high_impact_prefixes」不成立。**
`security_rail.py:107-115` 命中 high_impact 只置 `ctx.extra["high_impact"]=True`，全仓（`git grep high_impact`，含 core/）**无任何消费者**，不拦截、不审批，仅一行 info 日志。**处方**：改「high_impact_prefixes 仅置标志，本仓无消费者，等同不拦截；现实守护为零」——这不改变 W2 第一步（factory 走 resolve）的处方，反而使「实为零守护」的定性更彻底。

**P2-007｜W2④ 的 revert 判据无观测点，「接线」可不落行为。**
`RevertOnFailureRail` 有真实 `revert()`（`:63-96 git reset --hard base`），但把 rail 加进 factory 列表并不产生回滚；`fix_loop.py` 全文无调用点。④ 现文「接线…兑现」缺一个「耗尽后工作树净」的用例，实施批可只做「rail 在列表里」即判过。**处方**：④ 补「fix_loop 耗尽分支调用 `rail.revert(workspace)` 或 `discard_worktree_changes()`，回归用例断言耗尽后 `git status --porcelain` 为空」；或选「显名删除 `ci_gate.yaml:33` 行」并把该行从票面承诺中撤掉。

**P2-008｜⑤ 的归一用例只列 abs，另两种真实路径形态未覆盖。**
`_matches_any` 是 `fnmatch(path, p)` 全串匹配；patterns 为仓根相对（`openjiuwen/rsi/harness_rsi/…`），而 `identity.md:31-33` 自述用的是工作区相对（`auto_harness/prompts/identity.md`）。只测 abs 归一，则「工作区相对」形态在生产仍可能漏拦。**处方**：⑤ 写明三种形态用例——绝对路径／仓根相对／工作区相对，三者均必拒。

### P3（2 条，advisory）

**P3-001｜`ci_gate.yaml:2` 的 `ImmutableFileRail` 已不存在**（`security_rail.py:5` docstring 自述「Merges the former ImmutableFileRail」）。随 P1-001(b) 一并删，或改写为 SecurityRail。

**P3-002｜终版两处点改无内审 delta 记录。** momus delta 绑的是点改前 SHA（乙 90674340／丙 4919f50c），点改后的 2d6799ce／3e9760fe 未经任何内审环复看。本轮外审已独立复核两处均闭合，功能上无缺口；建议终版件补一行「终版 SHA 由 R2 外审独立复核」，避免后续把「内审已复核终版」当既成事实引用。

## 九、下一步行动计划（R3，定点，不重开全批）

0. **总体路线**：只改丙:23 ⑤／丙:22 ③／丙:21 范围／乙:7／乙:36／甲:38 六处，加一个第 5 决策点；三件其余段落逐字不动。出口判据：P0=0、P1=0、8 条 P2 各有处置态（改／显名不修＋理由）。预计丙 +80～120 字（余量 1649，安全）、乙 0～+20 字（余量仅 3，须同段等量删）、甲 0 字。

1. **A1（消 P1-001）**：按 P1-001(b) 改丙:23 ⑤ 为「声明集≡默认集≡实收集」一致性用例＋三件注入必拒；丙:22 把「不欠 owner 授权」改为「该三件归属候 owner 裁（决策点⑤）」，并把「先撤声明再开守护」的时序写明；丙:40 增决策点⑤（六件 immutable 归属：纳守护／撤声明／维持显名例外）。若 owner 选 (a)，则改 `_default_immutable_files()` 并在窗次任务书写 fix_loop 放行时序。

2. **A2（消 P2-001）**：甲:38 加编号↔表行对照或改 9；丙:15、乙:29 同步。

3. **A3（消 P2-002/003）**：丙:21 范围补外围五处；丙:27 WN① 标累积口径（97＝W2 6＋本窗 91）。

4. **A4（消 P2-004/006/007/008）**：乙:7「零读者」加「代码级零解析、文本级入 prompt」限定并把「删」支标 prompt 副作用；丙:22③ 改 high_impact 实为零拦截；丙:23④ 补「耗尽后工作树净」用例；丙:23⑤ 补三形态归一用例。

5. **A5（消 P2-005／P3-001/002）**：乙:36 消歧段列全六件目录；乙:7 F-005 :40-42、session_budget :35-38；丙:22 :69-75；丙:22③ 或 ci_gate.yaml 治理窗删 ImmutableFileRail 残句；终版补一行外审复核绑定。

6. **测试层**：本批不跑 UT（设计批＋owner 纪律默认不跑）。只核文本与锚点，机械面复用 s4-selfcheck。

7. **放行条件映射**：
   - P1 清零 ← A1
   - 锚点可追溯 ← A2／A5
   - 判据口径单一 ← A3
   - 判据可观测 ← A4
   - 入库完整（决策不代拍）← A1 的决策点⑤

## 十、放行语义说明

本轮 P1=1，按「P1 未清零禁 GO」判 **REJECT**。整改面很小（一条判据＋一个决策点＋五处口径），A1 落地后即可进 R3 复核；不建议走「GO(有条件)＋条件带入实施批」——因为这个 P1 改的是验收判据本身，带进实施批就等于让实施批自己给自己定「哪三件不用守」，属代拍。

## 十一、证据边界

- 直接执行：对 cfbc7678f 做了只读 plumbing 复核（`git show`／`git grep`／`git ls-tree`／`wc`／`awk` 计数），**未跑任何 UT、未 checkout、未改仓、未建分支、未碰工作树**（核验时点 `git status --porcelain` 空，分支 `pr-harness`）。
- 未复核项：宿主 `~/.openjiuwen/auto_harness/config.yaml` 实际内容不可见，故「默认配置下 immutable_files 为空」按模板（bootstrap 默认）路径判定；若宿主显式写了该键，则守护集非空，但 P0/P1 的「声明面与实现面漂移」定性不变。
- 外部检索：不适用（仓内机制面，无第三方依赖）；未引任何外部先例。
- 只读声明：三件产物与证据目录未做任何修改；本轮所有意见均以 findings 形式给出。

VERDICT: REJECT
