# 外审笔记｜OJW-QH1｜openjiuwen PR harness 子树质量加固·设计批三件（Round 3）—GO(有条件)

臂：doubao 外审 R3（同引擎第三轮：复核 R2 REJECT 的整改闭合。R1／R2 均 REJECT，本轮首次非 REJECT，未触发「同引擎连 3 轮 REJECT 换引擎」）。
审核时点：2026-12-13（CST）。本笔记只读评审，未改三件、未改被审仓、未碰工作树。

## 一、审核对象卡（第 0 步锁定，实测复算）

| 件 | 文件名（`~/project/report/plans/`） | SHA256（实测全值） | 字数（`wc -m`／红线） | H1 |
|---|---|---|---|---|
| 甲 | `ojw-qh1-md2h-盘点册-r2.md` | `0d8dbc35550d1765d4aac0a40a90eb18c6671a7d3badb43734598f41601387e0` | 3999／4000（余 1） | OJW-QH1-A｜MD2H 可转换盘点册（rsi/harness_rsi/ 子树级汇总）｜R2 外审吸收版 |
| 乙 | `ojw-qh1-代码检视报告-r2.md` | `7acc26a3ab64276d0255c061f1f2420905459fb1a51a4e38f7e638f8cef917ef` | 4999／5000（余 1） | OJW-QH1-B｜代码检视报告（rsi/harness_rsi/ 子树，实锚 cfbc7678f）｜R2 外审吸收版 |
| 丙 | `ojw-qh1-oop母纲设计-r2.md` | `1d5ee2213357749333b62a5ad0471b060a5cf43e1a1a86a0166eb3ff9441863a` | 4944／6000（余 1056） | OJW-QH1-C｜PR harness 子树质量加固·oop 母纲骨架｜R2 外审吸收版 |

- 三件 SHA 与派发卡逐一相等，字数与各件末行「字符数」逐一相等。**无版本刷新**，本轮结论绑定上述三值。
- 文档类型：设计批（只产方案，不产码、不动 git、不提 PR）。票原件：`~/.hermes/cache/scratch/zcode提示词-OJW-QH1-openjiuwen-pr-harness质量加固-2026-12-13.md`（57 行）。
- 被审仓：`~/dev/openjiuwen-pr-harness`（origin＝gitcode openJiuwen/agent-core，fork＝nawenyu139/agent-core）。现势 HEAD `ddcfebfe9`（分支 `pr-harness`，`git status --porcelain` 空）；本地 `develop` `5d3c830f1`（2026-12-08）。三件声明的实锚 `cfbc7678f`（2026-11-06，仅 `remotes/fork/fix/p5-compression-observability` 可达，非本地 develop 祖先）——此差异即本轮新增 P2 之一（见八·F-R3-003）。
- 只读声明：全程 `git show cfbc7678f:<path>`／`git ls-tree`／`git grep`／`git archive|wc -l`；未 checkout、未切分支、未写仓、未碰工作树。

## 二、历史轮整合（第 2 步）

| 轮 | 判词 | 要点 |
|---|---|---|
| R1 | REJECT | P0 在「immutable 护栏不可达」判据层；另有多条 P2/P3（行号漂移族、落点编号）。 |
| R2 | REJECT | P0=0；P1-001＝「纸面 3 件显名不拒」把「声明 6／守护 3」落差固化为永久回归用例，且正文单方判定「不欠 owner 授权」，与红线⑥相抵；P2×8、P3×2。A1–A5 定点处方。 |
| R3（本轮） | GO(有条件) | P1-001 已闭合（逐字核，见五）；P2×8 逐条有处置态（见六）；新增 P2×3（文书一致性，见八），无 P0、无 P1。 |

- **反复项**：`P2-005 行号／目录段漂移族` 自 R1 P3-2 起连续两轮出现（R3 已全点勘正，未再复发，见六 P2-005）。`P1-001` 为 R2 单轮新增、R3 闭合，不计反复。
- **趋势**：R1 的 P0 是「判据不可达」→ R2 的 P1 是「判据可达但把落差写进用例」→ R3 只剩「未决项与判据措辞打架」的文书层。问题层逐轮下移，边际收益收窄，符合放行区间的形态（SOP 定级反模式：仅剩文书项时不应继续卡轮）。
- **保留项**：四项全量计数、F-001～F-014 锚、F-009／F-012 撤销、五面齐、停线闭集、GO 不触发实施、owner 决策点①–④——本轮逐项复核在卷，未回退（见七）。

## 三、外部检索结论（第 3 步，降级路径）

平台检索面禁用（`web_search_enabled=false`，模型纯性要求）；本轮属「发现型检索」（无已知上游 URL／issue 号），降级路径不可用。按 SOP 记**证据边界：未检索到可直接适用的外部先例**，以下判断全部基于被审仓源码与票面事实的第一性原理，不引外部来源。

## 四、代码级事实核验表（条款一执行门禁回显）

| 声称 | 锚（cfbc7678f） | 实测 | 采纳／驳回 |
|---|---|---|---|
| 子树规模 172 py／58,448 行 | 乙:4、丙:6、甲:3 | `git ls-tree` 计 172；`git archive|tar -xO '*.py'|wc -l`＝58,448 | 采纳 |
| 28 md／2,798 行 | 甲:3 | 28 件、2,798 行 | 采纳 |
| 五件 573／1090／137／136／116＝2,052 | 丙:21 | 逐一相等，合计 2,052 | 采纳 |
| F-001 ci_gate.yaml 三节零解析、config 默认过宽 | 乙:7 | `ci_gate.yaml:29-33 fix_loop`／`:35-38 session_budget`／`:40-42 task_constraints`；`ci_gate_runner.py:170-176` 只取 `ci_gates`；`factory.py:99`→`:245-255`→`sections.py:156-161`（`## CI 门控规则`）全文入 prompt；`config.yaml:45 session_secs: 900000`、`:49 max_tasks_per_session: 5`；`schema.py:767 load_auto_harness_config` | 采纳 |
| F-002 revert 无实现 | 乙:8 | `ci_gate.yaml:33 revert_on_exhaustion: true`；`fix_loop.py` 136 行，`grep revert` 0；`verify.py:459-462` `discard_worktree_changes()`＋`TaskStatus.REVERTED`；`rails/revert_on_failure_rail.py:63 revert()` 在册 | 采纳 |
| F-003 空变更 fail-open | 乙:9 | `ci_gate_runner.py:460-462 return []`、`:176 同型`；`:770-774` lint `passed=True`、`:865-869` type-check `passed=True` | 采纳 |
| F-004 checklist 强制全勾 | 乙:10 | `publish_pr.py:160-198`（`:183 [x]`、`:194` 缺项补 `[x]`）、`:41-42`、`:206 kind or "bug"`、`:210-274` deterministic body 全 `[x]` | 采纳（尾界差 2 行，见 P3-004） |
| F-005 task_constraints 死配置 | 乙:11 | `ci_gate.yaml:40-42`（10／3）零引用；`schema.py:728-729` 只读 `budget` 节 | 采纳 |
| F-006 修复循环盲修 | 乙:12 | `fix_loop.py:125/:128` 字面量 `"evaluator rejected"`；Phase1 `:90 agent_fixer(errors)` 透传 | 采纳 |
| F-007 3／5／10 三值漂移 | 乙:13 | `identity.md:48`＝3；`config.yaml:49`＝5；`ci_gate.yaml:41`＝10；`schema.py:454` 默认 10 | 采纳 |
| F-008 模板后缀缺陷 | 乙:14 | `gitcode_pr_template.py:27` 含 `""`；`:40-42` 默认 `.zh-CN.md`；`:55 removesuffix(".md")`；`:62 templates[0]` | 采纳 |
| F-009／F-012 撤销 | 乙:15、:18 | F-012：`evaluator/swebench_runtime.py` `async def` 0 命中；F-009 维持 R2 复验结论 | 采纳 |
| F-011 97 处 except Exception | 乙:17、丙:27 | `git grep -c` 全树 97；五件内 6（ci_gate_runner 5＋gitcode_pr_template 1），余 91；裸 `except:` 0 | 采纳 |
| F-014 immutable 零守护 | 乙:20、丙:22 | `schema.py:482` 默认 `[]`；`:618-622 resolve_immutable_files` 无调用方；`factory.py:187-190` 传原始字段；`config.yaml:24-26` 注释示例；`security_rail.py:73` 空即不拦、`:96-105`；`security_rail.py:5` 自述「Merges the former ImmutableFileRail」 | 采纳 |
| 目录段 infra/stages/evaluator | 乙:36 | `infra/{ci_gate_runner,gitcode_pr_template,fix_loop}`、`stages/{publish_pr,merge,verify}`、`evaluator/case_backend`、`harness_rsi/schema.py` 104 行 | 采纳 |
| 现势漂移（本轮新增核） | 乙:33 | head 侧 `sections.py:156-161` 已是 identity 段；`verify.py discard_worktree_changes` 在 `:460-461` | 记 F-R3-003 |

## 五、P1-001 闭合判定（逐字读丙，非读处置表）

丙:22① 现文：「……该三件归属候 owner 裁（决策点⑤），不代判『不欠授权』」。丙:23⑤ 现文：「**F-014 改判据：ci_gate.yaml 声明集≡`_default_immutable_files()`≡SecurityRail 实收集（factory 走 resolve 后）三者一致，不一致即红；守护集三件逐一注入写必拒，注入路径覆盖绝对／仓根相对／工作区相对三形态，均必拒（fail-closed 单测）**」。丙:40⑤ 现文：「⑤六件 immutable 归属三选一：a) 纳守护……b) 撤声明……c) 维持显名例外。」

- **主句**：一致性等式是三件里判断 F-014 的唯一主句，且写成「不一致即红」的机核形态（三集合相等），不再是行为描述。
- **删净**：`grep -c "纸面 3 件|显名不拒|零读者|落点 5"` 对三件 `-r2.md` 均 **0 命中**；原「纸面 3 件显名不拒并固化为回归用例」已不存在，「三件必拒」成了正向断言（原判据的镜像）。
- **归属**：由「改动它们不欠 owner 授权」改为「候 owner 裁（决策点⑤）」，⑤ 只列 a/b/c 三项＋各自副作用，未替 owner 选。
- **结论：P1-001 闭合。** 但闭合方式留下两处新裂缝（②以 (b) 支为既定、⑤判据在 (a)/(c) 支下不成立），定 P2 不升 P1（见 F-R3-001），因为⑤是实施前置闸，owner 裁决时该措辞必然被同步改写，卡不住执行链。

## 六、R2 的 P2×8 处置态（逐条实测，不信处置表）

| 判词 | 处置态 | 本轮实测 | 结论 |
|---|---|---|---|
| P2-001 落点编号 10 vs 11 | 已改（甲:38／丙:15／乙:29） | 甲:38「10 落点 11 锚……落点号＝表行序，落点9＝identity 行兼两项」；丙:15「落点 9（identity 行，不变文件守卫）……同落点 9（预算约束）」；乙:29 同口径 | 闭合 |
| P2-002 W2 范围漏外围件 | 部分改（补五外围） | 丙:21 已列 config.yaml／schema.py／security_rail.py／revert_on_failure_rail.py／verify.py 并挂判据号；**仍未列 factory.py 与（b 支）ci_gate.yaml** | 部分闭合→F-R3-002 |
| P2-003 97＝6＋91 累积口径 | 已改（丙:27） | 「100%（97/97＝W2⑥ 6 处＋本窗 91 处；W2 未完成时本窗按 91 计）」；实测 97＝6＋91 成立 | 闭合 |
| P2-004 「零读者」两解 | 已改（乙:7／乙:20） | 「三节**代码级零解析**」＋「文本级：factory.py:99/:245-255 全文经 sections.py:156-161 入 prompt」；「删〔改 prompt 文本，须先确认无提示词依赖〕」在卷 | 闭合 |
| P2-005 行号族漂移 | 已改（乙:7/:11/:36、丙:22） | 实测 `:40-42`（max_files 在 42）、`:35-38`（task_timeout 在 38）、`:29-33`、`schema.py:69-75`、六件目录段全列、`harness_rsi/schema.py 104 行` | 闭合 |
| P2-006 high_impact 无消费者 | 已改（丙:22③） | 「仅置 ctx.extra 标志（security_rail.py:107-115）、全仓无消费者，等同不拦截」；实测生产侧确无读取 | 闭合（措辞 P3-003） |
| P2-007 耗尽后工作树净 | 已改（丙:23④） | 「须调 rail.revert(workspace) 或 discard_worktree_changes()，用例断言耗尽后 git status --porcelain 为空（工作树净）」 | 闭合 |
| P2-008 三形态归一 | 已改（丙:23⑤） | 「绝对／仓根相对／工作区相对三形态，均必拒」 | 闭合 |
| P3-001 ImmutableFileRail 残句 | 已改（丙:22、⑤b） | 「:2 `ImmutableFileRail` 残句」显名随声明一并删；`security_rail.py:5` 佐证该 rail 已并入 | 闭合 |
| P3-002 终版无外审绑定 | 已改（三件各 1 行） | `grep -c "终版 SHA 由 R2 外审独立复核"`＝1/1/1 | 闭合 |

## 七、认可项不回退（本轮实测）

| 认可项 | 位置 | 实测 |
|---|---|---|
| 四项全量计数 | 甲:3、乙:4、丙:6 | 172／58,448／28／2,798 机读复算全中 |
| F-001～F-008 锚 | 乙:7-14 | 逐条 `git show` 命中（见四） |
| F-009／F-012 撤销留痕 | 乙:15、:18 | 撤销理由与证据在卷，F-012 侧 `async def` 0 命中复验成立 |
| 五面齐 | 丙:31 | 分支史／PR／树核验／报告面／收官宣告五项齐，并写明缺面降级「未实锚」 |
| 停线闭集 | 丙:33-34 | 三个停线点＋REJECT≥3 分派＋换引擎 handoff 均在，与票面字面一致 |
| owner 决策点 | 丙:40 | ①–④ 原样，新增⑤只列 a/b/c 与副作用，未代拍 |
| 甲表覆盖 | 甲:7-34 | 28 行对 28 md 逐一比对：无漏件、无幻件（含 member_optimizer 五件与 judge_prompt.legacy） |
| 乙 findings 自洽 | 乙:4-20 | 14 条＝4 P1＋4 P2（含 F-014）＋4 P3＋2 撤，与速览逐数相等 |
| GO 不触发实施 | 三件各 1 句 | 在卷 |

## 八、R3 新增 findings（三段式）

### F-R3-001｜P2｜W2② 的时序句以决策点⑤的 (b) 支为既定，⑤ 判据在 (a)/(c) 支下不成立

- **现象与证据**：丙:22 末段「时序上：先撤 ci_gate.yaml 的六件声明（:7-9 三行与 :2 `ImmutableFileRail` 残句；该文件属内置守护件，须 owner 当次授权），再改 factory.py:188 走 resolve 开守护——次序不可倒置」；同节 ① 已改「候 owner 裁（决策点⑤）」，丙:40⑤ 仍列 a/b/c 三选一。⑤ 判据里的「守护集三件」「声明集≡默认集」两串，只有 (b) 支成立；若 owner 选 a) 纳守护（默认集扩六件）则「先撤声明」删的是应保留的声明、且判据要按六件写；若选 c) 维持显名例外，则三集合等式恒红。
- **影响与判据**：属文书级但方向性错位——实施窗按字面执行会走错支，产出与 owner 裁定相反的改动（删掉本应保留的 IMMUTABLE 声明，恰是治理敏感件）。不升 P1 的理由：⑤ 是 W2 的硬前置，owner 裁决时该句必然同步改写；且 ② 自述改 yaml 须 owner 当次授权，实操被拦在授权点。
- **建议**：② 首句改「按决策点⑤裁定支分叉：b) 先撤声明（:7-9、:2）再 resolve；a) 不撤声明，`_default_immutable_files()`（schema.py:69-75）扩六件后 resolve；c) 维持声明，ci_gate.yaml 增显名例外清单」；⑤ 判据尾补「（a 支按六件、c 支按『声明集＝默认集∪显名例外』逐条断言）」。丙余量 1056 字，约 +80 字可容。

### F-R3-002｜P2｜W2 范围仍缺 `agents/factory.py` 与（b 支）`ci_gate.yaml`，五面齐③ 对账面会缺件

- **现象与证据**：丙:21 范围＝「五件（2,052 行）＋外围五处：resources/config.yaml（①）／auto_harness/schema.py（①）／rails/security_rail.py（⑤）／rails/revert_on_failure_rail.py（④）／stages/verify.py（④）」，无 `agents/factory.py`；而丙:22② 明写「改 factory.py:188 走 resolve」、⑤ 判据以「factory 走 resolve 后」为前置，乙:20 的 F-014 整改亦点名 `factory.py:188`。
- **影响与判据**：五面齐③「`git ls-tree` 对账窗内声明改动件」时，factory.py（及 b 支下被编辑的 ci_gate.yaml 本体）是实改件却不在范围声明内——与 R2 P2-002 同族，只差最后一件。
- **建议**：范围行补「＋ agents/factory.py（②⑤）＋（b 支）resources/ci_gate.yaml（⑤，owner 当次授权）」，或把「外围五处」改「外围七处」逐项挂判据号。

### F-R3-003｜P2｜三件锚点绑 `cfbc7678f`，该 SHA 已非本机现势，两处引用锚移位且未披露

- **现象与证据**：本机镜像 `git merge-base --is-ancestor cfbc7678f develop` rc=1；`cfbc7678f`（2026-11-06）仅 `remotes/fork/fix/p5-compression-observability` 可达；`develop`＝`5d3c830f1`（2026-12-08）。`cfbc7678f..develop` 内 `harness_rsi` 改 5 件（prompts/sections.py、rails/cancellation_rail.py、stages/verify.py、evaluator/case_runner.py、evaluator/harness_input_rail.py），py 行数 58,448→58,523。实测 `sections.py:156-161` 在 HEAD 已是 identity 段（cfbc7678f 同段才是 `## CI 门控规则` 注入）；`verify.py` 的 `discard_worktree_changes` 在 HEAD `:460-461`（乙引 `:459-462`）。乙:33 只写「实锚：cfbc7678f 只读 plumbing；票面路径本机不存在」，未披露漂移面。
- **影响与判据**：若实施窗落在现势 develop／上游，按乙的行号 `sed` 会落到错段（sections.py 现在同位置是身份段），属可返工项；机制断言（CI 门禁全文经 factory→sections 注入）仍成立，故按元数据类定 P2，不升 P1。
- **建议**：丙 W1／W2 前置步加一句「开工首动作＝按届时仓 HEAD 复锚 F-001～F-014 与甲表行号（sections.py／verify.py 已有漂移先例），机制不成立即停线上报」；或在乙:33 加注（乙余量 1 字，须同段等量删）。

### P3-003｜丙:22③「全仓无消费者」宜改「无生产消费者」

`tests/unit_tests/rsi/auto_harness/rails/test_immutable_file_rail.py:94` 有 `assert ctx.extra.get("high_impact") is True`——单测读该标志，生产侧确无消费者，「等同不拦截」的定性不受影响，只措辞需准。

### P3-004｜乙:10 F-004 的尾界多 2 行

「deterministic body :210-276」实测函数体止于 `:274`（`:275-276` 为空行）。无实质影响。

## 九、体量与入库适配（要素五.5／五.6）

- **甲 3999／4000**：本轮 +8 字（落点映射句＋P3-002 行），同件删首段冗词抵消。实测 28 行表、57／61 两口径、10 落点／11 锚、6＋2 文档态、28 md／2798 行全部在卷，未为压字数丢锚。
- **乙 4999／5000**：+2 字，压掉的是派生注（≈10.4 天）与自证算术括号；14 条 findings 的**全部文件:行号锚逐条比对仍在**（见四），未丢条。
- **丙 4944／6000**：+593 字，主要落在 A1／A3／A4 判据与⑤，余量 1056，是本轮唯一有字面空间的件——F-R3-001／002 的修订落在丙，不受体量约束。三件均已到 1 字余量的甲/乙**不宜再动**，C3 若改乙须等量删或改落丙。
- **入库适配**：三件可作 OJW-QH1 设计批产物归档，owner 决策点①–⑤可并行裁决；「GO 不触发实施」语义三件各有一句，与票面【性质】一致。唯一入仓前置是 C1–C3 三条文书修订（可在写《OJW-QH1-IMPL 启动提示词》前一次落地，不需新开 r4 文件，就地修订＋处置表续记＋重算 SHA）。红线④的五面齐对**设计批本体**不适用（无提交/PR 面），丙:31 已按实施窗定义，引用口径正确。

## 十、放行条件与下一步行动计划

### 10.1 GO 必填四项

- **放行范围**：甲/乙/丙三件（上述 SHA）作为设计批产物入库归档＋owner 决策点①–⑤并行；**不覆盖任何实施动作**（GO 不触发实施，W1..WN 须 owner 另开票）。
- **残留项清单**：P1＝0；P2＝R2 的 8 条全部处置（六节）＋本轮新增 3 条（F-R3-001／002／003，均文书级，处置时点＝写启动提示词前）；P3＝2 条 advisory（P3-003／004）。
- **canary／回滚**：设计批无码可 canary；入库只写 `~/project/report/`。若 C1–C3 修订使甲/乙超红（余 1 字），按「拆文件」回退到本笔记绑定的 SHA，禁压字丢锚。
- **证据边界**：直接核源码（`git show cfbc7678f` 等只读命令），未执行 UT（owner 纪律默认不跑），未联网检索（平台禁用＋发现型不可用）。三件之外的历史件（R1 旧版、momus delta）未重读全文，仅按 R2 判词引用。

### 10.2 条件（实施批能逐条兑现的动作）

- **C1**：丙:22② 加⑤分叉句、丙:23⑤ 判据补 a/c 支形态（F-R3-001）。可验证：`grep -n "按决策点⑤裁定支分叉"` 与「声明集＝默认集∪显名例外」命中。
- **C2**：丙:21 范围补 `agents/factory.py`（②⑤）与（b 支）`resources/ci_gate.yaml`（⑤）（F-R3-002）。可验证：范围行 grep 到两件且各挂判据号；五面齐③ 实改件清单与范围逐件相等。
- **C3**：丙 W1/W2 前置步加「开工首动作按届时 HEAD 复锚」（F-R3-003）；或乙:33 等量改写。可验证：W1 前置步 grep 到「复锚」；实施窗交付首件含复锚留痕（列 5 件漂移文件的现势行号）。
- **C4**：甲/乙维持 1 字余量内不再扩写；任何修订先 `wc -m`，超红即改落丙或拆文件。

### 10.3 三层行动计划

1. **设计层**：只动丙两处（②分叉句、范围行）＋一处前置步（复锚），约 +120 字，余量 1056 足够；改后重算三件 SHA，写入 10.4 的交付锚。
2. **开发层**：实施批（另票）W2 开工前必须先取 owner 在⑤的裁定（决定 ② 走哪支、`_default_immutable_files()` 是否扩六件）；W1 前置「落点×既有件覆盖矩阵」带「rail 是否 factory 实例化」列（现文已在卷，security_rail 实例化/清单空载、budget_rail 仅导出两项已实测成立）；范围声明与实改件逐件对齐；开工首动作复锚。
3. **测试层**：本批不跑 UT。实施批按各窗判据建 fail-closed 用例：坏样例必拒、耗尽后 `git status --porcelain` 为空、三形态路径均必拦、checklist 由验证事实驱动（未验证不产 `[x]`）。
4. **交付与门禁回显**：三件新 SHA＋C1–C3 的 grep 回显＋《OJW-QH1-IMPL 启动提示词》（含三件路径/SHA/本笔记锚），到停线点①止步。

### 10.4 放行条件映射表

| 放行条件 | 对应动作 | 验证方式 |
|---|---|---|
| P0＝0 | 本轮无 P0 | 四节核验表全采纳 |
| P1＝0 | P1-001 闭合（A1 兑现） | 五节逐字＋`grep` 旧判据 0 命中 |
| P2 逐条有处置态 | R2 八条全处置；新增三条给处方 | 六节表＋八节三段式 |
| 判据可执行 | ⑤三集合等式＋三形态＋工作树净＋97 口径 | 丙:23／:27 字面可 grep、可单测 |
| 锚点可追溯 | F-001～F-014 逐条 git show 命中 | 四节表；C3 补现势复锚 |
| 体量红线 | 3999／4999／4944，无丢锚 | `wc -m`＋四节锚清点 |
| 入库适配 | 三件＋决策点①–⑤并行 | 九节；C1–C3 落地后即可归档 |

### 10.5 判定分支

继续（GO(有条件)）。吸收 C1–C3 → 写 IMPL 启动提示词 → 停线候 owner 触发；不需上报，不需换引擎。若 owner 在⑤选 a) 或 c)，C1 的分叉句与⑤判据须按裁定支改写后再开 W2；若选 b)，现文路径即可执行。

## 证据边界

- 直接执行了代码级核验（只读 `git show`／`ls-tree`／`grep`／`archive|wc`），未执行 UT，未改任何仓与工作树，未联网检索。
- 被审三件与证据目录只读；本笔记与本轮意见只以 findings 形产出，写面仅 `~/project/report/review-notes/`。
- 三件对象以本笔记第一节 SHA 为准；若后续修订，旧结论作废，须重锁重审。

VERDICT: GO(有条件)
