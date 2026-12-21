---
title: S_20 工具操作撤销（记录、撤销单与确认后执行）
author: Song Haoran
author_email: song.haoran@h-partners.com

id: S_20_tool-undo
type: S
modules:
- openjiuwen/harness
files:
- openjiuwen/harness/revert/manager.py
- openjiuwen/harness/revert/rail.py
- openjiuwen/harness/revert/planning.py
- openjiuwen/harness/revert/models.py
- openjiuwen/harness/revert/store.py
- openjiuwen/harness/revert/tool.py
- openjiuwen/harness/revert/dependencies.py
- openjiuwen/harness/revert/workspace.py
- openjiuwen/harness/revert/external.py
- openjiuwen/harness/revert/manifest.py
- openjiuwen/harness/revert/objects.py
- openjiuwen/harness/revert/effects.py
- openjiuwen/harness/revert/lock.py
- openjiuwen/harness/revert/presentation.py
- openjiuwen/harness/revert/reasons.py
---

# S_20 工具操作撤销（记录、撤销单与确认后执行）

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `openjiuwen/harness/revert/`（`manager.py` / `rail.py` / `tool.py` / `presentation.py` / `reasons.py` / `planning.py` / `models.py` / `store.py` / `workspace.py` / `manifest.py` / `objects.py` / `effects.py` / `dependencies.py` / `external.py` / `lock.py`） |
| 关联设计 | `D-20261129-1937-tool-undo` |
| 关联 feature | `F_20261130_0350_tool-undo` |
| 最近一次修订日期 | 2026-12-09 |

## 范围 / 边界

`RevertManager` 记录 DeepAgent 每次可能有改动的工具调用留下了什么，按轮列出，并在人确认后撤销选中的调用。
对话上下文从不回退；撤销后只追加一条说明。

**术语**：一次工具调用及其全部效果是一个**操作**（`OperationRecord`，会话内编号 `#op_id`）；
操作改动的每个东西是一个**对象**（`Change.kind` + `Change.key`）；撤销一组操作前计算的结果是**撤销单**（`RevertPlan`）；
撤销单里的操作留下某个对象之后，不是它们造成的改动叫**人为改动**（通常是人在编辑器里改的，见不变量 7）。

本规约覆盖：记录（工作区文件、工作区依赖环境、全局包、已声明的工作区外路径、后台进程、声明的撤销命令或撤销工具）、
按轮清单、撤销单计算、确认后执行、撤销说明写入上下文。不覆盖：远程或对外效果的撤销、子智能体内部的全局安装、
未声明的工作区外写入、沙箱中的工作区文件。

扫描范围：`dependency_dirs`（缺省 `node_modules`、`.venv`、`venv`、`.tox`）在任何深度都不逐个文件扫描，能识别为环境的
（有 `pyvenv.cfg` 的虚拟环境、conda 环境、旁边有 `package.json` 的 `node_modules`）改为记录包列表（不变量 14）；`.tox` 本身不是环境，里面的环境（`.tox/py311` 等）不记录也不撤销。
`build_output_dirs`（缺省 `dist`、`build`、`target`、`.next`）被 git 忽略时不扫描。不处理硬链接关系和扩展属性（xattr、ACL）：
写回的文件是新文件，原来与它共享内容的硬链接不跟着变，扩展属性不恢复。

## 不变量

1. **上下文只追加，说明存进上下文后才出队**：人发起的撤销完成后，说明以撤销单号为 id 存入 `revert:<所属会话键>:session:<Core 会话键>:notes`。
   下一轮内层 `ON_USER_MESSAGE`（ReAct 已为本轮加载上下文，本轮输入还没写入）把上下文里还没有的说明合成一条 `UserMessage`
   （metadata `source_kind = REVERT_NOTE_SOURCE_KIND`，`revert_note_ids` 列出所含说明的 id）追加进 `ctx.context`，`save_contexts(session)` 成功后才从队列移除。
   写入点不在外层 `BEFORE_INVOKE`：宿主可能在 `BEFORE_INVOKE` 之后、ReAct 加载上下文之前写回更早的上下文状态（WorkSwarm 上一轮的检查点提交晚到时就是这样），先写的说明会被冲掉。
   任一步失败都以 `AbortError` 中止本轮，说明留在队列里，下一轮重试；按 id 去重，已在上下文里的说明不再追加。
   本模块从不改写或删除已有消息。
2. **只记录可能有改动的调用**：`effects.UNTRACKED_TOOLS`（读、搜索、计划与待办（含 `todo_write`）、记忆写入、`lsp`、`skill_tool` 等）和声明为 `CallDeclaration.tracked=False`
   的只读调用（统一 `cron` 工具的 `status`、`list`、`runs`，见不变量 19）不扫描也不进清单；其余调用在
   `BEFORE_TOOL_CALL` 与 `AFTER_TOOL_CALL`/`ON_TOOL_EXCEPTION` 各扫描一次工作区，两次清单之差即该调用的路径改动。
   `prepare_agent` 把这些工具卡片设为 `parallel_safe=False`，使同一步内可能写入的调用逐个执行，改动归属准确。
   每次模型调用后（内层 `AFTER_MODEL_CALL`）再执行一次：MCP 工具的卡片在列工具给模型时才生成，第一轮也要在执行前设好。
   分发工具（`effects.DISPATCH_TOOLS`，即框架的 `tool_call`）本身不记录：它运行的工具回到同一条 rail 链路，用自己的调用编号
   （`<外层编号>:target`）记录。分发工具仍按上一句设为串行，否则它运行的工具前后两次扫描会混入同一步里别的调用的改动。
   经分发创建定时任务只占一个操作编号，只读查询不占编号。
3. **记录先于执行**：意图记录写不进存储时，该调用被跳过（`_skip_tool_calls`），返回错误结果给模型。
4. **不经确认不执行**：`plan_revert` 只计算并保存撤销单；`apply_revert` 才执行。`initiator=HUMAN` 时会话须没有正在运行的轮（按计数，见不变量 22）。
   `apply_revert` 先用相同选择重算撤销单，`signature` 与确认时不同则拒绝且不做任何改动。
   确认后的撤销执行到底：调用方被取消（一次或多次）时撤销照常做完、记下结果、发出事件，然后向调用方抛出取消。
5. **同一对象从新到旧连带**：两个对象相同指 kind 与 key 相同；`PATH`/`EXTERNAL` 还包括互为上下级的路径；
   `ENVIRONMENT` 与其中的 `PACKAGE`（键 `<env>::<name>`）相同；`PATH` 与其下的 `ENVIRONMENT`、`PACKAGE` 相同（删除目录会删掉其中的环境）。选中操作之后、未撤销、本身不是撤销、改过相同对象的操作递归加入，按 `op_id` 降序执行。
6. **灰显的操作不能被直接选中**：有 `planning.blockers` 的操作直接选中时被拒绝；被连带进来时执行其可撤部分，其余列在 `PlannedOperation.blockers`。
   例外（`planning.refusals`）：blockers 全部来自观测或反向操作的缺口（例如读不到包列表、目录内的修改无法核对、worker 已失去后台进程句柄、
   调用没有声明 `side_effect`、失败的调用没留反向命令，见不变量 28），
   而操作还有能撤的部分时，它照常可选（`revertible=true`，`reason` 写留下的部分）；撤销单把这些原因列在 `blockers`，执行后记部分撤销（不变量 15）。
   被连带的操作在撤销单上写明原因：`pulled_by` 是撤销单里比它早、和它改过相同对象的第一项，`shared` 是两者都改过的对象；
   `irreversible` 标出它在工作区外有撤不回的效果（`IRREVERSIBLE`，或 `REVERSIBLE` 却没有撤销命令）。
7. **人为改动只标注，撤销照样回到调用前**：撤销单里每个对象取撤销单中最新相关操作留下的状态，与现在比较，
   会被覆盖或删除的不同之处写在对应动作的 `RevertAction.overwrites`（键 → `LaterChange`：`changed` / `added` / `removed`），
   `RevertPlan.changed_after` 是全部键的排序。比较方式（`planning.mark_later_changes`，外部路径用 `external.later_change`）：
   - 工作区路径与当前扫描比较；要删除的路径已经不在时不算覆盖。
   - 撤销单整个删除的目录（不变量 15）里，不属于撤销单任何操作的路径和依赖目录记 `added`，只记最上层一项，标在删除该目录的动作上。
   - 依赖环境与调用后的包列表 `OperationRecord.packages_after` 比较，键 `<env>::<name>`；环境被整个删除或整体恢复时列出所有不同的包，
     按包恢复时只列撤销单改过的包；环境已不在而撤销要恢复它时键为环境本身。只有成功读取调用后包清单的环境才能进行这项比较。
   - 外部路径与调用后读回的状态比较；调用后没读回（`after_taken=False`）的不比较。
   标注不影响执行：动作照常运行，人的改动被覆盖或删除，不另存。`signature` 含每个动作的 `overwrites`，确认后又出现新的人为改动时拒绝执行（不变量 4）。
   部分撤销已完成的动作（不变量 23）先从撤销单去掉，再标注：某对象最新那个操作的动作已完成时，用仍要执行的次新操作调用后的状态比较。
   例：#1 `printf v1 > a.txt`、#2 `printf v2 > a.txt && printf x > b.txt`，撤销 #1 时 #2 写回 `a.txt` 成功、删除 `b.txt` 失败，#1 写回失败；
   重试时 `a.txt` 与 #1 调用后的 `v1` 比较，人改成别的内容时标 `changed`，没人改时不标。
   例：`mkdir -p out && printf 'v1' > out/report.md` 之后，人改了 `out/report.md`、新建了 `out/drafts/a.md`，撤销单上删除 `out/report.md`
   的动作标 `{"out/report.md": "changed"}`，删除 `out` 的动作标 `{"out/drafts": "added"}`；执行后 `out/` 整个删除，结果 `COMPLETED`。
8. **失败不扩散**：某操作有动作失败、结果未知、待回执或已取消时，只有这些动作要放回的对象向更早的操作传递（`manager._action_objects`）：
   写回、删除、权限动作是它的路径，环境动作是该环境，外部路径动作是该路径，由包列表生成的命令是该管理器的全局包，
   模型给的撤销命令、撤销工具和停止进程只是它们自己的进程对象。撤销单中更早的、与这些对象相关（不变量 5）的操作全部记 `SKIPPED`；
   被跳过的操作将它涉及的所有对象继续向更早的操作传递；其余操作照常执行；撤销单结果为 `PARTIAL`。
   例：上例 #2 只有删除 `b.txt` 失败，只改过 `a.txt` 的 #1 照常撤销；#1 的写回也失败时，再早改过 `a.txt` 的操作被跳过。
   一个操作只有在没有 `FAILED`、`UNKNOWN`、`SKIPPED`、`CANCELLED`、`PENDING` 的动作时才算撤销（填 `reverted_by`）；有 `PENDING` 的操作仍可再撤（不变量 18）。
9. **撤销是终态**：每次执行产生一条 `tool_name="revert"`、`revert_of=[…]` 的操作记录，执行前后同样扫描工作区和依赖环境（清单列出它改回的路径，基线随之更新），
   不列全局包、不备份外部路径。它本身不能撤销（`planning.blockers` 只返回 `FINAL_REVERT`），也不会被连带（见 5）。
10. **一个目录一个会话**：工作区锁被其他会话持有时，本会话该轮不记录任何操作、照常运行，并发一次 `RevertEventKind.UNAVAILABLE`。
    锁以 `storage_dir` 下的锁文件为键：同一进程内所有管理器共用一把（宿主可以给每个会话各建一个管理器），跨进程靠文件锁
    （`portalocker`：POSIX 为 `flock`，Windows 为 `LockFileEx`）；`storage_dir` 不同的管理器互相看不到对方的锁。
    锁文件打不开或加锁出错时与被占用同样处理（本轮照常运行、不记录），原因写 `the workspace lock file <路径> could not be opened|locked: …`。人工确认也必须先取得同一把锁，执行中持有，完成后由宿主释放。旧单失效或动作选项无效时，只释放本次确认刚取得的锁；保留会话原有的锁。
    `release_session` 在该会话的轮还在运行或撤销还在执行时返回 `False`、不放锁：例如轮运行中拒绝一张旧确认单，宿主照常调用释放，锁仍归这一轮。
    之前被占用的会话在下一次成功接纳时发 `AVAILABLE`。宿主只清除临时占用，目录变更等永久原因单独保存。
    不记录的会话仍在工作区里运行工具：它每次会写的调用（与记录时同样判断）运行期间在这把锁上计数（`WorkspaceLock.other_call_started/ended`，
    计数只在本进程内），轮结束时把被取消、没走到调用后回调的调用一并结束。持锁会话的调用在第一次扫描前和调用后扫描结束时各取一次计数，
    开始时有别的调用在跑，或期间有别的调用开始（`lock.overlapped`），这次调用记为 `unattributed`，`generated_cannot` 记 `OTHER_SESSION_CALLS`：
    它的改动照常列出，但扫描看到的一切（工作区路径、依赖环境、全局包命令、外部路径）都不生成动作，直接选中时按不变量 6 拒绝，
    被更早的操作连带时也不执行；它自己的反向命令和后台进程照常撤销。例：A 执行 `printf A > a.txt && sleep 7` 期间 B 新建 `b.txt`，
    A 的这次调用列出 `a.txt`、`b.txt` 但不可撤销，原因为「执行期间同一工作区的另一个会话也在运行工具…」；两个文件都留下。
    撤销更早的调用时同样保住这些路径（`planning.protected`）：更早调用的删除、写回、环境和外部路径动作，目标处或目标下面有之后某次
    `unattributed` 调用看到、现在仍在的对象时，该动作不执行，blockers 记 `OTHER_SESSION_INSIDE`（`<路径> is left as it is: …`），
    操作照常可选、结果部分完成（不变量 6 的例外适用）；没有别的可撤部分时直接选中被拒绝。权限恢复（`MODE`）、命令和停止进程不受影响。
    例：#1 `mkdir reports`；#2 写 `reports/a.txt` 期间 B 写 `reports/b.txt`。撤销 #1 不删 `reports`，两个文件都留下；
    人删掉这两个文件后，再撤销 #1 照常删除 `reports`（之后放进去的其他文件按不变量 7 提示后一并删除）。
    #1 还有别的可撤部分、已经按部分撤销执行过时，它记为 `reverted_partly`，留下的目标之后不再撤销（同不变量 15 的部分撤销），需要时由人处理。
    别的进程、没有接入撤销的会话、人和后台进程的改动仍然算进当时正在执行的调用。
11. **存储在工作区外，只给本用户**：`storage_dir`（缺省值同样解析链接）位于工作区内时绑定失败（`check_workspace`）。
    副本是改前文件的完整内容，可能是密钥：撤销建的目录为 0700（`objects.make_private_dir`，缺的上级目录也一样），
    `objects/` 与 `locks/` 已存在时也改为 0700，副本为 0400，`revert.db` 为 0600。宿主给的、已经存在的 `storage_dir` 不改权限。
12. **模型的撤销必经人确认**：`revert_operations` 每次调用都由 `RevertConfirmRail` 先 `plan_revert(initiator=MODEL)`，以撤销单发起确认中断
    （`InterruptRequest.metadata["revert_plan"]`；`ui_options` 只给 `allow_once`、`reject` 两项，宿主不提供"记住"），不适用自动确认；人批准后 rail 把撤销单号写进调用参数，工具才 `apply_revert`；人拒绝时作废撤销单、不执行工具。
    编号不存在或灰显时直接拒绝调用，不打扰人。模型发起的撤销说明只作为工具结果返回，不进待写说明。
    rail 不在内存里保存撤销单号：恢复时从回答对应的中断请求取（`find_own_answer(...).request.metadata["revert_plan"]["plan_id"]`），
    进程在暂停与恢复之间重启也不丢。同一调用之后又被别的 rail 暂停时，这次回答在下一次恢复里带回（`is_carried_answer`）：带回的同意照样批准，带回的拒绝不再作废撤销单。
    `revert_operations` 以 `initiator=MODEL` 和本会话 ID 调用 `apply_revert`，人工单或别的会话的撤销单按"不在等待确认"拒绝。
    发布的 `payload_schema` 不含 `auto_confirm`、`persist_allow`；宿主仍发来时接受并忽略。
13. **没有结果的调用照样列出、不可撤销**：`status=INTENDED` 的记录不论 `changes` 是否为空都在清单中（`planning.listed`），因为它可能改了东西却没来得及记录。
    记录它的管理器正在执行它（`_inflight`）时视为仍在运行：`OperationView.interrupted=False`，理由 `it is still running`；
    否则视为已中断：`interrupted=True`，理由 `planning.INTERRUPTED`。被取消的调用不会触发调用后回调，所以外层 `AFTER_INVOKE` 结束本轮时清掉本会话的执行中标记；
    进程退出后新管理器没有这些标记，读到的同一条记录即为已中断。已中断的调用不推断改动（`files`、`revert` 为空），直接选中时被拒绝，也不会被连带（它没有对象）。
    "仍在运行"只有记录它的管理器知道：另一个管理器在调用进行中读同一份存储会把它看成已中断。工作区锁保证同一目录同时只有一个管理器记录（见 10）。
    模型选中仍在运行的操作时拒绝，原因 `#n it is still running`。撤销自己的记录（`revert_of` 非空）在执行期间同样算仍在运行。
    撤销执行到一半进程退出时，下一轮开始（`begin_round`）把这条记录改为 `FAILED`、对应撤销单从 `APPLYING` 改为 `PARTIAL`，
    并给模型留一条说明（id `interrupted-revert-<号>`，只留一次），如 `The revert of #2, #1 (#3) stopped before it finished, so part of it may have run; …`。
14. **依赖包只撤销本次调用改过的**：调用新建的环境（`packages_before[env] is None`）撤销时整个删除。
    调用改变已有环境时，记录每个变化的包（`PACKAGE` 改动，键 `<env>::<name>`，值为调用前后的版本）。两种情况都把调用后的完整包列表记在 `packages_after`（不变量 7）。
    虚拟环境和 npm 项目（`environment_manager` 为 `python` 或 `npm`）撤销时只处理这些包：有调用前版本的装回该版本，调用前没有的卸载，已经是调用前状态的跳过，
    其余包一概不动；执行后重读环境核对，不一致则该动作记 `FAILED`。所以之后独立安装的其他包既不被连带（见 5），也不被卸载。
    shell 调用的 `pip install`（含 `python -m pip`、`uv pip`；python、uv、pip 写在子命令前的选项先跳过，如 `pip -q install`、`python -I -m pip`）
    带的包源选项（`--no-index`、`--index-url`、`--extra-index-url`、`--find-links`、`--trusted-host`）按安装目标记在 `OperationRecord.pip_sources`
    （`dependencies.pip_sources`）：键为 `--python` 指定的解释器，否则为命令里写的程序，带路径的转为绝对路径，只有名字的记程序名（`pip3`），
    `uv pip` 不带 `--python` 记 `uv`；没有包源的安装记空列表。本地 `--find-links` 按调用的执行目录（不变量 20，含命令里装包前的 `cd`）转为绝对路径，
    目录未知时不记。虚拟环境重装旧版本时带上键在该环境目录下的那些，没有时带只写了程序名的那些（`dependencies.env_sources`）。
    例：`.venv/bin/pip install -f ./a foo && other/.venv/bin/pip install -f ./b bar` 撤销时 `.venv` 只带 `-f <ws>/a`。
    requirements 文件、pip 配置和环境变量里的来源不读取。
    pnpm/yarn 项目只能按锁文件、conda 环境只能按修订号整体恢复。之后改过同一锁文件（工作区路径）或同一修订号（键 `<env>::`）的调用会被连带，
    列在撤销单上。npm 不带 `--no-save` 安装时会改 `package.json` 与 `package-lock.json`，两次安装因此按文件相关，同样被连带。
15. **调用创建的目录整个删除；只有撤不回的效果算留下**：删除调用创建的目录时连同里面的一切（扫描不到的依赖目录、构建产物、人后来放进去的文件）
    一起删除，`kept_dirs`（智能体记忆）及通往它的目录除外（`WorkspaceSnapshot._remove`）。
    目录里有另一个会话同时运行期间出现的路径时整个不删（不变量 10）。
    已撤销的操作有 blockers（撤不回的部分仍然有效）时 `PlannedOperation.partial` 为真，记录的 `reverted_partly` 为真（清单 `OperationView.reverted_partly`）。
    撤销单只有在每个操作都已撤销且没有 `partial` 时才是 `COMPLETED`、发 `REVERT_APPLIED`；否则是 `PARTIAL`、发 `REVERT_PARTIAL`。
    动作 `FAILED`、`CANCELLED`、`SKIPPED`、`PENDING`（已提交待回执）或 `UNKNOWN`（结果未知）都会让整单部分完成。成功恢复可撤部分、仍有阻塞的操作也使整单部分完成。已提示并按确认覆盖的人为改动可计为成功。
    给模型的说明逐项写"已…"（撤掉的）、"覆盖或删除了之后的人为改动：…"（不变量 7）、"仍然有效、撤不回"（不可逆的外部效果）、"未能撤销或核实"（其余阻塞）、"没有完成"（失败、取消、跳过）、"已提交、尚未确认"（待回执）和"执行结果未知，需人工核实"（丢失回执），
    被连带的操作写明连带原因，末尾写整体结果。
16. **调用后读不回的外部路径照样记录、照样撤销**：外部路径调用后的记录失败（超过 `file_size_cap`、读不了）时，原因记在
    `PathBackup.after_error`，备份留在记录里，照记一条 `EXTERNAL` 改动。撤销按调用前的备份写回（或删除），与读回成功的路径相同；
    只是无法比较人为改动（不变量 7），改为提示：该路径最新一次调用的 `after_error` 记进对应 `EXTERNAL` 动作的 `RevertAction.unchecked`，
    确认单写"调用后的状态没有记下，无法确认之后有没有人改动，撤销仍会恢复到调用前：<路径>（<原因>）"，撤销结果和给模型的说明写
    "调用后的状态没有记下，无法确认是否覆盖了之后的人为改动：…"。只有调用前没备份成的路径（`PathBackup.error`）才是 blocker。
17. **只改了权限的目录恢复它自己的权限**：改前改后都是目录、只有权限位不同时，撤销单有一个 `MODE` 动作，`detail` 为"现在 → 恢复后"
    （如 `0700 → 0755`）。执行只对该目录 `chmod`，不动里面的东西；读回权限与改前一致才记 `REVERTED`，否则记 `FAILED` 并写原因
    （如 `chmod failed: Operation not permitted`）。之后被人改过权限的目录照样恢复，并按不变量 7 标注。
18. **撤销工具的结果按回执判断**：撤销工具返回裸 `False` 或失败结果时动作记 `FAILED`。声明带 `revert_check`
    （`RevertCheck(field, done, pending)`）时，只有回执字段值在 `done` 中才记 `REVERTED`，`message` 写 `<字段> = <值>: <回执说明>`；
    值在 `pending` 中或回执没有该字段时记 `PENDING`（已提交、尚未确认，效果可能还在）；其他值记 `FAILED`。没有 `revert_check` 的撤销工具不抛异常、不报失败即为完成。
    cron 删除的回执是 `tools/cron.delete_receipt` 的 `{"job_id", "status", "deleted", "message"}`，`status` 为 `deleted`（后端确认删除）、
    `pending`（请求已提交、没有确认，例如只确认收到报文的传输）或 `not_deleted`；后端 `delete_job` 返回布尔值时 `True` 为 `deleted`、`False` 为 `not_deleted`。
    模型工具 `cron_delete_job(job_id)` 和统一工具 `cron(action="remove", jobId=…)` 均返回这份回执。调用方读取 `status` 区分三态，只有 `deleted` 为真才能确认删除。
    `cron_create_job` 与统一工具的 `add` 都用 `CRON_DELETED = RevertCheck(field="status", done=["deleted"], pending=["pending"])`。
    有 `PENDING` 动作的撤销单是 `PARTIAL`；给模型的说明写"已提交、尚未确认：…；它的效果可能还在"，整体结果写"部分完成（有撤销已提交、尚未确认）"。
19. **统一 cron 工具按 action 声明**（`effects._CRON_ACTIONS`，宿主为 `cron` 登记的声明优先）：

    | action | 声明 |
    |---|---|
    | `status`、`list`、`runs` | 只读，不记录（不变量 2） |
    | `add` | 可撤：调用 `cron(action="remove", jobId=<结果的 id>)`，回执检查同 `cron_create_job` |
    | `update` | 不可撤：之前的设置没有记录 |
    | `remove` | 不可撤：删除的任务无法恢复 |
    | `run` | 不可撤：已启动的运行无法收回 |
    | `wake` | 不可撤：已发进会话的消息无法收回 |
    | 其他 | 不可撤，原因写出该 action |
20. **模型给的撤销命令在原调用的目录执行**：shell（bash、PowerShell）/code 调用记录时把它的执行目录存进 `OperationRecord.cwd`，按 shell 的解析方式：
    绝对 `workdir`；相对 `workdir` 相对 agent 当前目录（`get_cwd()`）；没有 `workdir` 时就是 agent 当前目录。`workdir` 按给出的样子不是目录时
    记 `None`：bash 工具的 `invoke` 会拒绝它（相对路径按进程目录检查），流式执行却按 agent 当前目录解析，这次调用可能在别处运行，也可能根本没有运行。
    沙箱中的调用目录不在本机，按给出的样子记录和使用，不检查是否存在。
    撤销时模型给的 shell 撤销命令带 `workdir=<cwd>` 执行；`cwd` 为 `None`或该目录已不存在时不执行，动作记 `FAILED` 并写原因。
    撤销单上该动作的 `detail` 为 `given by the model; runs in <目录>`，目录未知时为 `given by the model; the directory it ran in was not recorded`。
21. **全局包按管理器分别记录**：一条 shell 命令里出现的每个全局包管理器（`dependencies.global_managers`，按出现顺序去重）都在调用前后各列一次，
    分别生成反向命令（`detail` 为 `built from the package lists`，经原调用的 shell 在工作区根目录执行），`OperationRecord.generated_managers` 按同一顺序记下每条命令的管理器。
    执行前重读该管理器的列表：调用改过的包都已是调用前版本（例如模型给的反向命令已经卸载）时不执行，动作记 `REVERTED`，
    说明 `not run: these packages already have their versions from before the call`；conda 按修订号恢复，照常执行。
    命令里包管理器前有 `sudo`/`doas` 时，生成的每一步前加 `sudo -n `。任一侧列表读不了时，该管理器不生成命令，
    `generated_cannot` 记 `the <管理器> global package list could not be read <before|after> the call, …`，操作照常列出（不变量 6 的例外适用）。
    pip 按命令实际会找到的程序判断（`shutil.which`，以绝对路径给出的按该路径；相对路径不算全局）：它在工作区内的虚拟环境（上两级有 `pyvenv.cfg`）里时不算全局，
    否则用找到的完整路径列表和撤销，重装旧版本时带上命令里这种写法那次安装的包源（`dependencies.global_sources`，不变量 14）。
    pip、python 写在子命令前的选项不影响识别（`pip -q install`、`python3 -I -m pip install` 都算）。不看 agent 进程的 `VIRTUAL_ENV`。列包时没有路径的程序名先用 `shutil.which` 解析（Windows 上是 `npm.cmd` 这类文件）。
    沙箱中的调用不读本机的列表，`generated_cannot` 记 `GLOBAL_IN_SANDBOX`（`the call ran in a sandbox, so what it installed, removed or changed there with <管理器> is not recorded and is not reverted`）。

22. 人工确认与新一轮进入同一会话锁。人工撤销执行期间，新消息和定时轮次等到恢复完成再开始。模型可在自己的轮次内发起撤销。
    管理器按会话数正在进行的轮（`_running` 计数，`begin_round` 加 1、`end_round` 减 1）：同一会话同时有几轮时全部结束才算空闲；
    因工作区被占而不记录的轮也计数（不变量 10）。回答中断的恢复（查询是 `InteractiveInput`）沿用暂停的那一轮，不另起轮号。
    `UNAVAILABLE`、`AVAILABLE` 在释放会话锁之后发出，监听者可在回调里再调用管理器（如重新列清单、制定撤销单）。
23. 确认成功的动作编号保存在原操作的 `completed_actions`。重新制定撤销单只列剩余动作。命令发送前登记 `inflight_commands`，回执与完成标记一起落库。工具分派后抛错、本地 Bash 已启动后超时（`ExecuteCmdData.timed_out`），或进程在回执落库前中断，动作记为 `UNKNOWN`。重试只显示待核实的命令，禁止自动重发。
    人工单允许用 `verified_actions` 将已核实生效的命令记入完成记录。模型只能请求撤销，不能代替人作此认定。
24. 工作区路径及声明的外部路径执行文件恢复时逐级固定真实父目录。目录被同名文件或链接替换时，恢复目录对象，再写入子项。重建的目录先给所有者读写权限，子文件写完后从深到浅恢复并核对原权限。删除环境后核对目录项确已消失。
25. 本地 shell 返回的宿主所有权凭据与 SDK 登记的进程对象匹配才生成 STOP。使用保留的进程组或 Windows Job 句柄终止并确认退出。同一 worker 内已经回收的进程视为结束。worker 重启且凭据失效时显示不可停止及原因。连带依据所有权凭据；同号 PID 可以属于不同进程。混合操作仍可恢复文件，结论为部分完成；只有停止进程的操作灰显。沙箱和其他工具返回的 PID 不用于本机进程操作。
26. 操作记录与撤销单持久化 `workspace_key`。历史清单和连带规划只取当前工作区。确认时先校验工作区，再取得工作区锁，重新比较动作及其标注、阻塞原因和环境管理器。选择 Node 管理器时预演本单在环境动作前恢复的清单和锁文件。单外变化导致恢复策略改变时旧单失效。SDK 执行中重新绑定同一配置是幂等操作，更换目录、保留目录配置或本地/沙箱模式会被拒绝，原锁保持到执行结束。
27. 扫描无法读取目录时，保留能观察到的目录权限，不把不可见子项推断成删除。无法读取包括：列不出目录（`chmod 000`）、
    列得出但读不了其中条目（没有进入权限，如 `chmod 600`）、其中有名字不是 UTF-8 的条目（记录存不下）；这样的目录记进 `unreadable_dirs`，
    里面的东西都不记录，扫描照常完成、调用照常执行。扫描过程中消失的条目跳过。stat 缓存在大小、修改时间、inode、权限之外还比较 ctime。已有目录在调用前后跨越可读边界时，将无法核对的内容列为阻塞；例如写文件后将目录改为 0000，撤销可以恢复目录权限，结果为部分完成。恢复需要写入的子项前临时开放计划内父目录的所有者权限，结束时从深到浅恢复权限。备份声明的外部目录时在固定的父目录下逐层读取条目和文件内容。确认恢复时可先还原备份中目录的可访问权限，然后核对并恢复子文件；持续无权限或内容校验失败会记为失败。外部路径依据对象类型、内容及权限判定变化。备份和写回优先使用同盘克隆，失败时复制。轮末只保存一份完整基线供下轮复用。
28. **shell 与 code 调用按调用声明**（`effects.PER_CALL_TOOLS`：`bash`、`powershell`、`code`；宿主为它们登记的声明优先）：

    | `side_effect` | 声明 |
    |---|---|
    | `reversible` | 可撤：撤销时执行 `reverse_command`（bash/PowerShell 经自己的 shell，code 经 bash） |
    | `irreversible` | 不可撤 |
    | `none`，shell 命令里没有对外命令 | 没有工作区外的效果 |
    | `none`，有对外命令 | 不可撤，原因 `declared without effect, but …`（`DECLARED_NONE`） |
    | 没有声明，有对外命令 | 不可撤，原因写出对外命令 |
    | 没有声明，没有对外命令 | 照常记录和撤销工作区与 `external_paths`，`generated_cannot` 记缺口 `NO_SIDE_EFFECT`；有可撤部分时可直接选中（不变量 6） |

    对外命令（`effects.outward_reason`）按实际执行的程序判断：跳过变量赋值和包装命令（`sudo`、`env`、`timeout` 等）及其选项，
    展开 `bash -c`、`eval`、`pwsh -Command` 里的脚本（最多 3 层）；程序在 `outward_commands` 中、`git` 的子命令是 `push`/`send-email`、
    包管理器的发布子命令（`npm publish` 等）、`gh` 的非只读命令（`gh api` 只算写数据的）、写数据的 `curl`/`wget`/`Invoke-WebRequest`/`Invoke-RestMethod`、
    目标为远程路径的 `rsync`，都算对外。例：`sudo -u deploy git push` 是对外命令，`git commit -m push` 不是。
    工具参数按运行工具时的解析方式读取（`AbilityManager._parse_tool_arguments_with_repair`，缺右括号的参数修好再读）。
    开启时 `side_effect` 是这三个工具的必填参数（加进卡片的 `required`），模型仍漏填时按上表"没有声明"处理。
    参数说明要求只改工作区、`external_paths` 或全局包（`npm -g`、`pip` 等）的调用声明 `none`：全局包由前后的包列表撤销（不变量 21），不需要 `reverse_command`。
29. **反向命令只在能确定它撤的是这次调用时保存**：调用失败时不保存，操作的类别降为 `NONE`，`generated_cannot` 记 `FAILED_CALL_COMMAND`
    （它要创建的东西可能不存在，也可能是别人的同名东西）；工作区改动照常可撤。反向命令不是一行文本时不保存，`detail` 记原因
    （空或不是字符串为 `NO_REVERT_COMMAND`，含换行为 `REVERSE_NOT_ONE_LINE`）。保存时去掉首尾空白；经原调用的 shell 执行时沿用原调用的 `shell_type` 和 `timeout`。
    例：`docker run --name demo …` 因名字已被占用而失败，`reverse_command` 为 `docker rm -f demo`，撤销不会执行它。
30. **代为执行的命令与工具有界**：shell 以外的撤销工具 300 秒没有返回时动作记 `UNKNOWN`（可能已生效，不自动重发，不变量 23）；shell 命令用自己的超时。
    shell 命令执行前的检查（见「撤销动作的顺序与执行」）出错时不执行：权限策略检查出错写 `the permission policy could not check the command: …`，
    宿主 `command_check` 出错写 `the host's command check failed: …`。

## 接口契约

### RevertManager（`harness/revert/manager.py`）

| 方法 | 语义 |
|---|---|
| `RevertManager(*, kv_store=None, storage_dir=None, workspace_root=None, storage_owner=None, dependency_dirs=..., build_output_dirs=..., file_size_cap=1<<30, use_clones=True, declarations=None, outward_commands=..., on_event=None, model_tool=True, display_language=None, command_check=None)` | 缺省 kv 为 `storage_dir/revert.db`（SQLite），`storage_dir` 缺省 `~/.openjiuwen/revert`。`workspace_root` 指定扫描目录，缺省为 agent 工作区。`file_size_cap` 是不能克隆时存副本的单个文件上限：能克隆的文件不受限，超过上限的文件不存副本（条目为 `SKIPPED`），撤销写不回它，操作列出原因；工作区顶层的 `.git` 不受限，子目录里的 `.git`（嵌套仓库、子模块）照常受限；声明的外部路径按一次调用的合计计算，超过时不备份（不变量 16）。`display_language` 见「模型工具」，`command_check` 见「撤销动作的顺序与执行」 |
| `rails() -> list` | 要注册到 DeepAgent 的全部 rail：`RevertRail`，`model_tool` 为真时再加 `RevertConfirmRail` |
| `async attach(deep_agent)` | 宿主每轮开始前调用，代替自己注册 `rails()`：已在 agent 上的不重复注册，被热重载丢掉的重新注册；宿主重建了 agent 时先从旧 agent 卸下再挂到新 agent，同一个管理器继续记录该会话 |
| `rail() -> RevertRail` | 只取记录 rail |
| `async list_rounds(session_id, *, limit=None) -> list[RoundView]` | 新轮在前；每轮只含 `planning.listed` 为真的操作：改过东西、作用于工作区外，或还没有结果（见不变量 13） |
| `async plan_revert(session_id, op_ids, *, initiator=HUMAN, reason="") -> RevertPlan` | 见不变量 4–7；所选操作不存在、已撤销或按不变量 6 不可直接选择时抛 `BaseError` |
| `async apply_revert(approval, *, round_number=None, initiator=None, session_id=None) -> RevertResult` | 见不变量 4、7–9；返回含每个动作结果与给模型的 `note`。`RevertApproval(plan_id, cancelled_actions=[], verified_actions=[])` 拒绝未知字段。`initiator`、`session_id` 给出时须与撤销单一致，否则按"不在等待确认"拒绝（不变量 12） |
| `async decline_revert(plan_id) -> RevertPlan` | 撤销单作废 |
| `bind_workspace(root, *, sandboxed, kept_dirs=frozenset())` / `check_workspace(root)` | 由 rail 调用；沙箱中不扫描文件 |
| `async stored_session_id(owner) -> str \| None` | 从持久化数据取回宿主所有者对应的 Core 会话 ID |
| `block_session(owner)` / `await drain_reverts(owner)` / `unblock_session(owner)` | 禁止新一轮和确认、等待已接纳的确认、在宿主放弃尚未开始销毁的删除时重新接纳。已经开始清理备份的所有者保持封锁。 |
| `release_session(session_id) -> bool` / `async delete_session(session_id)` | 让出工作区（该会话的轮在运行或撤销在执行时返回 `False`）；删除所属会话的撤销记录、确认单、基线和文件备份 |

### RevertRail（`harness/revert/rail.py`）

| 事件 | 优先级 | 行为 |
|---|---|---|
| `BEFORE_INVOKE`（外层） | 10000 | 认领工作区、轮号 +1（回答中断的恢复沿用暂停的轮，不变量 22）、给中途退出的撤销留说明（不变量 13）、后台建立首次扫描；失败以 `AbortError` 中止本轮 |
| `ON_USER_MESSAGE`（内层） | 1 | 把待写说明写进本轮上下文并保存，保存后出队（不变量 1）；失败以 `AbortError` 中止本轮 |
| `AFTER_MODEL_CALL`（内层） | 1 | 再执行一次 `prepare_agent`，把刚给模型的、可能有改动的工具设为串行（不变量 2） |
| `BEFORE_TOOL_CALL`（内层） | 1 | 在其他 rail 决定调用会运行之后记录意图并扫描 |
| `AFTER_TOOL_CALL` / `ON_TOOL_EXCEPTION`（内层） | 1000000 | 在其他 rail 改写结果之前扫描并完成记录 |
| `AFTER_INVOKE`（外层） | 1 | 清掉本会话的执行中标记（不变量 13）、保存最新扫描为基线、发 `ROUND_READY`（附本轮 `RoundView`） |

### 模型工具（`harness/revert/tool.py`）

模型申请撤销时，确认卡显示动作、连带原因、已知阻碍和会被覆盖的人为改动（如 `撤销会覆盖或删除之后的人为改动：out/drafts（新加）、out/report.md（改过）`）。定时任务的删除动作显示实际任务 ID。

两种语言，都经 `prompts.resolve_language` 归一为 `cn` 或 `en`：

- **Agent 语言**（`RevertManager.language`）：取自 `DeepAgentConfig.language`，用于两个工具的描述、清单文字和写给模型的撤销说明。
- **确认语言**（`RevertManager.display_language()`）：确认卡的正文和选项。宿主用构造参数 `display_language` 传一个无参函数，
  每次弹卡时调用，返回确认人当前的界面语言；不传时等于 Agent 语言。例：Agent 语言为 `en`、网页切到中文时，
  确认卡写「删除定时任务 inventory-control」、选项为「同意撤销」，模型收到的说明仍是英文。

阻碍原因的英文原句是 `reasons.py` 中的模板常量，产生原因的模块直接使用这些常量。`reasons.reason_text` 按同一份模板匹配并译成中文，
只有可能装着另一条原因的字段逐层翻译（`NOT_BACKED_UP` 的 `{error}`，例如 `TOO_LARGE`；`DECLARED_NONE` 的 `{reason}`），
其余字段（路径、命令、程序输出）原样填回；匹配不上的原句原样显示。清单的 `OperationView.reasons` 逐条给出原因，
宿主逐条翻译；`reason` 是它们用 `"; "` 拼接的结果，有的原因自身含 `"; "`，不能拆开再译。
撤销动作自己写的结果说明（`RevertAction.message`，如 `COMMAND_FAILED`、`CALL_DIR_GONE`、`DENIED`）也是这里的常量，同样用 `reason_text` 翻译；
工具和程序自己的输出（如 pip 的报错、撤销工具的回复）不翻译。动作的 `detail` 用 `presentation.detail_text` 显示：模型给的命令写来源与执行目录
（`模型给出；在 /work/inventory 执行`），包清单生成的命令写 `按包清单生成`，恢复环境写包的变化（`foo 1.1 → 1.0，卸载 bar 2.0`）；
命令、路径、包名、版本、撤销工具参数和权限变化原样保留。记录与撤销单里始终存英文，宿主在中文界面显示前转换。

`model_tool` 为真时 `RevertRail.init` 注册两个工具（卸载时按卡片身份移除）：

| 工具 | 参数 | 结果 |
|---|---|---|
| `list_revertible_operations` | `rounds`（可选，缺省 5） | 最近几轮的操作：`#n 工具: 摘要 — revertible: …[ — stays after the revert: <原因>] / cannot be reverted: … / reverted by #m` |
| `revert_operations` | `op_ids`（必填）、`reason`（必填） | 经确认后执行，返回撤销说明；未经确认的调用返回错误 |

两个工具的卡片显式声明 `exposure=ToolExposure.DIRECT`：开启渐进式工具加载（`progressive_tool_enabled`）时也直接给模型，不藏在 `tool_search` 后面。
`revert_operations` 的卡片 `parallel_safe=False`：撤销像一次调用那样前后扫描，同一步的其他调用不能同时运行。
两个工具都在 `UNTRACKED_TOOLS` 中：列清单不是操作，撤销由 `apply_revert` 自己记录。中断通过 `payload_schema` 发布 `RevertConfirmPayload` 的格式（不含 `auto_confirm`、`persist_allow`，见不变量 12）。宿主可传该类型或同结构的字典，例如 `{"approved": true, "cancelled_actions": ["7:1"]}`。未知字段被拒绝，只有人工单支持 `verified_actions`。

### 撤销动作的顺序与执行

单个操作内依次执行：`STOP`（使用本地 shell 登记的所有权句柄，见不变量 25）→ `COMMAND`（声明的撤销命令或撤销工具、
由全局包列表生成的命令；模型给的 shell 撤销命令在原调用目录执行（不变量 20、29），生成的命令经原调用的 shell 在工作区根目录执行，包已回到调用前版本时不执行（不变量 21）；撤销工具的结果按回执判断（不变量 18）；shell 命令先过该 shell 的 `check_injection`（bash 或 PowerShell），再调用已挂载的 `PermissionInterruptRail.evaluate_global_policy_directly(tool_name, tool_args, *, session_id=None)`，按原操作的会话刷新宿主提供的权限快照，并用同一权限引擎按实际 shell 的工具名复查全局策略，`DENY` 或检查出错则不执行（不变量 30）；宿主传了 `command_check(deep_agent, tool_name, command)` 时再由它检查，支持同步或可等待的返回值，返回原因则不执行，它抛异常也不执行。例：WorkSwarm 自动权限模式把权限 rail 包在自己的 rail 里，内置复查找不到，由 `command_check` 将实际 shell 的工具名与命令传给被包住的 rail）→
`WRITE`/`DELETE`（写回改前内容或删除，目录连同里面的东西一起删除，见不变量 15）→ `MODE`（恢复目录自身的权限，见不变量 17）→
`REMOVE_ENV`/`RESTORE_ENV`（见不变量 14）→ `EXTERNAL`（按调用前备份写回外部路径，不管它现在是什么，见不变量 16）。
人为改动不改变这些动作（不变量 7）。
`RESTORE_ENV` 的 `detail` 写明逐包变化，例如 `foo 1.1 → 1.0`、`uninstall bar 2.0`；整体恢复的环境写 `the whole environment, as before the call: …`。
命令与工具在 agent 的执行环境中直接调用，不经过模型与 rail。`RevertApproval.cancelled_actions` 只接受单中命令的编号；只允许在人工单上核实结果未知的命令。无效或冲突的选择会在执行前拒绝。

## 数据结构

| 数据 | 键 / 位置 | 说明 |
|---|---|---|
| `OperationRecord` | `revert:<所属会话键>:session:<Core 会话键>:op:<12 位号>`，序号 `revert:<所属会话键>:session:<Core 会话键>:op_seq` | `changes`、`revert_tool`/`revert_args`/`revert_check`（不变量 18）、`cwd`（不变量 20）、`pip_sources`（不变量 14）、`unattributed`（不变量 10）、`generated_revert`/`generated_managers`/`generated_cannot`（不变量 21、28、29）、`packages_before`/`packages_after`（不变量 14、7）、`external_backups`、`workspace_key`、`pid`/`ownership_receipt`、`revert_of`、`initiator`、`reverted_by`；`status` 为 `INTENDED` 且不在本进程执行中时视为已中断、结果未知（不变量 13） |
| `Change` | 内嵌 | `PATH`（值为清单条目列表 `[kind, digest, size, mtime_ns, ino, mode, link, ctime_ns]`，旧记录没有 `ctime_ns`；比较软链接时不看权限位）、`PACKAGE`、`ENVIRONMENT`（`"present"`/`None`）、`GLOBAL`（`<manager>::<name>`）、`EXTERNAL`、`PROCESS` |
| 声明（`effects.py`） | `DeclarationTable.for_call` 计算，不存储 | `CallDeclaration(declaration, detail, tracked, gap)`：`detail` 是选这条声明的原因，`gap` 是可选但撤不全的缺口（不变量 28）；`EffectDeclaration` 含 `category`、`revert_tool`/`revert_args`/`revert_constants`、`revert_check` |
| `PathBackup` | 内嵌于 `OperationRecord.external_backups` | `path`；`before`（调用前的条目，`None` 为不存在）与 `error`（调用前没备份的原因）；`after`/`after_taken`（调用后的条目）与 `after_error`（调用后没读回的原因，不变量 16） |
| `RoundRecord` | `revert:<所属会话键>:session:<Core 会话键>:round:<6 位号>`，`revert:<所属会话键>:session:<Core 会话键>:round_seq` | 轮号、用户输入前 200 字、起止时间 |
| `RoundView` / `OperationView` | `list_rounds` 计算，不存储 | 每个操作：`status`、`revertible`、`reason`、`reasons`（逐条原因）、`interrupted`、`reverted_by`、`reverted_partly`、`revert_of`、`files`、`revert`；宿主按 `interrupted` 区分已中断与仍在运行 |
| `RevertPlan` | `revert:<所属会话键>:plan:<id>` | `workspace_key`、`selected`、`operations`（降序）、`changed_after`（不变量 7）、`signature`、`status`、`revert_op_id`。每个操作（`PlannedOperation`）：`pulled_in`、`pulled_by`、`shared`、`irreversible`、`actions`（环境动作带 `environment_manager`，待核实命令带 `requires_verification`，每个 `RevertAction` 带 `overwrites`；调用后读不回的外部路径带 `unchecked`，不变量 16）、`blockers`，执行后 `reverted`、`partial` |
| 待写说明 | `revert:<所属会话键>:session:<Core 会话键>:notes` | `[{"id", "text"}]`，id 为撤销单号；写进上下文并保存后移除（不变量 1） |
| 基线清单 | `revert:<所属会话键>:session:<Core 会话键>:workspace:<工作区键>:baseline` | 每轮结束保存，下次进程复用其 stat 缓存 |
| 文件内容 | `storage_dir/objects/<所属会话键>/<sha256 前两位>/<sha256 其余 62 位>`（工作区文件与外部路径的副本共用） | 按内容寻址，0400；能克隆时克隆，文件系统不支持克隆时停用，单个文件克隆失败（如跨卷）只复制这一个 |

宿主指定的 `storage_owner` 是撤销数据的所有者，省略时使用 Core 会话 ID。上表中的会话键是对应 ID 的完整 SHA-256；锁仍以工作区为单位。
宿主和 Core 的 ID 可能不同，每轮开始在 `revert:<所属会话键>:records_id` 登记实际 Core ID。
宿主受理永久删除后调用 `block_session(owner)` 拦住新轮次和确认，调用 `drain_reverts(owner)` 等待已进入执行的确认结束。
停轮后 `delete_session(owner)` 等待后台备份写入退出，删除该所有者的对象目录与 KV 前缀并释放工作区锁。删除可重复执行，失败向上传递。
归档保留撤销数据。删除会话保留项目文件和外部路径的当前内容。

## 与其它 spec 的关系

- `S_04`（rails）：事件路由与优先级规则；本模块只用已有事件。
- `S_05`（工具契约）：依赖 `ToolCard.parallel_safe` 与 bash/PowerShell/code 卡片的 `input_params`；开启时给三者追加 `side_effect`、`reverse_command`、`external_paths`。
- `S_08`（安全引擎）：撤销命令复用 `check_injection` 与当前 `PermissionInterruptRail` 的全局权限策略。
- MCP：`McpToolCard.annotations`（`core/foundation/tool/mcp/base.py`，由 stdio / sse / playwright / streamable-http 客户端填写）。声明表未登记的 MCP 工具：服务器标 `readOnlyHint=True` 时不记录，否则记录并视为不可撤销；宿主声明优先。
- `S_09`（工作空间）：扫描目录取 `workspace_root` 或 agent 工作区，`memory`、`coding_memory` 节点排除在扫描外。
