# OJW-QH1-C｜PR harness 子树质量加固·oop 母纲骨架（闲时任务设计）｜R2 外审吸收版

形制注：fmm 域 oop 母纲原件本机未定位到（`.omo` 三层内无母纲正文本体），本骨架按票面丙节规定结构（母纲目标→窗次切分→每窗验收判据→停线闭集）编制，实施批开票时若取到 fmm 原件再对齐形制。衔接件：甲《ojw-qh1-md2h-盘点册》＋乙《ojw-qh1-代码检视报告》（路径与 SHA 见 S4 停线回传）。GO 语义：本骨架 GO 不触发实施，各窗启动须 owner 另行开票。

## 母纲目标
把 `rsi/harness_rsi/`（172 py／58,448 行，实锚 cfbc7678f）的**声明面与实现面脱钩收敛为零漂移**：
1. 甲册 57 条可转换条款中首批 10 落点落为 checker／CI 门／stage 规则（提示词正文保持 prompt 态）；
2. 乙报告 P1×4 全清（F-001 预算配置失联／F-002 revert 无实现／F-003 CI 门空变更直通／F-004 checklist 强制全勾）＋F-014 immutable 护栏空载（P0-1 指定改写），P2 随窗吸收；
3. 其余 167 件模式面整改（97 处 except Exception 补归因码等）按抽检结论推进。
不做范围：提示词正文转码（票面红线）；向 atomgit 上游推分支/PR（迁移副本，红线⑦）。

## 窗次切分（与甲乙产物衔接；只列骨架，窗次任务书归实现批另票）

**W1｜盘点册首批落点实施**（甲→码）
- 前置步（吸收 oracle O-04/O-05）：先产出「落点×既有件覆盖矩阵」——十落点逐个对账 runtime_extension_static_checks.py（280）／security_rail／budget_rail／ci_gate_runner／gitcode_pr_template／commit_scope 既有接线；**表必带「rail 是否被 factory 实例化」核对列**：落点 9（identity 行，不变文件守卫）＝security_rail 已实例化但 immutable 清单空载（F-014），缺口在清单治理；同落点 9（预算约束）＝budget_rail 仅导出、未被 factory 实例化，缺口＝接线 BudgetRail 或显名弃用（时钟面现有 orchestrator SessionBudgetController＋pipeline should_stop 已覆盖）。禁按「rail 在册」判无缺口，禁重复建门；矩阵落盘后方开工。
- 范围：甲册 P0+P1 十落点中经矩阵确认的真缺口（verify_ext 族 checker、plan 族 checker、范围守卫、design schema、pr 勾选真实性校验、验证级别映射、commit 范围、双源对账等）。
- 依赖注记（吸收 oracle O-06，挂 owner 决策点②）：其中「预算约束／plan 守卫」以 F-001 修复为前置（乙对账章）。**票面主序（W1→W2）与「F-001 微切片先行」互斥**：后者即调整窗序，二者不可并选——按 owner 决策点②裁定（②原议题「P1 是否随首批整改」在此具象为三选一：a) W2 先行只修 F-001 再回 W1；b) W1 先做与预算无关落点；c) P1 全留后批，W1 只落盘点册落点）。骨架默认按票面主序，落点级依赖在窗次任务书内以 TDD 假门（先红后绿）消化，不改动窗序。
- 验收判据：①真缺口落点各有落码＋单测，fail-closed 注入测试可证（坏样例必拒）；②双源对账 checker 上线，SKILL↔prompts 镜像零漂移或漂移显名；③覆盖矩阵在卷且每个「不实施」落点带既有件证据；④提示词正文 diff 为零（票面【方法面】甲「提示词面特别纪律」，非红线①；红线①＝设计期只读目标仓）；⑤五面齐。

**W2｜PR 链五件深检整改**（乙→码）
- 范围：五件（publish_pr 573／ci_gate_runner 1090／gitcode_pr_template 137／fix_loop 136／session_budget 116，共 2,052 行）P1×4＋F-014＋P2×3（F-005/F-006/F-007）＋P3（F-008/F-010）＋外围五处：resources/config.yaml（①）／auto_harness/schema.py（①）／rails/security_rail.py（⑤）／rails/revert_on_failure_rail.py（④）／stages/verify.py（④）。
- IMMUTABLE 约束（按 P0-1 重写：谁真在守护、谁只是纸面）：①**纸面**——agent.py／orchestrator.py／fix_loop.py 只出现在 ci_gate.yaml:4-10 的六件表里，该表代码级零解析（ci_gate_runner.py:170-176 只取 ci_gates；全文经 factory.py:99/:245-255 → sections.py:156-161 注入 system prompt，文本级可达），该三件归属候 owner 裁（决策点⑤），不代判「不欠授权」；②**真守护意向件**——内置三件 identity.md／ci_gate.yaml／prompt_security_rail.py（schema.py:69-75 `_default_immutable_files()`），默认态同样空载：factory.py:187-190 传原始 `config.immutable_files`、不走 `resolve_immutable_files()`（schema.py:618-622），config.yaml:24-26 只是注释示例 → 默认 `[]`；③现实守护为零：high_impact_prefixes 仅置 ctx.extra 标志（security_rail.py:107-115）、全仓无消费者，等同不拦截。时序上：先撤 ci_gate.yaml 的六件声明（:7-9 三行与 :2 `ImmutableFileRail` 残句；该文件属内置守护件，须 owner 当次授权），再改 factory.py:188 走 resolve 开守护——次序不可倒置，否则守护生效后改 yaml 会被自身护栏拦下。identity.md 属该三件、改动按其语义走 owner 报备。
- 验收判据：①F-001 单源落 config.yaml（:45/:49）且有 budget 缺失/非法值告警测试；②F-003 后 git 故障注入必 fail-closed；③F-004 后 checklist 勾选态由验证事实驱动（注入「未验证」样例不产 [x]）；④F-002 以接线 revert_on_failure_rail.py／复用 verify.py:459-462 先例方式兑现或显名删除配置；耗尽分支须调 `rail.revert(workspace)` 或 `discard_worktree_changes()`，用例断言耗尽后 `git status --porcelain` 为空（工作树净）；⑤**F-014 改判据：ci_gate.yaml 声明集≡`_default_immutable_files()`≡SecurityRail 实收集（factory 走 resolve 后）三者一致，不一致即红；守护集三件逐一注入写必拒，注入路径覆盖绝对／仓根相对／工作区相对三形态，均必拒（fail-closed 单测）**；⑥五件内 except Exception 样本全补归因码；⑦既有门语义回归：run() 合取、空门集 fail-closed 不回退。

**WN｜其余子树抽检整改**（乙模式面→码）
- 范围：167 件非深检件的 9 类模式扫描收敛（97 处 except Exception 归因码补齐、F-013 clean_shell 语义核验）；F-009/F-012 已撤销不列（吸收内审）；merge/verify 等已确认一致面不动。
- 验收判据（数值门，吸收 momus M-09）：①9 类扫描重跑——0 命中类（裸 except／eval/exec／http 明文／密钥）保持 0；except Exception 归因码覆盖率 100%（97/97＝W2⑥ 6 处＋本窗 91 处；W2 未完成时本窗按 91 计），残量＝经显名豁免清单（逐条带理由）；②F-013 给出成立/不成立结论；③抽检覆盖率披露（件级清单归窗次任务书）。
- 切分依据（owner 决策点③证据面）：按五件切窗＝2,052 行深整改窗；按 stages 切窗＝11 stage 均摊；按转化项切窗＝57 条款逐项。票面已定甲→W1／五件→W2／其余→WN 主轴，粒度微调（三选项）不代拍。

## 每窗通用验收判据（五面齐，缺任一面降级「未实锚」）
1. 分支史全量：`git log` 窗内提交逐个可溯；2. PR 全量：开出/合入 PR 号实锚（或显名「本窗无 PR」）；3. main/develop 树文件级核验：`git ls-tree` 对账窗内声明改动件；4. 报告面探测：批报告含 R1 判词；5. 收官宣告：ledger 三件（批报告＋交接＋下批提示词）齐。

## 停线闭集（沿全局停线纪律，窗内禁另立停线点）
①首轮送审后（产物落盘＋路径＋SHA256 回传）；②实施链三件齐（批报告含 R1 判词＋交接文档＋下批提示词）；③paper-work 收口（连续 ≥5 轮 REJECT 且末轮只剩文书类）；REJECT≥3 轮按最新意见分派：只剩文书→T_OWNER_DECISION 回 owner，还有真问题→继续整改不停线。评审引擎：R2+ 按全局 AGENTS.md 正典派单；**同引擎连 3 轮 REJECT 换引擎并 handoff 上报**（票面字面）；通道不通停线上报，禁换模型凑数——换引擎≠换模型，两条并存不互斥。

## 落库形态（owner 决策点④，两态互斥显名）
本仓为上游开源仓迁移副本：**a 态**本地 fork 分支落码——W1..WN 按窗执行，各窗 PR 到本地 fork（禁推 atomgit），五面齐照常适用；**b 态**仅报告不落码——甲乙产物即终态，**W1..WN 不开工**（无实施窗；窗次骨架封存备 owner 后续启用），「PR 全量」一面随之不适用。两态互斥不存在兼容形态（吸收 oracle O-07），由 owner 在④二选一。

## owner 决策点挂接（只列选项与证据，不代拍）
①盘点册首批范围（全转 57 条 vs 只验证/提交判据 vs 只高收益 10 落点）；②P1 以上是否随首批一并整改——三选一：a) W2 先行只修 F-001 再回 W1；b) W1 先做与预算无关落点；c) P1 全留后批、W1 只落盘点册落点；③窗次粒度（五件 vs stages vs 转化项）；④落库形态（fork 分支落码 vs 仅报告不落码＝不开工窗）；⑤六件 immutable 归属三选一：a) 纳守护（默认集扩到六件，副作用＝W2④ 改 fix_loop 前须先拿 owner 放行）；b) 撤声明（守护维持三件，删 ci_gate.yaml:7-9 三行与 :2 的 ImmutableFileRail 残句）；c) 维持显名例外。

终版 SHA 由 R2 外审独立复核（内审 delta 绑点改前 SHA）。
字符数：4944
