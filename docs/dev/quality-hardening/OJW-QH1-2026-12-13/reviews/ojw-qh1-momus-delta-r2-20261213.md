# OJW-QH1 R2 终版 delta 复核（momus）｜甲 505e7fd6fe371e6b／乙 906743403076e86b／丙 4919f50c237cf2ff

审者：内审 momus，只复核改动面，不重开全批。时点 2026-12-13（UTC+8）。依据：R1 判词（REJECT，P0×1／P1×2／P2×7／P3×4）＋整改处置表。实锚只读：`git show cfbc7678f:<path>`／`git grep`／`git ls-tree`；未 checkout、未改仓；核验时点 `git status --porcelain` 空、分支 pr-harness。

## 〇 对象核对（先核后审）

sha256 与 wc -m 逐字全中，无「对象失配」：

- 甲 `505e7fd6fe371e6b`…3d3e69｜3991（上限 4000，余 9）
- 乙 `906743403076e86b`…783cde｜4997（上限 5000，余 3）
- 丙 `4919f50c237cf2ff`…6d4c0b｜4246（上限 6000，余 1754）

乙只剩 3 字余量，逐段比对 R1.1→R2：删的是冗词与覆盖率行区间（折成 174+121+139+118，和＝552，与 R1 核过口径一致），未见为凑字丢锚。

## 一 A1（P0-1）——证据四处全中；W2⑤ 判据在自身处方下不可达（硬伤①）

逐处机读（cfbc7678f）：

- `schema.py:482` `immutable_files: List[str] = field(default_factory=list)` 在；`:618-622` resolve「空则回退内置 3 件」在；内置三件 `:70-75`（identity.md／ci_gate.yaml／prompt_security_rail.py，路径实测存在）。
- `agents/factory.py:187-190` `SecurityRail(immutable_files=config.immutable_files, …)`（原始字段在 :188）在；`ProjectProfile.immutable_files` 零消费者（全树 grep 除 schema 自身无引用）。
- `resources/config.yaml:24-26` 为注释示例；loader `:675-676` 只读顶层键 → 默认 `[]` 成立。
- `rails/security_rail.py:73` `list(immutable_files or [])`、`:96-105` 空即不拦，唯一仍生效为 high_impact_prefixes。`_matches_any` 为 `fnmatch(path, p)` 全串匹配，abs 路径不会命中仓相对 pattern——F-014「补 abs→仓相对归一（实施窗实测）」方向对。
- 丙:22 IMMUTABLE 段已按「①纸面／②真守护意向件／③现实只生效」重写，与实测一致。

**硬伤①（丙:23，与丙:22③、乙:20 处方互斥）**：⑤ 写「六件逐一注入写必拒」；但按 ③ 与处方（factory:188 走 resolve＋loader 回填默认），SecurityRail 实收＝内置 **3 件**，agent.py／orchestrator.py／fix_loop.py 不在 `_default_immutable_files()`（`schema.py:70-75`），且被 ③ 明判「纸面、不欠 owner 解登记」。实现批照 ⑤ 给这 3 件写注入用例必红——判据不能由处方达成，属「验收判据与处方不对齐」。源头在 R1:115（A1）原文亦写「六件」，与 R1:66 自己「纸面三件零守护」不自洽，R2 照抄未消解。

定点改（二选一，推荐 a）：a) ⑤ 改为「内置 3 件逐一注入写必拒＋纸面 3 件显名不拒并固化为回归用例」；b) 处方补「把 agent.py／orchestrator.py／fix_loop.py 纳入默认守护集（改 schema 默认/模板）」并挂 owner 授权，使六件判据可达。

## 二 A2（P1-1）——全中

- 乙:7 已改口为「ci_gate.yaml 三节零读者＋config.yaml 默认 900000/5 过宽」；真值链 `schema.py:767 load_auto_harness_config` → `config.yaml:45 900000`／`:49 5` 实测在；处方落 `:45 改 3600`／`:49 改 3`，死节处置显名（删／显名「文档性默认、零读者」，触 immutable 挂 owner）。
- 乙:13 F-007 补 5：identity.md:48＝3／config.yaml:49＝5／ci_gate.yaml:41 与 schema.py:454＝10，三值全中。
- 备注（不改判）：ci_gate.yaml 并非绝对零读者——`factory.py:99`＋`:245-256 _load_ci_gate_rules` 把全文注入 system prompt（`sections.py:130-134 ci_gate_rules`），即「文本级可达、代码级不解析」。R1 已按「零读者」判成立，处方不受影响；R2 若追问按此口径答。

## 三 A3（P1-2）——改口成立；导出锚错一处（硬伤②）

- 乙:23 已改「budget_rail 仅 rails/__init__.py:6/33 导出、未被 factory 实例化」；实测 `class BudgetRail` 在 budget_rail.py:29，全树无 `BudgetRail(` 实例化（`_DiagnosisBudgetRail`／`JudgeBudgetRail` 是异类）；时钟门实由 `orchestrator.py:139-143` SessionBudgetController 承担。
- 三处核对列齐且表述一致：乙:29／甲:38／丙:15（落点 5＝已实例化但清单空载；落点 9＝未实例化，缺口＝接线或显名弃用）。

**硬伤②（乙:23）**：`rails/__init__.py:6/33` 的 :33 是 `RevertOnFailureRail`，`BudgetRail` 在 `__all__` 是 **:30**（import 在 :6）。应作 `:6/:30`。同误出自 R1:77；外审前必须改，否则「行号实测」可被反打。

## 四 认可项不回退——全在

- 四项计数机读复算全中：172 py／58,448 行／28 md／2,798 行（甲:3、乙:4、丙:6）。
- F-001～F-008 行号锚逐条复验命中：F-001 config.yaml:45/49＋ci_gate_runner:170-176；F-002 ci_gate.yaml:33＋fix_loop 136 行零 revert＋verify.py:459-462＋identity.md:51；F-003 :462/:176/:772-773/:867-868；F-004 :160-198/:41-42/:206/:210-276；F-005 :40-41＋schema.py:728-729；F-006 :90/:125/:128；F-007 三值；F-008 :42/:55/:27/:62。
- F-009／F-012 撤销结论原样（swebench_runtime.py:112-126 内嵌脚本、:138 json.loads；0 个 async def）。
- 五面齐（丙:30-31）、停线闭集（丙:33-34，含「同引擎连 3 轮 REJECT 换引擎并 handoff」）、owner 四决策点（丙:40，②三选一含 c）均在。
- 甲 57 为判定值且自证可复算：表行 28、条款列「；」分句实测 61，与自述 61≠57 一致。

## 五 备注（不构成硬伤，随手可改）

1. 乙:7「fix_loop(:33)」宜作 :29-33（:33 只是 revert_on_exhaustion 行）。
2. F-013 同时列在丙 W2 范围（:21）与 WN（:26）；case_backend.py 不在五件内，建议留 WN、W2 删。
3. 乙 F-002 与丙 W2④ 的 verify.py 实为 `stages/verify.py`，乙:36 消歧段未列（与 P3-2 同型，未列不阻塞）。

## 判词

这版**不能直接送 R2 外审**：A1 的核心验收判据（丙:23 六件必拒）与同件结论及 F-014 处方互斥，照此开局实施批必红；乙:23 的导出锚错指到 `RevertOnFailureRail`。两处均为定点点改（一条判据、一个数字，字数零增），改后即可送 R2。

VERDICT: REJECT
