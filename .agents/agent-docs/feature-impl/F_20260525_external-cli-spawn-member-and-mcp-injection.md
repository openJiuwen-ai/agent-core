---
title: External-CLI as a spawn_member Role + Static Spec Config + MCP Auto-Injection
author: alan_cheng
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: F_22_external-cli-spawn-member-and-mcp-injection
type: F
modules:
- openjiuwen/agent_teams
files: []
designs: null
design_note: 历史设计关联待核实，不等同于没有关联设计
author_email: chengshuo5@huawei.com
path_date: '2026-05-25'
path_topic: external-cli-spawn-member-and-mcp-injection
path_date_note: 原稿 .agents/agent-docs/features/agent_teams/F_22_external-cli-spawn-member-and-mcp-injection.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/agent_teams/F_22_external-cli-spawn-member-and-mcp-injection.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: b849ad28f280d1daa2a5a5166b34de01323f7279
  migration_sha256: a8154d1d4f76b002167e7a519b24b649554f98fcd8284f06c15dc49d16320ccc
- migration_source: .agents/agent-docs/features/agent_teams/F_22_external-cli-spawn-member-and-mcp-injection.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: b849ad28f280d1daa2a5a5166b34de01323f7279
  migration_sha256: a8154d1d4f76b002167e7a519b24b649554f98fcd8284f06c15dc49d16320ccc
migration_source: .agents/agent-docs/features/agent_teams/F_22_external-cli-spawn-member-and-mcp-injection.md
migration_revision: b6db658bd0ff6cdfc8c1bc6257084286a2cb78c5
migration_blob: b849ad28f280d1daa2a5a5166b34de01323f7279
migration_sha256: a8154d1d4f76b002167e7a519b24b649554f98fcd8284f06c15dc49d16320ccc
---

# External-CLI as a spawn_member Role + Static Spec Config + MCP Auto-Injection

> **后续变更（F_26）**：本特性当时复用 `spawn_member` + `role_type` 区分、并明确拒绝独立工具；F_26 基于「降低 LLM 调用负担」反转该决策，把 spawn 按 role_type 拆为四个独立工具，外部 CLI 对应 `spawn_external_cli`。下文「复用 spawn_member」「拒绝独立工具」是当时的决策记录，现状以 F_26 / S_08 为准。

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-05-25 |
| 范围 | `openjiuwen/agent_teams/schema/team.py`、`schema/blueprint.py`、`tools/team.py`、`tools/team_tools.py`、`tools/locales/`（cn/en + descs）、`agent/agent_configurator.py`、`external/cli_agent/adapters.py`、`external/cli_agent/spawn.py`、`spawn/external_cli_spawn.py`、`tests/unit_tests/agent_teams/external/`、`tests/unit_tests/agent_teams/test_team_tools.py`、`tests/system_tests/agent_swarm/agent_team_external_cli_e2e.py` |
| 测试基线 | `pytest tests/unit_tests/agent_teams/`：1190 passed, 16 skipped |
| Refs | `#751` |

## 背景

[[F_21_external-agent-access]] 落地了外部 CLI 成员的接入面与 spawn/配置接线，但把两件事
列为"剩余"：

1. **leader 工具**：`spawn_external_cli_agent` 只是 `TeamBackend` 的 SDK/operator 方法，
   leader LLM 无法自主拉起外部 CLI 成员。
2. **MCP 配置注入**：spawn 路径只注入了 `OPENJIUWEN_TEAM_JOIN` env，未把团队 MCP server
   （`openjiuwen-team-mcp`）注册进各 CLI——外部 CLI 实际拿不到协同工具，只能靠用户全局配置。

本特性把这两项补齐，并按"配置静态预置在 team spec、spawn 调用只传标识"的取向收口：外部 CLI
的全部启动知识（命令、cwd、MCP 注入、env）静态声明在 `TeamAgentSpec.external_cli_agents`，
运行时 `spawn_member(role_type='external_cli', cli_agent=<name>)` 只按名引用。

## 数据结构

- `schema/team.py:ExternalCliAgentSpec`：一条 CLI 种类的静态启动配置——`cli_agent`（种类标识，
  如 `claude`/`codex`）、`command`（可选 argv 覆盖）、`cwd`、`inject_mcp`、`mcp_server_command`
  （默认 `["openjiuwen-team-mcp"]`）、`env`、`ssh_transport`（可选远程 SSH 端点）。一条配置
  服务该种类下拉起的所有成员；每个成员仍各自起进程、各自带 team-join 身份。
  `ssh_transport=None` 时保持本地 fork；配置后 `command`、`cwd`、`env`、`mcp_server_command`
  都按远程主机解释。
- `schema/blueprint.py:TeamAgentSpec.external_cli_agents: list[ExternalCliAgentSpec]`：非空声明集
  即外部 CLI 成员的**能力上限**（capability ceiling，镜像 `enable_bridge` 的语义，但配置而非布尔）。
  `model_validator` 拒绝重复 `cli_agent` 名。
- `TeamBackend._external_cli_configs: dict[cli_agent, ExternalCliAgentSpec]`：由 spec 传入，
  `external_cli_config()` / `external_cli_kinds()` 查询。与既有的 `_external_cli_specs`
  （member→cli_agent 注册表，见 F_21）分工：configs 是"种类怎么启动"，specs 是"哪个成员是外部 CLI"。

## 决策

- **复用 `spawn_member` 工具、用 `role_type` 区分**（用户定）：`role_type` enum 增加
  `external_cli`，新增 `cli_agent` 参数。`SpawnMemberTool._spawn_external_cli` 校验 `cli_agent`
  与 `desc` 非空后转调 `backend.spawn_external_cli_agent`。不新建独立工具——外部 CLI 成员的团队
  角色仍是 TEAMMATE，`external_cli` 只是工具层的装配分支（与 bridge_agent 同构）。
- **能力上限 = 静态配置集**（用户定）：`spawn_external_cli_agent` 先校验 `cli_agent ∈
  _external_cli_configs`（未声明直接拒绝），再校验是已知 adapter。配置不在 spawn 调用里传，
  避免在工具参数上堆 CLI 启动细节。
- **SDK 依赖在注册时校验**：SDK 型后端（claude / codex）在 `backends.py` 里声明
  `SdkRequirement`，`spawn_external_cli_agent` 用 `missing_sdk_requirement` 以 `find_spec`
  探测（不实际 import），缺失即拒绝注册并提示安装 `openjiuwen[<extra>]`。成员进程是在首条消息
  触发的 autostart 里才拉起的，若不前置校验，缺依赖会被推迟成 `send_message` 的内部错误。
- **MCP 注入下沉到 adapter + spawn 路径**（用户定）：`CliAgentAdapter.mcp_inject` 字段 +
  `mcp_launch_args(...)` 方法按 CLI 产出注册 argv——claude 用 `--mcp-config <inline-json>`，
  codex 用 `-c mcp_servers.<key>.command=...`（dotted key 把 `-` 归一为 `_`）。
  `build_cli_runtime` 新增 `inject_mcp`/`mcp_server_name`/`mcp_server_command`/`extra_env`，
  在流式路径把 mcp_args 追加进启动命令。**descriptor env 不写进 MCP 配置**：MCP server 是 CLI
  的子进程，继承 CLI 进程 env（含 `OPENJIUWEN_TEAM_JOIN`），每个成员的 server 自动绑定到该成员
  身份。一次性 CLI（openclaw/hermes）的 MCP 走带外注册（`hermes mcp add` 等），`mcp_inject=none`。
- **静态配置在 spawn 时取用**：`external_cli_spawn` 按 `ctx.cli_agent` 在 `team_agent.spec.
  external_cli_agents` 里查到配置，把 `command`/`cwd`/`inject_mcp`/`mcp_server_command`/`env`
  透传给 `build_cli_runtime`；查不到则回退默认（成员注册时已校验过存在）。
- **descriptor env 优先级**：`build_cli_runtime` 里 `env = {**os.environ, **extra_env,
  **descriptor.to_env()}`——descriptor 最后应用，`extra_env` 配错也盖不掉团队身份。
- **SSH transport 只远程化进程，不远程化基础设施**：`build_cli_runtime` 在 streaming CLI 路径上
  可选择 `SshTransport`，用 `asyncssh.create_process(..., encoding=None)` 在远程主机启动同一份
  adapter argv。SSH 模式下不继承整份本地 `os.environ`，只透传 `env` 配置和
  `OPENJIUWEN_TEAM_JOIN` descriptor；transport 额外用 shell `export OPENJIUWEN_TEAM_JOIN=...`
  兜底，避免 sshd 拒绝普通 env 时 MCP 子进程拿不到成员身份。`inject_mcp=True` 仍按 adapter
  拼 `--mcp-config` / `-c mcp_servers...`，但对应的 `openjiuwen-team-mcp` 必须在远程主机可执行
  （或 `mcp_server_command` 指向远程绝对路径）。DB / messager 端点是否可从远程访问由部署保证。

## 拒绝的方案

- **新建独立的 `spawn_external_cli` 工具**：拒绝。用户明确要求复用 `spawn_member` + role_type
  区分；外部 CLI 成员的团队语义就是 teammate，独立工具会割裂角色模型、重复权限/描述。
- **把 CLI 启动参数（命令、cwd、MCP 配置）放进 spawn 调用**：拒绝。用户要求静态预置在 team spec、
  spawn 只传种类标识。把启动细节堆到工具参数上会让 LLM 调用面臃肿且易错。
- **在 MCP 配置里内联 descriptor env**：拒绝。会把（较大的）descriptor JSON 灌进命令行；
  env 继承本就能让子进程 MCP server 拿到 per-member descriptor，更干净。
- **额外加一个 `enable_external_cli` 布尔开关**：拒绝。`external_cli_agents` 非空集本身就是能力
  上限，再加布尔是冗余的第二真相源。

## 验证

- 新增/更新单测：
  - `external/test_cli_agent.py`：claude/codex `mcp_launch_args` 形态、一次性 CLI 无注入。
  - `external/test_external_backend.py`：能力上限（未声明 cli_agent 被拒）、未知 adapter、persona 必填、
    重构为 backend 工厂 fixture 以支持不同声明集。
  - `test_team_tools.py`：role_type enum 含 `external_cli` + `cli_agent` 参数；工具层 external_cli
    分支（cli_agent 必填 / 未声明拒绝 / 声明后成功注册）。
- `pytest tests/unit_tests/agent_teams/`：1190 passed, 16 skipped。
- 系统测试 `tests/system_tests/agent_swarm/agent_team_external_cli_e2e.py`：组建 4 人临时团队
  （2 claude + 2 codex），各在团队 workspace 写一个文件、leader 校验存在、`clean_team` 解散。
  需真实 claude/codex 二进制 + leader LLM endpoint（`API_BASE`/`LEADER_API_KEY` 或 `API_KEY`/
  `MODEL_NAME`）+ PATH 上的 `openjiuwen-team-mcp`（脚本默认改用 `python -m
  openjiuwen.agent_teams.mcp`，免装 console script），故仅手动运行、不进 CI；脚本以退出码 0/1 自校验。

## 真实运行验证与发现的修复

用真实 claude (2.1.150) + codex (0.133.0) + glm-5 leader 实跑后，确认机制可用，并修复了一批
**只有跨进程真跑才暴露**的问题（claude-1/claude-2 稳定 claim→complete→report；codex 路径多轮
完整跑通；4 文件均正确写入 workspace）：

1. **codex adapter 失配**：codex 0.133.0 无 `proto` 子命令。改用 `codex exec
   --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check`（一次性，trailing positional
   prompt；workspace 非 git repo 必须 `--skip-git-repo-check`）。一次性路径也接入 MCP 注入：
   `build_turn_command` 新增 `extra_args`、`ReinvokeCliRuntime.launch_extra_args` 每轮带上
   `-c mcp_servers...`。
2. **嵌套 CLI env 泄漏**：团队若运行在某 CLI agent 会话内（如 Claude Code），子 claude 会继承
   `CLAUDECODE`/`CLAUDE_CODE_*` 而进入嵌套降级态（写文件但不走 MCP）。`CliAgentAdapter.env_strip_prefixes`
   按 adapter 剥离父会话标记（claude 剥 `CLAUDECODE`/`CLAUDE_CODE_`，codex 不剥以保留 `CODEX_HOME`）。
3. **`no such table` / session 丢失**：`session_id` 走 contextvar，FastMCP 每个工具调用各自一个
   task，`connect()` 里设的 session 不跨调用存活 → 后续调用用空 session 算出不存在的动态表名。
   `_ClientHolder.get()` 每次调用重绑 `session_id`+language（`ExternalTeamClient` 暴露
   `session_id`/`language` 属性）。
4. **zmq bind 冲突 ×2**：① `send_message` auto-start 在成员状态翻转前并发重复 spawn 同一成员 →
   `SpawnManager.spawn_teammate` 加同步在飞守卫幂等；② 外部 client（MCP server 进程）与进程内
   shell 撞同一 `direct_addr` ROUTER → `descriptor_from_context` 给外部 client 用 ephemeral
   `tcp://127.0.0.1:*`（它只 publish + 读 DB，不收 direct）。
5. **CLI 失败不可感知 + stderr 死锁**：两个 runtime 此前丢弃 CLI stderr、忽略退出码——CLI 失败
   （额度耗尽/鉴权/崩溃）表现成"成员没干活"，且未读的 stderr 管道写满会卡死子进程。改为并发排空
   stderr + 检查退出码，非零即 `team_logger.warning` 带 stderr 尾部（真实 codex 没钱实测可见
   `exit code 1` + `ERROR: You've...`）。
6. **挂死无超时**：`ReinvokeCliRuntime` 单轮 `turn_timeout_s`（默认 180s），CLI 轮挂死自动
   terminate + 重拉自愈。

并提速：消除外部成员"join 后空等"那一轮（初始消息改为"查一次收件箱、无任务即结束本轮、勿等待"）、
god-view 引导 leader 一次批量建任务。

## 已知遗留

- **CLI 失败上报给 leader**：当前 CLI 失败只落日志（可感知），未接进协调层事件流让 leader 主动
  改派/跳过——leader 仍会等到任务完成或轮次结束。后续可把 member-CLI 失败做成团队事件。
- **高并发启动竞争**：多个 CLI agent + 各自重量级 MCP server 同时冷启动时，个别 `codex exec` 可能
  启动挂死（已由单轮超时兜底自愈，但首轮会浪费一个 timeout 周期）。
- **一次性 CLI 的 MCP 注入**：openclaw/hermes 走带外注册，未在 spawn 路径自动化。
- **predefined 外部 CLI 成员**：跨进程冷恢复仍需 predefined 声明（role_type=TEAMMATE 判别 union
  冲突），同 F_21 遗留。
