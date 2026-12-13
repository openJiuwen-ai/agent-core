# OJW-QH1 plan R1 外审笔记｜设计批三件套（盘点册／代码检视报告／oop 母纲）

审者臂：doubao（doubao CLI 会话，本回合实执行）。轮次：plan R1（首轮外审）。时间基准：2026-12-13（UTC+8）。
SOP：`~/.claude/skills/review-sop/SKILL.md` 全链执行；私有槽 `REVIEW_HARNESS_HOME=/home/nawenyu/.omo/review-slots/ojw-qh1-r1`。

## 一、本次审核对象（对象卡）

| 文件（`/home/nawenyu/project/report/plans/`） | SHA256 | wc -m 实测／红线 | H1 |
|---|---|---|---|
| ojw-qh1-md2h-盘点册.md | 3e5f9c4854f5ea036d9df4b0a7af4d32e3c385b7a712c54d46c0619d63af1868 | **3870**／4000 | OJW-QH1-A｜MD2H 可转换盘点册｜R1.1 |
| ojw-qh1-代码检视报告.md | 72bcb0f52e519b4aad6024c73f208d21204e18619ac603e2b0a42fd57436c356 | **4778**／5000 | OJW-QH1-B｜代码检视报告（实锚 cfbc7678f）｜R1.1 |
| ojw-qh1-oop母纲设计.md | 090ba1505989c14bd693405a3fdcded2ede99fb267302b3eba5a8e36f42ad52c | **3374**／6000 | OJW-QH1-C｜oop 母纲骨架｜R1.1 |

- 文档类型：设计批（只产方案，不产码、不动 git、不提 PR）。
- 被审子树只读实锚：`/home/nawenyu/dev/openjiuwen-pr-harness` @ `cfbc7678f`（全程 `git show cfbc7678f:<path>`／`git grep`／`git ls-tree`，未 checkout、未改仓、未碰工作树）。
- 票原件：`/home/nawenyu/.hermes/cache/scratch/zcode提示词-OJW-QH1-openjiuwen-pr-harness质量加固-2026-12-13.md`（57 行，全文读）。
- 派发时现势 HEAD：分支 pr-harness，`git status --porcelain` 空（只读核验，未写入）。

## 二、编制链五步核验（要点 1）

| 步 | 要求 | 实测 | 判 |
|---|---|---|---|
| 1 落盘双位 | plans/ 三件＋evidence/ 证据 | 三件在 plans/；evidence/ojw-qh1/ 共 20 件（s0×3、s1-extract×6、s2-scan-a1..a9、handoff、s4-selfcheck×2），最大 174 行≤200 | 过 |
| 2 三环内审 | 三笔记在卷且各带 VERDICT | momus:54／oracle:29／plan_review:70 均为 `VERDICT: GO(有条件)` | 过（形式）；终版失鲜见 P2-6 |
| 3 validator／等价自检 | 显名申报 | handoff:35／:42 显名「validator 真入口被 PreToolUse 钩子拦→等价机械自检」；s4-selfcheck-r1（七项 1 缺口）→r2（八项 fail=0） | 过（申报在卷，未虚报） |
| 4 自审 GO | 笔记在卷 | selfrev-ojw-qh1-plan-20261213.md:46 `VERDICT: GO`，含 19 行处置表 | 过 |
| 5 外审 | 本轮 | 本笔记 | — |

结论：**五步链不缺环**，不构成 REJECT 依据。缺环以外的实质问题见下。

## 三、实锚抽检（要点 2／3，逐条机读复核）

全量计数（`git ls-tree -r` × `git show|wc -l`）：**172 py／58,448 行／28 md／2,798 行**，逐值全中；28 件逐件行数与 `s0-md-inventory.txt` **28/28 全中**，无截断、无漏件。

盘点册抽检（≥5，实锚全中）：
1. `skills/verify_ext/SKILL.md:197`「最多修复 3 轮」— 原文在。
2. `prompts/plan.md`：L28 仅 1 任务／L29 ≤3 源文件／L32-34 依赖合并禁链式／L38-39 docs 白名单＋rsi 黑名单 — 逐句在。
3. `skills/commit/SKILL.md:27-31`（bash_tool 提交／不混 preexisting_dirty／不提交任务外／显式路径 add）— 在。
4. `prompts/identity.md:47-51`（≤3 源文件／≤3 task／CI 全过才 PR／失败 revert）— 在。
5. `skills/verify/SKILL.md:20-25` 级别映射表＋`:66-68` CI 三判据 — 在。
6. `prompts/pr_draft.md:9-14` body 严格=模板填充＋`/kind` 枚举 — 在。
7. 既有机制面文件全部实际存在：`runtime_extension_static_checks.py`(280 行，甲/乙已用实名)、`commit_scope.py`、`edit_scope.py`、`budget_rail.py`、`security_rail.py`。

检视报告抽检（≥4）：
1. **F-001 锚全中**：`ci_gate.yaml:35-36`=`session_budget:`／`wall_clock_secs: 3600`；`auto_harness/schema.py:718-721` 读 `data["budget"]["session_secs"]`；`:450` `session_budget_secs: float = 900000.0`；`:452-453` task/model timeout `300000.0`。**但机制归因错**（P1-1）。
2. **F-003 全中**：`ci_gate_runner.py:462` `return []`；`:176` 同型；`:772-773`／`:867-868` 空表 `passed=True`＋「No files to check」。
3. **F-004 全中**：`publish_pr.py:160-198`（:183 强改 `[x]`、:194 缺项补 `[x]`）；`:210-276` deterministic body `:271-273` 硬 `[x]`；条目表 `:41-42`。
4. **F-006 全中**：`fix_loop.py:90` `agent_fixer(errors)` vs `:125` `error_log.append(...evaluator rejected)`／`:128` `agent_fixer("evaluator rejected")`，评审意见确实不透传。
5. **F-008／F-011／F-013 成立**：`gitcode_pr_template.py:27` `_FALLBACK_SUFFIXES=(".zh-CN.md",".en","")`、`:42` 默认 `.zh-CN.md`、`:55` `removesuffix(".md")`；`except Exception` 全树 **97**；`evaluator/case_backend.py:185` `clean_shell=True`。
6. 覆盖率算术自洽：573−112=461（80%）／174+121+139+118=552（51%）。
7. 证据链卫生到位：a1/a4/a7/a9 均带「模式＋空命中留痕非漏采」，a2=97 行，破碎事故件已删。
8. 「无裸 except／eval／exec／os.system」实测成立：`\beval\(`／`\bexec\(`／`os\.system\(` 在子树命中 0，禁调用清单里只有裸字符串 `"eval"`／`"exec"`（`member_optimizer/verification.py:109-114`）。

## 四、Findings

### P0（阻塞，1 条）

**P0-1｜immutable 护栏默认空载：declared≠enforced，而报告/母纲把它记成「已接线／单源化即完」**
- 现象与证据（全部 cfbc7678f 实锚）：
  - `schema.py:482` `immutable_files: List[str] = field(default_factory=list)`；`:618-622` `resolve_immutable_files()` 有「空则回退内置 3 件」的回退逻辑。
  - 装配端 `agents/factory.py:187-190` `SecurityRail(immutable_files=config.immutable_files, ...)` —— **传的是原始字段，不走 resolve**。`resolve_immutable_files()` 全树唯一消费者是 `:628 build_project_profile()`，而 `ProjectProfile.immutable_files`（`schema.py:341-347`）**零消费者**。
  - `resources/config.yaml:24-26` 的 `immutable_files` 是注释示例；loader 只在 `:675-676` 读顶层 `immutable_files` 键。bootstrap 即原样拷贝该模板（`schema.py:39` `_CONFIG_TEMPLATE=resources/config.yaml`；`:831-841` write_text）→ 默认配置下 `config.immutable_files == []`。
  - `ci_gate.yaml:4-10` 六件**零读者**：`ci_gate_runner.py:170-176` 只取 `data["ci_gates"]`。
  - `rails/security_rail.py:73` `self._immutable = list(immutable_files or [])`；`:96-105` 列表空即不拦。唯一还在生效的是 `high_impact_prefixes`（`openjiuwen/core/`）。
  - 交叉核对：`rails/__init__.py` 导出 7 个 rail，factory 只实例化 `SecurityRail`（可选 `EditSafetyRail`）；`BudgetRail`／`CancellationRail`／`RevertOnFailureRail` 均未接线。
- 影响与判据：默认运行态下 identity.md／ci_gate.yaml／prompt_security_rail.py **三者都没有护栏**，agent.py／orchestrator.py／fix_loop.py 更是既无护栏也无读取（不是乙 F-014 写的「实护未声明」，而是**实为零守护**）。因此 ①乙 F-014 的定性与处方（「以 yaml 为源单源化」）都没锚生效链；②母纲 W2 ⑤「F-014 三方清单单源化」可以在护栏仍全空的情况下通过 —— 属「验收判据可在目标属性未达成时判过」＝错误放行，判 P0。
- 处方（编号见行动计划 A1）：F-014 重写为「护栏空载」族（点名 factory:188 未走 resolve＋resolve 唯一消费者是死 profile）；W2 ⑤ 改「注入写 immutable 件必拒」的 fail-closed 用例；单源化落点定在「装配端改走 resolve 或 loader 回填默认」。附带待核：`_matches_any(file_path, patterns)`（`:159+`）对 agent 绝对路径 vs 仓相对 pattern 的匹配语义需在实施窗实测，否则即便清单非空也可能不命中（不影响本 P0 定性）。

### P1（阻塞，2 条，均有可执行整改路径）

**P1-1｜F-001 配置单源误判，处方方向倒置**
- 现象与证据：真值链是 `load_auto_harness_config(config_path)`（`schema.py:767`）读**主配置**（模板 `resources/config.yaml`），`resources/config.yaml:44-49` 给 `budget.session_secs: 900000`／`max_tasks_per_session: 5`；`ci_gate.yaml` 只被 `ci_gate_runner` 读 `ci_gates`。故「ci_gate.yaml 的 session_budget/task_constraints 三节零读者」成立（与 F-001 标题同向），但「键错位→3600 永不入载」的因果链错：3600 不入载不是「键名写错」，而是**这份文件根本不在配置读链上**；实际生效预算是 config.yaml 的 900000（≈10.4 天），所以「时钟面惰性」结论对、归因错。
- 影响与判据：F-001 处方「统一以 ci_gate.yaml 为源改 schema 加载端」会把运行时预算源改成一份 **immutable 的 CI 规则文件**（ci_gate.yaml 在 yaml 六件里），既让预算调参必须走 owner 解登记，又会让 config.yaml 的 900000 继续在原路径生效；母纲 W2 验收①「F-001 配置键统一」会按这个错源判过。附带：F-007 的「默认 10」也不准（模板生效值是 5，三处 3／5／10 才是全貌）。
- 处方（A2）：单源维持 config.yaml；`resources/config.yaml:45` 900000→3600、`:49` 5→3（或显名 owner 口径）；`ci_gate.yaml:33/35-42` 死节二选一（删／显名「文档性默认、零读者」，改它触 immutable，挂 owner）；schema 只补「budget 节缺失或非法值告警」。F-001 正文改写为「ci_gate.yaml 三节零读者＋config.yaml 默认过宽＋F-005 同根」，F-007 补 5。

**P1-2｜正面确认「budget_rail 已接线」不实，落点 9 缺口判定偏轻**
- 现象与证据：`rails/budget_rail.py` 仅在 `rails/__init__.py:6/33` 导出，全树无 `BudgetRail(` 实例化（factory:179-194 列表只有 SysOperation/Context/Lsp/Experience/Security）。真实时钟门在 `orchestrator.py:139-143` 构造的 `SessionBudgetController` ＋ `pipelines/meta_evolve_pipeline.py:178`／`extended_evolve_pipeline.py:328` 的 `should_stop`。
- 影响与判据：乙「正面确认（不整改）」把未接线的 rail 记为已接线；甲落点 9「预算约束」与母纲 W1「落点 5/9 已有 rail 在册，只做缺口补强」因此少算一项缺口（**接线本身**）。实施批照此会判「无缺口」，预算护栏仍不生效。
- 处方（A3）：乙撤该半句／改「budget_rail 未接线（仅导出）」；乙对账章与母纲 W1 覆盖矩阵增设一列「rail 是否被 factory 实例化」，落点 9 缺口＝接线 BudgetRail 或显名弃用（并说明现有 pipeline 侧 should_stop 已覆盖时钟面的结论）。

### P2（登记级，7 条，不单独阻塞）

- **P2-1** 乙速览计数与分项不符：称「5×P3」，实为 F-008／F-010／F-011／F-013＝**4×P3**（4+4+5+2=15≠14 条）。selfrev:41 写的是「P1×4/P2×4/P3×4」并自称「自洽」——机械自检没覆盖速览行。处方：速览改 4×P3；自检增「速览计数×逐条定级」对账项。
- **P2-2** 甲路径基座自述错：L3 称「路径均相对 rsi/harness_rsi/」，但表内 11 行 `prompts/*`＋10 行 `skills/*`（共 21/28）实际在 `auto_harness/` 下；按字面打开 21 件全扑空。处方：表头改「prompts/skills 前缀＝auto_harness/，member…＝member_optimizer/agents/prompts/」（票面本身也用同一缩写，属继承，不算杜撰）。
- **P2-3** 母纲 W2 IMMUTABLE 段点名错、漏件：说「fix_loop.py 与 ci_gate.yaml 在 immutable 清单，改动须先解登记再动码」——fix_loop.py 只在死清单里（实际不受守护），照此会白等一次 owner 授权；而 F-014 整改真要动的 **identity.md 在默认守护集内**却没列。处方：按 P0-1 结论重写该段（谁真在守护集、谁只是纸面）。
- **P2-4** 甲 57 条款「复算路径＝按逐件表条款列逐行计」不可机械执行：逐行计＝28≠57（一行含多条款）。处方：改「条款列按「；」分句计」并给计数式，或降级为「判定值·不可机械复算」。
- **P2-5** 母纲 owner 决策点② 选项面收窄：票面②＝「P1 以上是否随首批一并整改」（是/否），母纲 L17/L40 具象为「窗序 a/b」，两支都含 P1 整改＝预判了「是」。处方：补 c)「P1 全留后批，W1 只落盘点册落点」，三选一。
- **P2-6** 终版失鲜：三环笔记绑的是旧版 SHA（甲 dba257f6／乙 3770833a／丙 c38405c1），终版 3e5f9c48／72bcb0f5／090ba150 未经任一语义环复看（乙从 3615→4778 字、新增 F-014、撤两条）。处置：R2 送审前由 momus 对终版做 delta 复核，或本轮吸收后同步补一轮，并在笔记绑终版 SHA。
- **P2-7** 母纲停线闭集引擎条款与票面字面不一致：票面「同引擎连 3 轮 REJECT 换引擎并 handoff 上报」，母纲写成「评审引擎准入沿全局正典（双精度两腿豆包 CLI，通道不通停线上报禁换模型凑数）」，既没承接轮换规则，「禁换模型」与「换引擎」也易读成互斥。处方：照票面字面承接轮换句。

### P3（建议级，4 条）

- **P3-1** 乙正面确认 `:178-184` 不支撑「空门集 fail-closed」（该段是 `_match_gates`）；实锚 `:1068-1073`（空门集 `passed=False`）＋`:1079`（严格合取）。改锚即可。
- **P3-2** 乙引用缺目录段：`publish_pr.py` 实为 `stages/publish_pr.py`；`ci_gate.yaml` 实为 `auto_harness/resources/ci_gate.yaml`（M-04 只修了 schema.py）。
- **P3-3** 母纲 W1 验收④「提示词正文 diff 为零（红线①）」引用错标：该纪律属票面【方法面】甲的提示词面特别纪律，红线①是「设计期只读目标仓」。
- **P3-4** 乙 F-004「硬编码 `/kind bug`」措辞略强：实为 `draft.kind or "bug"` 默认（`:206`），只在 draft 缺 kind 时落 bug。

## 五、本轮认可项（整改不得回退）

- 四项全量计数（172／58,448／28／2,798）与 28 件逐行数全部机读可复算，禁改口径。
- F-001～F-008 八条 findings 的行号锚**全部实测命中**，F-003／F-004／F-006 的定性与「声明—实现脱钩」主题成立；F-009／F-012 的撤销方向正确（复验成立）。
- 盘点数三计数与「6＋2 文档态」表内可溯；「先对账既有机制面再新建」的前置纪律（含 W1 覆盖矩阵前置步）是本批最有价值的结构决策，保留。
- 母纲五面齐、停线闭集、owner 四决策点挂接形式完整；W1/W2/WN 的范围—验收—依赖骨架可执行。
- 证据链卫生（0 命中留痕、a7 重跑留痕）达到可复现要求。

## 六、历史整合与外部检索

- 历史：本轮为首轮外审，无上轮外审结论；三环内审＋自审仅作背景，已按「禁因内审已过放松」独立复核，并发现内审未覆盖的新面（P0-1／P1-1／P1-2 全部未被三环点出；momus M-02 的「实护未声明」定性亦需一并撤回）。
- 外部检索：**不适用**。本批为仓内机制面加固，无第三方框架/库依赖；事实源＝cfbc7678f 只读 plumbing。记证据边界，不引外部先例。

## 七、下一步行动计划

0. **总体路线**：三件做一轮定点修订（不动骨架、不重开批次）→ R2 外审（可同引擎，但须绑终版 SHA）→ GO(有条件) 才写 IMPL 启动提示词。出口判据：P0=0、P1=0、P2 逐条有处置态。

1. **A1（修 P0-1，乙＋丙）**：乙 F-014 改题为「immutable 护栏空载」，证据补 `schema.py:482/618-622`、`factory.py:187-190`、`config.yaml:24-26`、`security_rail.py:73/96-105`；丙 W2 ⑤ 判据改「SecurityRail 实收清单非空＋六件逐一注入写必拒（fail-closed 单测）」；丙 W2 IMMUTABLE 段重写。落码建议（实现批）：`factory.py:188` 改 `immutable_files=config.resolve_immutable_files()`，并给 `_matches_any` 补一条「abs 路径→repo 相对」归一。

2. **A2（修 P1-1，乙）**：F-001 整段重写为「ci_gate.yaml 三节零读者＋config.yaml 默认 900000/5 过宽」；处方改「单源＝config.yaml，改 `resources/config.yaml:45/:49`，ci_gate.yaml 死节二选一（触 immutable 挂 owner）」；F-007 补生效值 5。

3. **A3（修 P1-2，乙＋甲＋丙）**：乙正面确认删 budget_rail／改「未接线」；乙对账章、甲落点 9、丙 W1 覆盖矩阵统一加「rail 是否被 factory 实例化」核对列。

4. **A4（P2 随手，甲/乙/丙）**：P2-1 速览改 4×P3；P2-2 甲表头补前缀；P2-4 甲 57 计数式；P2-5 丙② 补「否」支；P2-7 丙停线句照票面；P2-3 随 A1；P2-6 R2 前补 delta 复核。

5. **A5（P3 顺手）**：P3-1 改锚、P3-2 补目录段、P3-3 改引用、P3-4 收措辞。三件体量红线须守（甲余量 130 字、乙 222 字、丙 2626 字；A2 属乙加字，建议同段删冗）。

6. **测试层**：本批不跑 UT（设计批，且 owner 纪律默认不跑）。R2 只核三件文本与锚点，机械面复用 selfcheck 脚本。

7. **放行条件映射**：
   - P0 清零 ← A1（乙 F-014 改写＋丙 W2 ⑤ 判据改）
   - P1 清零 ← A2＋A3
   - 计数自洽 ← P2-1
   - 路径可执行 ← P2-2／P3-2
   - 决策面完整 ← P2-5
   - 证据绑终版 ← P2-6

## 八、证据边界

- 直接执行：对 cfbc7678f 做了只读 plumbing 复核（git show／git grep／git ls-tree／wc），**未跑任何 UT、未 checkout、未改仓、未碰工作树**；对 P0-1 的最终结论设边界：若宿主 `~/.openjiuwen/auto_harness/config.yaml` 显式写了 `immutable_files`，则守护集非空；模板（bootstrap 默认）路径下为空——本笔记按模板路径定级。
- 未复核项：`_matches_any` 的路径归一语义（列入实施窗实测）；三件产物本身未做任何修改（审者只读）。

VERDICT: REJECT
