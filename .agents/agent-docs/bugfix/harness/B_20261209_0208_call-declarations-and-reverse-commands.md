---
id: B_20261209_0208_call-declarations-and-reverse-commands
title: 调用声明与反向命令：失败调用的反向命令、漏判对外命令、未声明的调用整条不可撤
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/effects.py
  - openjiuwen/harness/revert/reasons.py
  - openjiuwen/harness/revert/models.py
  - openjiuwen/harness/revert/dependencies.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/planning.py
  - openjiuwen/harness/revert/rail.py
  - tests/unit_tests/harness/revert/test_revert_call_declarations.py
  - tests/unit_tests/harness/revert/test_model_revert.py
  - tests/unit_tests/harness/revert/test_revert_global_lists.py
  - tests/unit_tests/harness/revert/test_revert_reverse_command_dir.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 调用声明与反向命令 修复记录

本文用到的词：
- **声明**：shell 调用（bash、PowerShell）和 code 调用在参数 `side_effect` 里说明自己在工作区外做了什么：
  `none`（没有）、`reversible`（有，`reverse_command` 给出撤销它的命令）、`irreversible`（有，撤不回）。
- **反向命令**：`reverse_command` 的值，撤销时由 core 代为执行。
- **对外命令**：会影响本机以外的命令，例如 `git push`、`npm publish`、写数据的 `curl`。声明为 `none` 的调用里出现对外命令时，按不可撤处理。
- **生成的命令**：core 比较调用前后的全局包列表（npm -g、pip、brew 等）自己生成的反向命令，不是模型给的。

贯穿全文的例子：模型在项目 `shop/` 里工作，依次调用：

| 编号 | 调用 | 声明 |
|---|---|---|
| #1 | `docker run -d --name demo shop:dev` | `reversible`，`docker rm -f demo` |
| #2 | `sudo -u deploy git push origin main` | `none` |
| #3 | `printf x > notes.txt`（PowerShell 里是 `Set-Content notes.txt x`） | 没有声明 |
| #4 | `sudo npm i -g serve` | `reversible`，`sudo npm rm -g serve` |

`demo` 这个名字早已被别人的容器占用，所以 #1 失败了。

## 现象与影响

修复前：

- **#1 失败了，反向命令还留着**：撤销 #1 会执行 `docker rm -f demo`，删掉别人的容器。
- **#2 的 push 没被认出来**：对外命令只看每段命令的第一个词，`sudo`、`env`、`timeout`、`bash -c '…'`、`eval '…'` 包一层就漏掉；
  `git -C repo push` 认得出，但 `git commit -m push` 也被当成 push。`gh pr create`、`npm publish`、`curl -XPOST`（选项和值连写）、
  `rsync` 到远程主机都不在判断里。`none` 声明于是被接受，#2 显示为"没有外部效果"。
- **#3 整条不可撤**：没有声明的调用被当成不可撤，连它在工作区里写的 `notes.txt` 也不能直接选中撤销。
  PowerShell 根本不在按调用声明的工具里：卡片上没有 `side_effect`，所有 PowerShell 调用都不可撤。
- **#4 的撤销失败**：生成的命令是 `npm uninstall -g serve`，没带 `sudo`，权限不够。即使反向命令 `sudo npm rm -g serve` 已经卸掉了它，
  生成的命令也照样再执行一次并报失败，整单"部分完成"。
- 其他同类问题：
  - 反向命令可以是多行，写在第二行的命令确认单上看不清；反向命令总是经 bash 执行，PowerShell 调用的反向命令跑错 shell，原调用的 `timeout` 也丢了。
  - 工具参数里少一个右括号时，运行工具的一侧会修好再用，撤销一侧读成 `{}`，声明丢失。
  - 第一轮里 MCP 工具的卡片在模型调用前才生成，这时还没设成串行，同一步里的两个 MCP 调用会并行，改动记到错误的调用上。
  - 沙箱里装的全局包被拿去和本机的包列表比较，生成的命令会改本机。
  - pip 是不是全局，看的是 agent 进程的 `VIRTUAL_ENV`，不是命令实际找到的 pip。
  - Windows 上 `npm` 是 `npm.cmd`，列包时找不到。
  - 撤销工具（非 shell）一直不返回时，确认后的执行一直卡住。
  - 权限策略检查和宿主检查报错时写同一条原因，看不出是哪一步。
  - `todo_write`、`lsp`、`skill_tool` 等只读或只记计划的工具被当成可能有改动，扫描并列进清单；code 调用在清单里没有摘要；
    没有反向命令的可撤操作在确认单上写成"调用 bash"。
- 影响：撤销可能删掉别人的东西（#1）、把对外效果说成没有（#2）、该撤的撤不了（#3）、报告失败但其实已撤好（#4）。

## 关联设计与当前契约

设计 D-04 规定 shell 和 code 调用自报 `side_effect`；声明为 `none` 但含对外命令时按不可撤处理；未声明时不可撤。
S_20 的不变量 2 列出不记录的工具，不变量 21 写全局包的记录。本次修订 S_20 不变量 2、6、20、21，新增不变量 28–30，数据表加 `generated_managers`，
rail 事件表加 `AFTER_MODEL_CALL`；F 文档实施演进加一节。

## 根因与修复决策

**失败的调用不留反向命令**（#1）。调用失败时，它要创建的东西可能不存在，也可能是同名的别人的东西。
`_keep_revert` 在调用失败时不保存反向命令，把操作降为 `NONE`，`generated_cannot` 记
`the call failed, so its reverse command was not kept; if it created something anyway, delete that by hand`。
它在工作区里的改动照常可撤；确认单列出这条原因，提醒人自己检查。

**对外命令按实际执行的程序判断**（#2）。`effects.split_program` 先跳过变量赋值和包装命令（`sudo`、`doas`、`env`、`nice`、`timeout`、`stdbuf`、
`time`、`exec`、`command`、`nohup`）及它们的选项和参数，再取程序名（去掉目录和 `.exe`，转小写）。`outward_reason` 在此基础上：

- 递归检查 `bash -c`/`sh -c`/`eval`/`pwsh -c`/`-Command` 里的脚本，最多 3 层；
- `git` 只看子命令（跳过 `-C repo` 这类带值的全局选项）：`push` 是推送，`send-email` 是发布；
- `npm`/`pnpm`/`yarn`/`cargo`/`twine`/`gem`/`poetry`/`uv`/`hatch`/`flit` 的发布子命令；
- `gh` 除了只读动作（`view`、`list` 等）和本地命令组（`auth`、`config` 等）都算对外；`gh api` 只有写数据（`-X POST`、`-f`/`-F`/`--field`/`--input`）才算；
- `curl`/`wget` 的写方法和数据选项包括连写形式（`-XPOST`、`-dname=x`）和 wget 的 `--post-data` 等；
  PowerShell 的 `Invoke-WebRequest`/`Invoke-RestMethod` 带 `-Method`/`-Body`/`-InFile`/`-Form` 时算写；
- `rsync` 的目标是远程路径（`host:path` 或 `rsync://`）时算对外；Windows 盘符 `C:\` 不算远程。

**未声明的调用照常撤销工作区**（#3）。`for_call` 对没有声明的调用返回 `NONE` 加缺口 `gap`：
`it did not declare its effect outside the workspace (side_effect); only what it changed in the workspace and in its listed paths is reverted`。
它在工作区和 `external_paths` 里的改动照样记录、可以直接选中撤销（属于不变量 6 的例外），确认单写出这条缺口。
含对外命令时仍是不可撤。PowerShell 加入按调用声明的工具（`effects.SHELL_TOOLS`），卡片同样追加三个参数。

**反向命令只收一行，按原调用的方式执行**。反向命令含换行时不保存，原因 `its reverse command was not one line, so it was not kept`；
首尾空白去掉。它经原调用的 shell 执行（PowerShell 调用经 PowerShell），沿用原调用的 `shell_type` 和 `timeout`。
参数说明同步写明"单行命令"和"在这次调用的同一目录下执行"。

**全局包**（#4）：

- 命令里在包管理器前出现 `sudo`/`doas` 时，生成的命令每一步前加 `sudo -n `（不提示输入密码；需要密码时失败并报出原因）。
- `OperationRecord.generated_managers` 记录每条生成命令对应的管理器。执行前先读该管理器的当前列表，调用改过的每个包都已是调用前版本时不执行，
  动作记 `REVERTED`，说明 `not run: these packages already have their versions from before the call`。conda 按修订号恢复，每次改动都会推进修订号，仍然执行。
- pip 按命令实际找到的程序判断：`shutil.which` 找到的 pip 在工作区里的虚拟环境中时不算全局；否则按找到的完整路径列表和撤销。
  不再看 agent 进程的 `VIRTUAL_ENV`（命令可能先 `source` 了别的环境，或根本没激活）。以相对路径给出的 pip 不算全局。
- 列包时程序名没有路径的，先用 `shutil.which` 解析（Windows 上找到 `npm.cmd`）。
- 沙箱里的调用不读本机的全局包列表，`generated_cannot` 记 `the call ran in a sandbox, so what it installed, removed or changed there with <管理器> is not recorded and is not reverted`。
  沙箱里的调用目录按给出的样子记录，不在本机上检查是否存在。

**其余**：

- 工具参数用 `AbilityManager._parse_tool_arguments_with_repair` 解析，与运行工具时读到的一致。
- `RevertRail` 增加 `AFTER_MODEL_CALL`：每次模型调用后再执行一次 `prepare_agent`，第一轮才生成的 MCP 卡片在工具执行前设为串行。
- 非 shell 撤销工具限时 300 秒，超时记 `UNKNOWN`（可能已经生效，需人工核实，不自动重发）；shell 命令有自己的超时，不加。
- 权限策略检查报错写 `the permission policy could not check the command: …`，宿主检查报错写 `the host's command check failed: …`，两者都不执行命令。
  PowerShell 命令用 PowerShell 的 `check_injection`，策略按 `powershell` 工具名查。
- 不记录的工具加上 `todo_write`、`submit_goal_report`、`new_context`、`lsp`、`skill_tool`、`consult_reference_models`、`pcs_read`、`pcs_search`、
  `search_session_history`、`search_group_messages`、`read_execution_record`。code 调用的摘要显示代码。没有反向命令的可撤操作确认单不再写"调用 bash"，
  阻碍原因写实际原因（如多行）。

考虑过但没有采用：

- 对 `reversible` 声明也做对外检查：人在确认单上能看到完整的反向命令；`docker` 在对外列表里，这样会让 `docker run --name demo` 这类能用 `docker rm` 撤销的调用全部不可撤。
- 失败的调用仍保留反向命令、只在确认单上提示：反向命令会在人确认后执行，删别人东西的风险由一句提示兜底不够。
- 生成的命令在包已回到原版本时照常执行、失败时忽略：结果会写"失败"，人看不出其实已经撤好。

## 回归证据与适用范围

候选：agent-core-undo `feature/tool-revert-pr` 上本次的修复与测试提交。swarm 无需改动。

单元测试（新增 `test_revert_call_declarations.py`，39 项）：

- 对外命令的 19 种写法（包装命令、内联脚本、`git commit -m push` 不算、`gh pr view` 不算、`gh api` 只算写、`npm publish`、`rsync` 远程与本地、`curl -XPOST` 等）。
- shell 调用经自己的 shell 撤销；未声明的调用带缺口、可撤；只读与计划工具不记录；参数修复后读取；反向命令一行。
- sudo 安装经 sudo 撤销；pip 按找到的程序判断（`VIRTUAL_ENV` 指向别处时仍按找到的 pip）；Windows 包管理器按完整路径启动；code 调用摘要。
- 沙箱调用不读本机包列表；撤销工具不返回时记 `UNKNOWN`。
- 集成：失败调用不留反向命令（工作区改动照常撤销，反向命令一次没执行）；未声明的调用可直接选中、撤销工作区文件，确认单列出缺口；反向命令带原调用的 `timeout`、多行命令不保存；
  模型的反向命令已卸载包时生成命令不执行；MCP 工具从第一轮起逐个执行。

修改的旧测试：`test_model_revert.py`（未声明原因的新写法）、`test_revert_reverse_command_dir.py`（`workdir` 被拒的调用失败了，现在不留反向命令）、
`test_revert_global_lists.py`（绝对路径的 venv pip 现在按路径记录，`resolve_global` 判定工作区里的 venv 不是全局）。

撤销模块、rail 事件路由与工具注解测试共 219 项通过。变异检查 9 项全部发现：未声明的调用整条不可撤、不在模型调用后设串行、失败调用保留反向命令、包已回到原版本仍执行、
不展开 `eval`、git 子命令按出现与否判断、沙箱照读本机列表、反向命令不沿用原调用设置、生成命令不加 sudo。

## 防错模式与资料同步

- 代为执行的命令只在能确定它撤的是这次调用的效果时保存；调用失败就确定不了。
- 判断命令做什么要看实际执行的程序，不能看第一个词。
- 已同步：S_20 不变量 2、6、20、21、28–30，数据表，rail 事件表；`F_20261130_0350_tool-undo` 实施演进。

## 遗留与后续

- AgentCard 形式注册的子智能体不经 `ToolCard.parallel_safe` 判断，总是并行；harness 子智能体走 `task_tool`，已是串行。改动需在 core 的 `AbilityManager`。
- 全局包按包名重新安装时可能装到同名的其他来源（依赖混淆）；确认单显示完整命令，由人判断。
- 全局包列表没有跨会话互斥：两个会话同时装全局包时，改动可能记到对方的调用上。
- 对外命令仍是按程序名和子命令的启发式判断，模型在脚本文件里执行的对外操作认不出；对外列表可由宿主扩展（`outward_commands`）。
