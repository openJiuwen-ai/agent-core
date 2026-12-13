# momus R1｜OJW-QH1｜2026-12-13T10:14:08Z

审者：momus（对抗评审/怀疑者，独立子智能体，本 transcript 独立）。
对象：三件设计产物（盘点册/检视报告/母纲）。实锚：git 对象 cfbc7678f 只读 plumbing，全程 `git show cfbc7678f:<path>`＋`git grep`／`git ls-tree` 机读复核，未触碰工作树。证据目录与三件原文均未改动。

## 对抗手法与覆盖面
- 计数断言全量复算（git ls-tree -r × wc）：172 py／58,448 行／28 md／2,798 行／非 py 非 md 4 件——**全中**。
- 盘点册抽验 12 文件约 33 处行号断言（verify_ext 18-35/138-151/197；plan.md 28-39；implement 38-40/72-74；commit 27-31；identity 29-33/47-51；pr_draft 9-14/33；verify 20-25/66-68；design_ext 168-175/199-209；evaluate 14-21；mechanism_attribution 10-14/205-209；implement_ext 130-139/188-198）——**零错位**。
- 检视报告 13 条 findings 逐条机读核对（ci_gate.yaml 全文、schema.py、ci_gate_runner、publish_pr、fix_loop、gitcode_pr_template、swebench_runtime、identity、merge、verify）＋正面确认逐项复核。
- 证据目录逐文件清点＋python 全量对照盘点册表格。

## Findings

**M-01｜高（假阳性 finding）｜ojw-qh1-代码检视报告.md:15（F-009）**
F-009 称「evaluator/swebench_runtime.py:125 模块级 print(json.dumps(links))＝调试残留」。机读证伪：该行位于 L110 `script = """\` 至 L126 `"""` 的**三引号字符串模板内**（容器侧脚本），经 L131-135 `docker exec <container> python -c script` 执行，其 stdout 被 L137 `raw = json.loads(completed.stdout or "[]")` **消费**——是宿主↔容器 symlink manifest 协议输出，非模块级代码、非调试残留。按 F-009 定性清理将令 manifest 恒为空、symlink 分离功能静默退化。证据：`git show cfbc7678f:openjiuwen/rsi/harness_rsi/evaluator/swebench_runtime.py | sed -n '100,160p'`。

**M-02｜高（假一致性断言＋漏检同族漂移）｜ojw-qh1-代码检视报告.md:22（正面确认）**
「immutable_files 六件与 identity.md:29-33 声明吻合」为假。实测：ci_gate.yaml:5-10 六件（identity.md／ci_gate.yaml／agent.py／orchestrator.py／infra/fix_loop.py／prompt_security_rail.py）；identity.md:31-33 **仅声明 3 件**；auto_harness/schema.py:69-77 `_default_immutable_files` 亦仅 3 件。6≠3，agent.py／orchestrator.py／fix_loop.py 三件为 rail 实护而 identity 声明面未载——恰是本报告 P1 主题「声明与实现脱钩」的同族实例，**漏检且被反断为吻合**。证据：`git show cfbc7678f:…/resources/ci_gate.yaml | sed -n '4,10p'`、`git show cfbc7678f:…/prompts/identity.md | sed -n '29,35p'`、`git show cfbc7678f:…/auto_harness/schema.py | sed -n '69,77p'`。

**M-03｜中（证据链残缺）｜ojw-qh1-代码检视报告.md:33＋evidence/ojw-qh1/ 实测**
报告与 handoff 称「样本落盘 evidence s2-scan-a1..a9 九类全树扫描」，实测：**无 a7**；存在文件名破碎的 0 字节件 `s2-scan-'[A-Za-z0-9]{8,}.txt`（密钥扫描命令引号事故残留形态）；a1/a4/a9 为 0 字节且全目录**无「模式→文件」图例**，0 命中与扫描失败不可区分。受影响断言（无裸 except／eval／exec／os.system、硬编码密钥 0）经我方独立 `git grep -nE "except\s*:"`（=0）、`git grep -nE "\beval\(|\bexec\(|os\.system"`（=1，且为 member_optimizer/verification.py:114 禁调用清单字符串字面量，实际调用 0）复核**结论恰好为真**，但按落盘证据本身不可复现，报告「全部数字机读直出」的承诺对该组断言不成立。

**M-04｜低（引用消歧缺失）｜ojw-qh1-代码检视报告.md:7/11/13（F-001/F-005/F-007）**
「schema.py:718-721／:450／:454／:728-729」未限定路径。子树有两个 schema.py：harness_rsi/schema.py（104 行，无 budget 内容）与 auto_harness/schema.py（901 行，四处引用全部只在此成立）。实现批照引用直查 harness_rsi/schema.py 将扑空。证据：两文件 `wc -l`＝104／901；`grep -n "session_secs|900000|max_tasks_per_session"` 仅命中后者。

**M-05｜低（披露数字算术不自洽）｜ojw-qh1-代码检视报告.md:33（环境面披露）**
「publish_pr 475/573≈83%（缺 299-410 查询构造段）」：573−475=98 行，而 299-410=112 行，两者不可同真（461/573≈80.5%）；ci_gate_runner「≈645/1090≈59%」与所列四段判定核合计 552 行亦非可直导（差 93 行归「100% 方法图」未披露口径）。python 复算：`573-475=98`、`410-299+1=112`、四段和=552。

**M-06｜低（机制表述过强）｜ojw-qh1-代码检视报告.md:16（F-010）**
「三个独立分支可各自追加」不准：publish_pr.py:142-158 三分支**顺序执行于已更新文本**，分支 1 追加的「Closes #n」「对应 Issue: #n」会被分支 2/3 的正则命中而抑制；真实重复仅在既有引用不合独立行格式时发生（如列表项「- Closes #12」不匹配 `^\s*(closes…)\s+#\s*12\s*$` → 再追加裸 Closes 行）。结论方向（冗余引用段可产生）成立，机制描述需收窄。

**M-07｜低（行号小偏）｜ojw-qh1-oop母纲设计.md:20（W2）**
「ImmutableFileRail 清单在 ci_gate.yaml:5-12」：清单条目实际 **5-10**，L11 空行、L12 为 `high_impact:` 键。fix_loop.py:3 docstring「（IMMUTABLE）」标记核实存在，该断言成立。

**M-08｜低（不可复算计数留痕）｜ojw-qh1-md2h-盘点册.md:37-39**
汇总三计数（57 条款／10 落点／6 整件）为归并口径的判断值，s1 证据只有行级摘录、无独立复算路径；抽验 12 文件未发现矛盾，列为「不可复算、未证伪」留痕，实现批拆窗时应逐条重核。

**M-09｜低（软验收判据）｜ojw-qh1-oop母纲设计.md:25（WN 判据①）**
「9 类扫描重跑计数收敛且残量逐条显名」无数值收敛目标（收敛到多少算过？），属软门；非 fail-open 但建议实现批补「残量=0 或残量逐条挂 T 项」硬口径，防抽检整改无限展期。

## fail-open 排查结论（清单第 5 项）
三件产物的整改建议**未发现吞错/默认放行类 fail-open 建议**：F-001（统一键名＋默认收紧＋缺失告警）、F-003（错误→fail-closed，仅 diff 确认空才直通）、F-004（勾选由验证事实驱动）均为 fail-closed 向；唯一软门为 M-09（WN 残量显名，已披露非静默）。

## 复核为真台账（对抗未击穿部分）
- 全量计数四项＋非码件 4 件**逐值全中**（git ls-tree 实测）。
- 盘点册 28/28 md 覆盖**零漏件零多件**，28/28 行数列与 s0 逐值相符（python 全量对照）。
- F-001（yaml:35-36 `session_budget`/`wall_clock_secs` vs auto_harness/schema.py:718-721 `budget`/`session_secs`＋:450 `900000.0`）、F-002（revert_on_exhaustion 全树仅 yaml:33、fix_loop 136 行零 revert、identity.md:51）、F-003（:462 `return []`、外层 :176 同型、:772-773/:867-868 空表 passed=True）、F-004（:160-198 强改 [x]＋缺项补 [x]、:210-276 硬编码全 [x]＋`/kind bug`）、F-005（task_constraints/max_files_per_task 全树零代码消费者）、F-006（:90 `agent_fixer(errors)` vs :125/:128 字面量 `"evaluator rejected"`）、F-007（identity.md:48 vs schema.py:454/yaml:41）、F-008（经 python 字符串语义复核：`.zh-CN.md` 经 removesuffix 后两支 endswith 均不中、`""` 恒真→取首个模板，cn 走 `.zh-CN` 精确后缀不受影响）、F-011（97 处与 s2-scan-a2.txt 97 行一致）、F-012/F-013（证据在 a5/a3）——**全部机读成立**。
- 正面确认除 M-02 外成立：run() 空门集 fail-closed（:1074-1080）、严格合取（:1086）、_run_gate 异常 passed=False（:1048-1050）、merge.py:91／verify.py:530 均=3、_PR_DRAFT_MAX_ATTEMPTS=2（publish_pr.py:40）、五件行数 573/1090/137/136/116 与母纲合计 2,052 吻合、fix_loop.py IMMUTABLE 标记在、母纲 W1「static_checks(280)」在。
- 票面断言 172 py／58,448 行／28 md 与实锚一致（票原件 L21/L36）。

## 判词依据
核心价值面（四项全量计数、28 件全量判定、四条 P1 及其余 12 条 findings 的机读地基）对抗复核**全部站住**；击穿点为一条假阳性 finding（F-009，其整改建议若被执行会致功能静默退化）、一条假一致性断言（M-02，且掩盖同族漏检）、证据链残缺（M-03）与三处低危精度缺陷——均为**文书级可修**，不动摇母纲窗次结构与 W1/W2 范围定义。

VERDICT: GO(有条件)
条件：①F-009 改判（撤「模块级调试残留」，如实改写为容器脚本协议输出或撤条）；②撤「六件与 identity.md:29-33 吻合」断言，登记 6-vs-3 漂移为新 finding（并入 F-007 声明漂移族）；③补齐 s2 证据链（a7 补扫、模式→文件图例、修复破碎文件名，0 字节件显名 0 命中还是失败）；④schema.py 引用消歧为 auto_harness/schema.py＋修正 publish_pr/ci_gate_runner 覆盖率披露算术；⑤母纲 ci_gate.yaml:5-12 改 :5-10。条件①②为 R2 必检项，③④⑤随件兑现。
