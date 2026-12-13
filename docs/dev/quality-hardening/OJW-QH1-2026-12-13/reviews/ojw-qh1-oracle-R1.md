# oracle R1｜OJW-QH1｜2026-12-13T10:13:44+00:00

评审对象：甲《ojw-qh1-md2h-盘点册.md》／乙《ojw-qh1-代码检视报告.md》／丙《ojw-qh1-oop母纲设计.md》（均 /home/nawenyu/project/report/plans/）。
实锚复核：/home/nawenyu/dev/openjiuwen-pr-harness @ cfbc7678f，全程 `git show cfbc7678f:<path>` 只读。机器计数逐值复核全中：172 py／58,448 行／28 md（2,798 行，逐件行数 28/28 全中）／97 处 `except Exception`；F-001..F-008 锚点逐个实测成立（ci_gate.yaml:35-36 vs schema.py:718-721/450、revert_on_exhaustion 全树仅 yaml:33、ci_gate_runner.py:462/772-773/867-868、publish_pr.py:160-198/210-274、fix_loop.py:125/:128、gitcode_pr_template.py:27/42/55-62）；盘点册 28 行锚点抽检 20+ 处全中。三件体量均在票面红线内（3996/3615/2724 字）。

## Findings

**O-01｜事实错（乙报告正面确认错判）**：乙称「immutable_files 六件与 identity.md:29-33 声明吻合」。实测三方漂移：ci_gate.yaml:4-10 六件；identity.md:29-33 仅 3 件（identity/ci_gate.yaml/prompt_security_rail）；schema.py:69-75 `_default_immutable_files` 默认也是 3 件（缺 agent.py/orchestrator.py/fix_loop.py）。这恰是乙自定性的 P1 主族「声明与实现脱钩」，却被记为正面确认。建议：改判为 finding（P2），整改＝以 yaml 六件为准回写 schema 默认；identity.md 属 immutable 件，其修订挂 owner 当次授权。
**O-02｜假阳性（F-009 误报，波及母纲 WN 范围）**：swebench_runtime.py:125 的 print 位于 ：112-126 三引号字符串内，经 docker exec `python -c` 在容器侧执行，其 stdout 在 ：138 `json.loads(completed.stdout)` 被解析为 symlink manifest 并做 ：139-148 安全校验——是输出协议不是调试残留，删除即破坏 `_detach_container_symlinks`。建议：F-009 撤销或改写「字符串内嵌脚本、无处置动作」；母纲 WN 范围中「swebench_runtime print 残留」同步删。
**O-03｜结论过强（F-002 无视两处既有件）**：verify.py:459-461 fix 失败路径已有 `discard_worktree_changes()`＋`TaskStatus.REVERTED`（schema.py:86）＋`CycleResult(reverted=True)`；rails/revert_on_failure_rail.py 整件存在（捕获 base SHA 供 revert）但全树仅 rails/__init__.py:20-33 导出、无 factory/orchestrator 接线（未接线死件）。F-002 成立面收窄为：键无读者＋fix_loop 无 revert＋远端分支不回收＋rail 未接线。建议整改改写为「接线 RevertOnFailureRail＋穷尽时按 base_sha 回退」或「删键＋显名人工步骤」。
**O-04｜重复建门风险（对账链缺口）**：rails/security_rail.py（自述 merged 前身 ImmutableFileRail，:84-103 拦 immutable 写入）与 rails/budget_rail.py（时钟/成本面，factory/orchestrator 已接线）均已存在。盘点册首批落点 5「不变文件守卫」、9「预算约束」按字面新建即重复建门；真实缺口＝O-01 清单漂移＋F-001 配置失联。乙对账章四条未审计 rails/、commit_scope.py、edit_scope.py 三个既有面。建议：W1 任务书硬性加「落点×既有件覆盖矩阵」前置步，每落点先写缺口句再动码。
**O-05｜缺口断言未证（P0 落点）**：乙对账章自认 static_checks「未逐行」。实测 run_static_checks_against_runtime（:199-273）已做 manifest 存在性/rails·tools·skill_dirs 加载实例化/SKILL.md frontmatter/ruff；verify_ext L18-35 的 module 前缀映射、__init__ 零字节、input_params=object 三族确未见（缺口成立），但部分条款与加载层/frontmatter 校验可能重叠。建议：W1 第一动作＝L18-35 逐条 × static_checks 现状覆盖矩阵。
**O-06｜母纲内部矛盾（决策点错挂＋默认序互斥）**：W1 依赖注记把 F-001 前置排序挂「决策点③」，但挂接章 ③＝窗次粒度，耦合本身归 ②（挂接章自认）；且「默认按票面序（W1→W2）＋选项 a 微切片」中票面序与选项 a（W2 先行修 F-001 再回 W1）互斥、未说明并存语义。建议：统一改挂 ②，默认态写成单一可执行序。
**O-07｜母纲内部矛盾（落库形态 b 不自洽）**：形态 b「仅报告不落码」下 W1 验收①「十落点各有落码＋单测」不可能满足，「两态下窗次定义/验收判据不变」不成立。建议：显名「b 态＝母纲整体降为设计态、窗次验收替换为报告面判据」，或将 b 改义为「本地 fork 不出远端」。
**O-08｜可关未关（F-012）**：swebench_runtime.py 全文件 grep 'async' 0 命中，:391/:475 的 time.sleep 均在同步函数（:362/:452 起）内，属同步重试退避，非 async 阻塞问题。设计期一次 grep 可定案，留挂实现批空耗窗内预算。建议改判「无动作（附证据）」。
**O-09｜精度瑕疵（P3 文书级）**：①static_checks 实名 runtime_extension_static_checks.py（甲/乙均写 static_checks.py，实现批按名索骥落空）；②母纲「ci_gate.yaml:5-12」实为 :2/:4-10；③盘点册落点 6「pr body lint」与母纲「pr 勾选真实性校验」同名异口径（经乙对账章可追溯，甲册未回改）；④乙整改建议内嵌于各 finding、无独立章（票面形制四节之一，实质已覆盖，仅形制差异）。
**O-10｜过程观察（不计 findings）**：审计期间（18:10-18:11）证据目录被设计批并发修复——a7 事故件已删并留重跑注释、a1/a4/a9 补「空命中留痕非漏采」注释、正则误名 0 字节件已除；三件引用的 a1..a9 现已齐整。另 F-004 整改可直接引用 pr_draft.md:35「checklist 只根据已知事实勾选」为 prompt 级依据（乙未引，更利的锚）。

## 可执行性补强（问 2）
F-001 建议显名三点：统一方向二选一（改 schema.py 读 resources/ci_gate.yaml `session_budget` 节＝纯码改、不触 immutable；或改 yaml 键＝触 immutable 挂 owner 授权）、默认收紧目标值（900000.0→与 yaml 3600 对齐）、`max_tasks_per_session` 同源修（schema.py:729 只读 budget 节，F-005 同根）。F-003 建议点名信号：`_get_changed_files` git 故障抛异常或返回 None 哨兵，双门入口 None→passed=False。F-004 建议点名事实源：ci_result/CommitFacts。

## 结构判（问 3/4/5）
母纲 W1/W2/WN 范围-验收-依赖总体自洽（W2 IMMUTABLE 披露含 fix_loop 自指、五面齐可机械核验、停线闭集与全局纪律一致）；甲乙丙交叉引用成立，优先级/计数（0P0/4P1/3P2/6P3、57/10/6、W2 取 F-008..F-010+F-012）逐项核对无矛盾（落点 6 口径漂移见 O-09③）；票面要求小节三件齐备（盘点册三计数✓、检视报告四要素✓、母纲四件✓）。

## 结论
三件方案方向成立、机采数字全部复核为真、F-001..F-008 八项 findings 锚点全实。缺陷集中在：一个假阳性（O-02，照做即破坏功能）、一处正面确认错判（O-01）、母纲两处内部矛盾（O-06/O-07）、两落点对账缺口（O-04/O-05）。全部可经吸收修订兑现，不动摇方案骨架。
条件（随吸收兑现）：①按 O-01/O-02 修订乙报告并同步母纲 WN 范围；②按 O-06/O-07 修正母纲决策点挂接与默认序、形态 b 表述；③W1 任务书落「落点×既有件覆盖矩阵」前置步（O-04/O-05）；④O-08/F-012 定案、O-09 文书项随手改。

VERDICT: GO(有条件)
