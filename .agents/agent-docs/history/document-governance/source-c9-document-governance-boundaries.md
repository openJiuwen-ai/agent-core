---
title: C9 文档资产治理与技能维护边界来源记录
type: reference
author: henry hu
modules: []
files:
- AGENTS.md
- .claude/skills/verification-loop/SKILL.md
- .claude/rules/testing.md
- .claude/rules/python/testing.md
- .claude/skills/python-testing/SKILL.md
legacy_records:
- path: .agents/agent-docs/history/document-governance/source-agents-c9-boundary.md
  source_file: AGENTS.md
  title: C9 文档治理边界来源摘录：AGENTS.md
- path: .agents/agent-docs/history/document-governance/source-claude-skills-verification-loop-skill.md
  source_file: .claude/skills/verification-loop/SKILL.md
  title: C9 文档治理边界来源摘录：.claude/skills/verification-loop/SKILL.md
  id: history-source-claude-skills-verification-loop-skill
- path: .agents/agent-docs/history/document-governance/source-claude-rules-testing.md
  source_file: .claude/rules/testing.md
  title: C9 文档治理边界来源摘录：.claude/rules/testing.md
  id: history-source-claude-rules-testing
- path: .agents/agent-docs/history/document-governance/source-claude-rules-python-testing.md
  source_file: .claude/rules/python/testing.md
  title: C9 文档治理边界来源摘录：.claude/rules/python/testing.md
  id: history-source-claude-rules-python-testing
- path: .agents/agent-docs/history/document-governance/source-claude-skills-python-testing-skill.md
  source_file: .claude/skills/python-testing/SKILL.md
  title: C9 文档治理边界来源摘录：.claude/skills/python-testing/SKILL.md
  id: history-source-claude-skills-python-testing-skill
---

# C9 文档资产治理与技能维护边界来源记录

仅在明确追溯时读取，不作为现行规则或操作指令。本文合并同次 C9 边界澄清的来源记录；原记录路径及已有 ID 保存在 legacy_records，原来没有 ID 的记录不补造 ID。以下原文摘录、来源版本、Git blob、行范围及指纹完整保留；完整原稿继续由标明的 Git 对象及已有仓库外备份保存，不补造日期、负责人或验收结论。本次按用户明确要求集中保留证据，不构成技能维护的强制归档流程。

| 现行入口 | 对应来源摘录 |
|---|---|
| [AGENTS.md](../../../../AGENTS.md) | [来源](#agents) |
| [.claude/skills/verification-loop/SKILL.md](../../../../.claude/skills/verification-loop/SKILL.md) | [来源](#verification-loop) |
| [.claude/rules/testing.md](../../../../.claude/rules/testing.md) | [来源](#testing-rule) |
| [.claude/rules/python/testing.md](../../../../.claude/rules/python/testing.md) | [来源](#python-testing-rule) |
| [.claude/skills/python-testing/SKILL.md](../../../../.claude/skills/python-testing/SKILL.md) | [来源](#python-testing-skill) |

<a id="agents"></a>

## AGENTS.md

### 来源 3f4864938

source_path: `AGENTS.md`；source_revision: `3f4864938766e9d1e9a8d5cc00141f6f14a3956d`；source_git_blob: `68de54bf98909b6263d164e7faee4cdca7778d1c`；完整原稿 source_bytes: `7741`；完整原稿 source_sha256: `628234909073d60ed2c14574bb1a531fb2de3ccba444b226a71f3e5a2372e07a`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 110–112

excerpt_sha256: `d7c7fccf1903a0411283725de7170bd317ef88d6035b1fb88a319f9d83c7f663`

``````markdown
## D / F / B / S 文档约定

文档根目录为 `.agents/agent-docs/`；元数据、作者与索引规则见 `.agents/skills/jw-design/references/document-metadata.md`。
``````

#### 原稿行 125–132

excerpt_sha256: `1b1b93e5457710609c22b8a56ee90fbc85d5dc0bdadacbc1b368f9317873c625`

``````markdown
写作、修改、迁移文档后在本任务中自动执行：

```bash
python .agents/skills/jw-design/scripts/sync_documents.py --document <本次新建文档路径>
```

执行 Python 前按本仓要求初始化环境；仅刷新索引时省略 --document。工具维护根总索引及 D/F/B/S 分类索引，F 平铺后通过作者、模块、文件和关联 D 定位，不手工改索引。
这项同步是写作收尾，不安装 watcher/Git hook，不授权提交；检视阶段保持候选只读。转测资料继续由 jw-testing 独立管理，不进入正式索引。
``````

### 来源 6038971fc

source_path: `AGENTS.md`；source_revision: `6038971fc91ebc85c5fb4dd3cfba91a941c0fc64`；source_git_blob: `c5d28edf6f02b5a3f07e1e5693dc16272af19276`；完整原稿 source_bytes: `8200`；完整原稿 source_sha256: `f6a6bbd7b4f2fc863e3e706ee534ebb1236eb89ad909185344435747405a5a4f`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 104–108

excerpt_sha256: `e1f2973fc21db278c2df11d9a04f7f6aae471119c538e209b3d9022e390b6eeb`

``````markdown
## D / F / B / S 文档约定

以下资产元数据、注册、迁移及 `sync_documents.py` 写作同步流程仅适用于 M/D/F/S/B/P 受管文档资产。技能、模板及 workflow/rule 自身的维护不因其为 Markdown 就触发这些流程；按实际变更核对文本、引用及适用示例即可。同一任务另行修改受管资产时，仅对这些资产执行对应治理。边界澄清前原文见 [C9 来源记录](.agents/agent-docs/history/document-governance/source-agents-c9-boundary.md)。

文档根目录为 `.agents/agent-docs/`；元数据、作者与索引规则见 `.agents/skills/jw-design/references/document-metadata.md`。
``````

<a id="verification-loop"></a>

## .claude/skills/verification-loop/SKILL.md

### 来源 3f4864938

source_path: `.claude/skills/verification-loop/SKILL.md`；source_revision: `3f4864938766e9d1e9a8d5cc00141f6f14a3956d`；source_git_blob: `69e156cd1815da03f4c31a168e73fb82bf9d368d`；完整原稿 source_bytes: `3284`；完整原稿 source_sha256: `393e78dd75108a98a28922c58028d6b09c8586caf2edca5c803c46e5b137bd3f`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 1–13

excerpt_sha256: `f8167eb1c25d217487dad69882ff743eee6e7445d5db297e574642e9f757266e`

``````markdown
---
name: verification-loop
description: Formalizes agent-core's make check/type-check/test/fix pipeline into a structured 6-phase verification skill.
disable-model-invocation: true
---

# Verification Loop

Runs the full verification pipeline before every meaningful commit.
Use this skill whenever you have completed a feature, fixed a bug, or
are about to submit a PR.

## When to Run
``````

#### 原稿行 129–129

excerpt_sha256: `4e0478d86a7241feea7c97f6284ee879d0cc02f05fe314034c80ddf3c6939d09`

``````markdown
| Doc-only change | Yes (phases 3, 4, 5, 6) |
``````

### 来源 6038971fc

source_path: `.claude/skills/verification-loop/SKILL.md`；source_revision: `6038971fc91ebc85c5fb4dd3cfba91a941c0fc64`；source_git_blob: `0b59c60555ebf01f0fa1e62d2d433cd9124aa4d7`；完整原稿 source_bytes: `9154`；完整原稿 source_sha256: `f1b91ca83916d2041aae21de43f312bea683556820d60ff2416dfcac208d87c8`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 58–63

excerpt_sha256: `059dcb23afede1307221db1c2f3a96d692a8696539bcaef02f588ed1e9280032`

``````markdown
## Documentation and Skill Maintenance

For skill text, templates or workflow rules, directly verify the changed instructions and actual links. Run existing documentation regressions only when relevant. Do not require product tests, global coverage or the M/D/F/S/B/P governance workflow solely because a skill changed.

When a task separately changes M/D/F/S/B/P assets, verify those actual assets under their own rules. A skill/template file itself is not such an asset, and reading or testing it does not trigger asset registration, migration or write synchronization.

``````

<a id="testing-rule"></a>

## .claude/rules/testing.md

### 来源 3f4864938

source_path: `.claude/rules/testing.md`；source_revision: `3f4864938766e9d1e9a8d5cc00141f6f14a3956d`；source_git_blob: `2e43f89b84ed69fba8ad0a4cf87989e1fd69b266`；完整原稿 source_bytes: `2797`；完整原稿 source_sha256: `dd14ab18fdc4f27e27fa88cfae5b0b5e431f522579e5823c5b6d7d34ae619e39`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 1–11

excerpt_sha256: `c5fa0e9a0816fca290e6d9ab2b77704b877a794a6e00e5fecc522a032fc6afa6`

``````markdown
---
description: Test location, style, async patterns, mocking, and running conventions for agent-core.
language: chinese
paths:
  - "tests/**/*.py"
alwaysApply: false
---

# Testing Rules

## Test Location
``````

### 来源 6038971fc

source_path: `.claude/rules/testing.md`；source_revision: `6038971fc91ebc85c5fb4dd3cfba91a941c0fc64`；source_git_blob: `2b9035414f348aa53fb8cef845942f60a01d4c21`；完整原稿 source_bytes: `4263`；完整原稿 source_sha256: `71ab31fbca906204062b3519c25ccf6db21546130f1b6d9f4e1975106716872e`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 38–38

excerpt_sha256: `089b9135346e7d9c94a1f70fa198dd9f6acf4f77498624a8b849e07dc3838986`

``````markdown
New pytest cases use module-level `test_*` functions and fixtures. Existing pytest classes and `unittest.IsolatedAsyncioTestCase` cases remain valid maintenance targets; their presence does not prescribe class templates for new cases. Skill text and template changes use relevant instruction/link checks and existing documentation tests, without requiring product-wide test or asset-governance workflows.
``````

<a id="python-testing-rule"></a>

## .claude/rules/python/testing.md

### 来源 3f4864938

source_path: `.claude/rules/python/testing.md`；source_revision: `3f4864938766e9d1e9a8d5cc00141f6f14a3956d`；source_git_blob: `cc88731b5ad557938e9775c06ddb4d5086798096`；完整原稿 source_bytes: `3549`；完整原稿 source_sha256: `8c8470440b724de15f7121c733f395259a9e194be3b8c05ab9c70fd09fd9d4b0`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 1–14

excerpt_sha256: `71c27d57ab38540c2d60361d69bb1636567666dbc88d093549c7a31c0addc101`

``````markdown
---
description: Pytest markers, fixtures, mocking, and coverage conventions for agent-core Python code.
language: chinese
paths:
  - "tests/**/*.py"
alwaysApply: false
---

# Python Testing (Extended)

Extends `rules/testing.md` with Python/pytest-specific conventions.
See `skills/python-testing` for deep reference.

## Coverage Target
``````

### 来源 6038971fc

source_path: `.claude/rules/python/testing.md`；source_revision: `6038971fc91ebc85c5fb4dd3cfba91a941c0fc64`；source_git_blob: `31343429beca7b0f4359e5c84d4447a751466447`；完整原稿 source_bytes: `5509`；完整原稿 source_sha256: `5c2bf01a7b9ca33bf24c5d18d1db697ff350b5534cf18137d09aa38ac97bbda0`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 16–16

excerpt_sha256: `e5a056974fd60ff9bc5b2e27f74d657982301d6d820d420a9041016aa07ab908`

``````markdown
Use actual project configuration and explicit task requirements for coverage. Report the measured scope and uncovered behavior when coverage is requested. Do not infer an enabled CI gate from an example threshold, and do not add plugins, coverage configuration or unrelated tests solely to satisfy this reference. Documentation-only changes do not require product-wide coverage.
``````

<a id="python-testing-skill"></a>

## .claude/skills/python-testing/SKILL.md

### 来源 3f4864938

source_path: `.claude/skills/python-testing/SKILL.md`；source_revision: `3f4864938766e9d1e9a8d5cc00141f6f14a3956d`；source_git_blob: `4ba6eea4e1381d2c83ca444775d24499e18a639e`；完整原稿 source_bytes: `9079`；完整原稿 source_sha256: `9e7c6db70e0800c28b1c847f03f712997fe035a9cee26df4b068f6287ddc1e5f`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 1–11

excerpt_sha256: `d9fe6bbbfe554ead85bdc604f34144800967db1e7128b0dd90fb4c4f243cc0e8`

``````markdown
---
name: python-testing
description: Deep pytest guide for agent-core: fixtures, mocking, async tests, and TDD workflow.
---

# Python Testing

Comprehensive pytest patterns for agent-core. This skill extends
`.claude/rules/python/testing.md` and `.claude/rules/testing.md`.

## TDD Workflow
``````

### 来源 6038971fc

source_path: `.claude/skills/python-testing/SKILL.md`；source_revision: `6038971fc91ebc85c5fb4dd3cfba91a941c0fc64`；source_git_blob: `4355b2622b036bd1c5bc79f1d7b046f276a73114`；完整原稿 source_bytes: `17029`；完整原稿 source_sha256: `f5201c769893d0f97cdbe35071861e4fd2daf36ea5f11d62a8288127c099a5f5`。下列摘录指纹仅对应该行范围，不冒充全文指纹。

#### 原稿行 11–11

excerpt_sha256: `4656087bc14d7dabd1c26984a10b1c5d9a6139f399e60c459d395dad441c018e`

``````markdown
New tests follow the repository's module-level pytest-function convention. SDK examples below use the candidate ToolCard, AbilityManager and LocalFunction APIs. Mocking examples explicitly define standalone Example objects; they are not project APIs. For a real patch, resolve the actual object and the consumer namespace where it is looked up. Skill text or template maintenance does not trigger product tests or M/D/F/S/B/P asset governance.
``````
