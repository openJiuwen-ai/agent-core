# Agent Teams 文档入口已迁移

设计文档、spec、feature 与 bugfix 由仓库根 `.agents/agent-docs/` 统一管理。
本目录不再存放开发文档或独立定义归档规则。

- 设计阶段：`.agents/skills/jw-design/SKILL.md`。
- 开发落地记忆：`.agents/skills/jw-dev/SKILL.md`，原归档规则已迁入其 `references/development-memory.md`。
- 全流程：`.agents/skills/jw-coding-flow/SKILL.md`。
- 本模块专属同步和提交约束继续遵循 `openjiuwen/agent_teams/AGENTS.md`。

受管 F 直接放 `.agents/agent-docs/feature-impl/`，通过该目录的 `INDEX.md` 定位。模块以 frontmatter modules 标注，作者使用 Git author，F/B 声明关联 designs，修改后按根 AGENTS.md 同步索引。
