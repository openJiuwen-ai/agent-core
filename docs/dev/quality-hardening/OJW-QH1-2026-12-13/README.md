# OJW-QH1 设计批：rsi/harness_rsi 子树质量加固（2026-12-13）

闲时票 OJW-QH1 的产物。票型是设计批：出方案和计划，不产码、不动 git。

## 三件套

1. `1-md2h盘点册.md` — 子树 28 个 md 逐件判定能否转、转哪一层，可转换条款 57 条、首批落点 10 个，3,999 字符（帽 4000）。
2. `2-代码检视报告.md` — 172 个 py／58,448 行全量普查，深检 PR 链五件＋9 类模式全树扫；0×P0、4×P1、4×P2、4×P3，另 2 条复核后撤销留编号，4,999 字符（帽 5000）。
3. `3-oop母纲.md` — W1／W2／WN 三窗切分、五面齐验收、停线闭集、owner 决策点①–⑤，4,944 字符（帽 6000）。

实锚：`cfbc7678f`（只读 `git show` plumbing 取材，工作树未碰）。这个 commit 在本机镜像里不是 `develop` 的祖先，`develop` 已前进到 `5d3c830f1`，5 件文件有漂移——外审 R3 把它记成 F-R3-003，实施批开工首动作要按届时 HEAD 复锚。

## 判词链

- 三环内审（momus／oracle／plan_review）＋自审 GO：`reviews/ojw-qh1-*-R1.md`、`reviews/selfrev-*-plan-*.md`。
- 外审 R1（豆包 CLI + DeepSeek V4.1 Flash）：REJECT —— 1 个 P0（immutable 护栏的验收判据不可达）＋2 个 P1（预算源判反、budget_rail 实际没接线）。`reviews/doubao-ojw-qh1-plan-r1-20261213.md`
- 终版 delta 复核（momus）：REJECT —— 两处硬伤（判据与处方互斥、导出锚错指 `:6/33`→`:6/30`）。`reviews/ojw-qh1-momus-delta-r2-20261213.md`
- 外审 R2（同引擎第二轮）：REJECT —— P0 已清，剩 1 个 P1（把「声明 6 件／守护 3 件」的落差写成永久用例）＋8 条 P2。`reviews/doubao-ojw-qh1-plan-r2-20261213.md`
- 外审 R3（同引擎第三轮）：**GO(有条件)** —— P0／P1 全清，剩 3 条文书级 P2（C1–C3）。`reviews/doubao-ojw-qh1-plan-r3-20261213.md`
- 每轮改了什么：`reviews/ojw-qh1-fixdisposition-r2-20261213.md`（R1 整改、R2 点改、R3 点改三节，带前后 SHA）。

## 入库件的放行语义

R3 的 GO(有条件) 覆盖的是本目录里这套 SHA 的三件，作为设计批产物归档。C1–C3 三条文书修订（决策点⑤ 分叉句、W2 范围补 `agents/factory.py` 与 ci_gate.yaml、开工复锚）留给实施票开票前落地——改了文本就等于换了 SHA，判词要重锁，所以不在归档件上动。

GO 不触发实施。W1／W2／WN 由 owner 另行开票，开票前先裁决策点⑤（六件 immutable 归属：纳守护／撤声明／维持显名例外），这条不定 W2② 和 ⑤ 都写不下去。

## 证据

- `evidence/s0-md-inventory.txt`：28 件逐件行数（29 行）。
- `evidence/s0-py-inventory.txt`：172 件 py 清单（174 行）。
- `handoff.md`：六段执行记录，含 S4 送审被钩子拦下的申报。
