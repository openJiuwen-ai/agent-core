---
description: Shared instructions for AI coding assistants in agent-core.
---

# AGENTS.md

Shared instructions for AI coding assistants working in `agent-core`.
Keep this file specific, factual, and cross-tool. Prefer nearby code and
tests over assumptions.

`pyproject.toml` is the canonical source of truth for Python/tooling
settings, and `Makefile` defines the common lint/test entry points.

## What This Repo Is

- `openjiuwen/core/`: public SDK/runtime for agents, workflows, sessions,
  memory, retrieval, security, and system operations.
- `openjiuwen/harness/`: coding-agent framework built on core
  primitives; includes prompts, rails, tools, subagents, task loop, and
  workspace handling. Tool permission engine lives in `openjiuwen/harness/security/`;
  prompt/tool security rails live in `openjiuwen/harness/rails/security/`.
- `openjiuwen/harness_protocol/`: provider-neutral SPI (contracts and frozen
  value objects only) for driving third-party agent harnesses.
- `openjiuwen/harness_providers/`: built-in implementations of that SPI
  (`native` DeepAgent, `claudecode`, `codex`, `dsh`), the DeepAgent-style
  `HarnessIOAdapter`, and the manifest-driven `create_harness` factory, which
  also resolves third-party provider packages through the
  `openjiuwen.harness_providers` entry point.
- `openjiuwen/extensions/`: optional integrations such as storage,
  checkpointers, sandbox providers, and vendor-specific adapters.
- `openjiuwen/agent_evolving/` and `openjiuwen/dev_tools/`: optimization,
  evaluation, and developer tooling.
- `tests/unit_tests/`: fast deterministic coverage used in CI.
- `tests/system_tests/`: higher-level E2E tests; may require real
  credentials and are commonly skipped in CI.
- `examples/` and `docs/`: user-facing usage references. Update them when
  public behavior changes.

## Instruction Priority

- Follow system, tool, and user instructions first, then this file, then
  module-local docs.
- Before changing behavior, inspect the touched module, its exported
  surface in `__init__.py`, and nearby tests/examples.
- Prefer small, targeted diffs. Do not refactor unrelated areas
  opportunistically.

## Core Architecture

- Treat exports from `__init__.py`, documented APIs, examples, and README
  snippets as public API.
- `openjiuwen.core.single_agent` is the current single-agent API.
  `openjiuwen.core.single_agent.legacy` exists for compatibility only.
- Preserve the Card/Config split: cards define identity/metadata
  (`AgentCard`, `ToolCard`, `WorkflowCard`, `SysOperationCard`); runtime
  behavior belongs in configs, agents, managers, or resource instances.
- `Runner.resource_mgr` is shared process-global state. Use stable IDs
  and keep tests isolated.

## Commands

- Setup: `uv sync`
- Install tooling: `make install`
- Run all tests: `make test`
- Run targeted test: `make test TESTFLAGS="path/to/test.py"`
- Lint staged files: `make check`
- Check last N commits: `make check COMMITS=N`
- Type-check: `make type-check`
- Auto-fix: `make fix`

`make check` and `make type-check` operate on staged files by default.
Pass `COMMITS=N` to check recent commits instead.

## More Detail

- Architecture, subsystem maps, change rules: `.claude/rules/architecture.md`
- Code style: `.claude/rules/code-style.md` and `.claude/rules/python/coding-style.md`
- Testing: `.claude/rules/testing.md`
- Security: `.claude/rules/security.md`
- Error codes (StatusCode / BaseError): `.claude/rules/error-codes.md`
- Logging: `.claude/rules/logging.md`
- Git workflow: `.claude/rules/git-workflow.md`
- Reviewer/merger ownership files (`CODEREVIEWER`, `COMMITTER`, `USER.json`): `.claude/rules/ownership-files.md`
- Deep operational guides: `.claude/skills/`
- Permissions and env vars: `.claude/settings.json`

## AI coding 流程与文档基础设施


历史追溯优先复用已有 Git 版本与原路径，未入 Git 的原稿在授权清理前保留仓外备份；默认不把全文 history 快照、恢复 JSON 或 ZIP 备份带入提交。具体边界见 [历史证据与版本追溯](.agents/skills/jw-design/references/document-metadata.md#历史证据与版本追溯)。

以下边界只区分实际 M/D/F/S/B/P 文档资产与技能维护：技能说明、模板和流程规范自身按普通文档维护，不因维护技能创建资产、取号、登记业务模块、建立关联或生命周期、生成迁移映射、强制保存原文或执行资产写入同步。任务明确要求保留证据时据实保留；模板实例化的实际文档仍遵循对应资产规则。

仅维护已有文档的正文、命名、元信息、引用或索引，不因此补建业务 D/F/P 或进入业务方案设计。只读任务只检查和报告；检查失败先定位，不自动切换为写入或扩大授权。涉及产品行为时按其实际范围单独判断流程和验证。

本仓库项目级 skill 维护在 `.agents/skills/`，按当前任务阶段读取：

- `.agents/skills/jw-coding-flow/SKILL.md`：需求、设计、开发、检视与交付的流程入口。
- `.agents/skills/jw-design/SKILL.md`：仅设计阶段，包含设计概览、架构和特性方案参考。
- `.agents/skills/jw-dev/SKILL.md`：开发、测试、契约同步及 feature / bugfix 记忆维护。
- `.agents/skills/jw-review/SKILL.md`：代码检视入口；按 agent-core 技术定位、模块 AGENTS/spec 审视工作区、提交或分支差异，核对跨层影响、兼容与回归证据并交接复查，不限定 PR 场景。
- `.agents/skills/jw-testing/SKILL.md`：独立撰写与维护转测文档，输出暂存本地被忽略的 designs/testing/，不进入设计生命周期或索引。

**编码开发必须使用 jw-coding-flow**：凡是实现特性、修复缺陷、重构或补写测试等改动代码的任务，动手前先读取
`.agents/skills/jw-coding-flow/SKILL.md`，按其阶段路由与强制要求选择 jw-design / jw-dev 等阶段 skill，不得跳过直接改代码。

开发或检视 Symphony 相关改动前，必须先读 [Symphony 模块 AGENTS.md](openjiuwen/symphony/AGENTS.md)。
适用范围包括 `openjiuwen/symphony/`、`tests/unit_tests/symphony/`、`scripts/export_symphony_config.py`，
以及目录外调用方中影响 Symphony 行为的改动。

实际资产位于 `.agents/agent-docs/` 的 `designs/`、`specs/`、`feature-impl/`、`bugfix/`。
新 design 使用 `D-YYYYMMDD-HHMM-<slug>`；feature / bugfix 使用 `F_` / `B_` 加 `YYYYMMDD_HHMM` 和主题。时间均采用 Asia/Singapore，
精确到分钟；历史编号不调整，spec 沿用原命名规则。具体位置与交接规则见对应 skill。
不运行格式化工具或静态检查，不运行 ruff、pylint、mypy、make check 或 make format。


## D / F / B / S 文档约定

本节的元数据、注册、迁移及 `sync_documents.py` 写作同步要求仅适用于 M/D/F/S/B/P 受管文档资产。技能、模板及 workflow/rule 文件自身按普通文档维护，不因使用 Markdown 而触发资产命名、取号、关联登记、生命周期、迁移、原文归档或写入同步。同一任务另行修改受管资产时，仅对这些资产执行对应治理；按实际范围核对文档、引用及适用示例，修改文档校验脚本或文档测试时执行获准的相关回归。来源证据见 [C9 边界澄清记录](.agents/agent-docs/history/document-governance/source-c9-document-governance-boundaries.md#agents)。

文档根目录为 `.agents/agent-docs/`；元数据、作者与索引规则见 `.agents/skills/jw-design/references/document-metadata.md`。

| 类型 | 用途 | 位置 |
|---|---|---|
| D | 开发前方案、取舍与真实评审/确认 | `designs/proposals/` → `active/` → `archive/`，保留 D/SDD 标识 |
| F | 实际实施、开发决策、设计偏差、验证与遗留 | 新文件直接放 `feature-impl/F_YYYYMMDD_HHMM_<design-topic>[_<implementation-topic>].md`，不再分模块子目录 |
| B | 故障现象、根因、修复决策与回归证据 | `bugfix/<module>/B_YYYYMMDD_HHMM_<slug>.md` |
| S | 当前有效契约、接口、状态与不变量 | `specs/<module>/S_NN_<slug>.md`，沿用已有编号 |

受管文档（含说明与生成索引）必须有 YAML frontmatter。新建时用当前仓库有效的 Git user.name 和 user.email 填写 author 和 author_email。新模板以 `author_pending: true` 标识待署名资料，首次同步可用 `--document` 或限定范围的 `--scope`。工具确认署名后移除标记。后续维护保留原署名，历史缺失邮箱留待核实。
不再使用 owner 字段；历史 owner 就是 author，迁移时优先将原值保留为 author，不丢失或用 Git 推断值覆盖。只有原 owner/author 均不存在且无法可靠追溯时才以 null 和 author_note 明示；模板占位在创建时由工具填入。
新 F 的 designs 只填一个本仓 D 的稳定标识，正文与该 D 相互链接，并声明实际业务模块和涉及文件。外仓协作注明仓库和版本。历史 F 与 B 保留原有的多关联、空列表及未知语义。
modules/files 记录实际模块和代码范围，不能用作者表示长期维护权或把历史设计当成当前实现事实。
文档收尾按 [只读检查与必要同步](.agents/skills/jw-design/references/document-metadata.md#同步与索引)：只读任务只运行 `python -B .agents/skills/jw-design/scripts/sync_documents.py --check`；仅改正文或链接时检查通过即可。新建、改名、迁移、元数据或必要索引更新才在已有授权内执行下述写入同步，检查失败不自动扩大写入范围：

```bash
python .agents/skills/jw-design/scripts/sync_documents.py --document <本次新建文档路径>
```

执行 Python 前按本仓要求初始化环境；--document 只处理指定文档；批量维护用可重复的 --scope 指明文档根内的实际文件或子目录。省略两者时仅刷新索引，不清理或重署源文档作者。写入前阻断选中资料/实际输出的错误及本次新造成的引用问题；无关未改资料的既有断链仍由全仓 --check 报告。工具维护根总索引及 D/F/B/S 分类索引，F 平铺后通过作者、模块、文件和关联 D 定位，不手工改索引。
这项同步是写作收尾，不安装 watcher/Git hook，不授权提交；检视阶段保持候选只读。转测资料继续由 jw-testing 独立管理，不进入正式索引。

## 模块概览与架构

业务模块登记在 `.agents/agent-docs/architecture/MODULES.yaml`，各仓独立维护。
MODULES.yaml 只定义模块标识、名称、职责、parent 与必要的跨仓 imports。
逻辑关联和代码范围在源文档 modules/files 中维护，不从目录推断所属模块。
M 固定使用 `architecture/<模块父链>/overview.md` 和 `architecture.md`，不进入 D 生命周期。
总索引每篇文档只列一次，展示逻辑模块、代码路径及来源和文档的映射；分类索引保留原有分组。
旧声明优先复用带固定 Git 来源的 DOCUMENT_MODULE_MAP.yaml，明确标注历史登记映射；未覆盖或有歧义时保留待映射。
源文档原声明不改，不补造当前代码归属；不额外生成每模块 INDEX.md。
已核实的文档级关联和辅助/治理范围的不适用结论写入过渡映射的 documents，限定具体路径与原声明，保留代码路径；源文档指纹变化后重新核对。
企业专属职责统一关联 enterprise 下的逻辑子模块；混合文档通过 documents.associations 叠加企业关联，保留原公共关联。
外仓业务范围明确标为“外仓引用”，保留来源仓库和原路径，不标为辅助、不编造未提供的外仓模块 ID。跨仓新模块仅兼容已核实指纹的旧登记；损坏、身份错误或未核实的对端登记仍报错。
architecture/INDEX.md 仅导航实际存在的模块概览与架构文档，不为无文档模块生成空页面。
生成与只读校验复用 `sync_documents.py`，保留 develop 的作者与邮箱规则。
未迁移类型继续通过现有路径查阅，跨仓 imports 仅在实际引用外仓模块时读取。

受管 F 只写入 `.agents/agent-docs/feature-impl/`。旧目录及分类索引已退役，历史来源按迁移映射和固定 Git 版本追溯。业务模块已有的 `docs/features/` 原稿及入口保留。
