---
title: agent-core 文档历史导航
type: reference
author: henry hu
author_email: huenrui1@huawei.com
modules: []
files: []
---

# 文档历史导航

本页独立维护 agent-core 相关文档整理、迁移及历史资料的说明和查阅入口。规范、导航和历史记录均在本仓维护，不要求另一仓同时存在或同步交付；跨仓链接仅作补充。

## 规范与当前入口

- [本仓迁移与归档规范](../skills/jw-design/references/document-metadata.md#文档整理迁移与历史资料管理)
- [当前设计入口](designs/README.md)与[设计索引](designs/INDEX.md)
- [文档总索引](INDEX.md)：按原文元数据定位标准设计与旧格式资料，不扩展设计生命周期索引。
- [历史 SDD 编号台账](history/document-governance/sdd-id-registry.md)：冻结历史编号，不追加新设计。
- [现行文档模块映射](architecture/DOCUMENT_MODULE_MAP.yaml)：工具消费的映射数据，随文档及逻辑模块维护。
- [模块概览与架构](architecture/INDEX.md)

## 迁移与历史依据

| 批次或主题 | 本仓范围 | 历史依据 | 当前查阅 |
|---|---|---|---|
| 2026-10-26 设计跨仓迁移 | 设计迁出方；保留 Core 通用技能、底层设计和既有契约 | [本仓历史记录](history/document-governance/migration-record-20261026-core-to-swarm-designs.md) | [本仓设计入口](designs/README.md) |
| M 文档概览与架构整理 | 4 条本仓历史路径映射 | [已合入固定版本的原清单](https://gitcode.com/openJiuwen/agent-core/blob/3d160b1e30b01a704f52c3b32111c5d50fc81faf/.agents/agent-docs/implementation-records/assets/document-assets-20261105/migration-map.json)；[关联 PR](https://gitcode.com/openJiuwen/agent-core/merge_requests/4446) | [本仓架构导航](architecture/INDEX.md) |

本页不维护重复的完整路径清单、迁移状态或验证统计。各批次的原范围、来源提交和验证边界见本仓记录或固定 Git 版本。M 文档原清单不在当前目录单独维护；完整原文可通过上表的固定 Git 版本查阅。

## 历史访问方式

原路径 designs/migration-20261026.md 已收编为本仓历史记录，当前分支不保留该入口或兼容页。仓内引用统一指向本页或具体记录；外部旧 URL 可能失效，完整原文仍可从[本仓固定 Git 版本](https://gitcode.com/openJiuwen/agent-core/blob/c901180d2cccfd3d5509e11a3ada723d413fd84a/.agents/agent-docs/designs/migration-20261026.md)查阅。此处的旧路径仅用于来源追溯，不是现行相对链接。

## 旧格式资料与来源

旧格式设计继续保留原文件、正文、署名及历史标识，不补造阶段、状态或审批信息；它们由文档总索引定位，不进入标准 design.md 生命周期索引。原独立入口已删除，[固定 Git 原文](https://gitcode.com/openJiuwen/agent-core/blob/3d160b1e30b01a704f52c3b32111c5d50fc81faf/.agents/agent-docs/designs/legacy-documents.md)保留完整说明与链接；这次入口整理不是对原迁移日期或验证结论的改写。

专家团 manifest 设计原放在与 SDD-0010 撞号的 `SDD-0010-*` 目录下，已移到 Swarm 的 archive 根目录，避免被当作标准设计目录。Core 的本地旧格式设计仍在 [swarmchat_design.md](designs/archive/SSD-0012-swarmchat-design/swarmchat_design.md)，总体设计见 [agent-teams 概览](architecture/agent-teams/overview.md)。

应用设计在 Swarm 独立维护，以下仅为补充查阅，不作为本仓规范或验证前提：

- [team_expert_group_manifest_design.md](https://gitcode.com/openJiuwen/jiuwenswarm/blob/develop/.agents/agent-docs/designs/archive/team_expert_group_manifest_design.md)
- [team_permission_design.md](https://gitcode.com/openJiuwen/jiuwenswarm/blob/develop/.agents/agent-docs/designs/archive/team_permission_design.md)
- [team_plan_design.md](https://gitcode.com/openJiuwen/jiuwenswarm/blob/develop/.agents/agent-docs/designs/archive/team_plan_design.md)
- [team_worktree_isolation_agenttool_cn.md](https://gitcode.com/openJiuwen/jiuwenswarm/blob/develop/.agents/agent-docs/designs/archive/team_worktree_isolation_agenttool_cn.md)

[C9 治理边界来源记录](history/document-governance/source-c9-document-governance-boundaries.md)保留已收编来源的历史路径、标识和必要依据；不恢复已删除的逐文件重复快照。

原 designs/REGISTRY.md 已收编到上面的历史编号台账；原 DOCUMENT_MIGRATION_INDEX.md 由本页承接，原 designs/legacy-documents.md 的独有说明与来源由本节承接。旧入口不保留兼容页；历史原文通过固定 Git 版本或 Git 路径历史查阅。architecture/DOCUMENT_MODULE_MAP.yaml 原名为 LEGACY_MODULE_MAP.yaml，其固定来源及冻结映射保持原样，文件放在 architecture 下，承担现行索引数据职责。
