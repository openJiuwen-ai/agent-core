---
title: 设计资产
author: null
author_note: 历史作者待确认；缺少原 owner 和可靠创建署名
id: README
type: reference
modules: []
files: []
---

# 设计资产

本目录保存 core 各模块及跨仓设计。JiuwenSwarm 应用设计已迁出，当前维护位置见 [文档历史导航](../DOCUMENT_HISTORY_INDEX.md)。设计规则与模板由
[`jw-design`](../../skills/jw-design/SKILL.md) 提供，开发记忆与交付生命周期由
[`jw-dev`](../../skills/jw-dev/SKILL.md) 维护。

| 目录或文件 | 用途 |
|---|---|
| `proposals/` | 起草、评审、已批准待开发或已否决设计 |
| `active/` | 已批准并实际进入开发的设计 |
| `archive/` | 已交付、被取代或终止的设计及历史资料 |
| `agent_teams/` | 从模块 docs 迁入的总体设计 |
| `INDEX.md` | 自动生成的模块目录索引，模块内按生命周期展示 |
| [历史 SDD 编号台账](../history/document-governance/sdd-id-registry.md) | 保存历史编号、作者和日期，不分配新编号 |

新设计的稳定 ID 使用 `D-YYYYMMDD-HHMM-<slug>`，目录使用 `D_YYYYMMDD_HHMM_<topic>/design.md`；时间采用 Asia/Singapore、精确到分钟。
主题属于完整标识，建档后不随评审或阶段迁移改名。已有稳定 ID、状态和内容保留；标准设计目录按已核实的原时间调整，旧格式资料保持文件形态。
有标准 frontmatter 的阶段设计进入自动索引；旧格式资料见 [文档总索引](../INDEX.md)。
原始来源为 `swarm-design-docs` 子模块，首轮集成保留源仓库，未删除子模块。
新工作以 core 内资产为维护入口，原仓库后续变更需另行明确同步范围。

新设计是开发前资产，使用 jw-design 的唯一 design.md 模板；管理字段留在设计 frontmatter，
评审与方案修订按日期记录，不要求递增版本。开发后的实施、实际决策、偏差和验证证据写入 features，
不回填设计；设计保留验证方案与通过条件。历史文档的版本和 implementation 字段原样保留，
索引只展示设计管理信息，不再展示评审版本与实现状态。
新 D 的 `modules` 填本仓 MODULES.yaml 中已登记的逻辑模块 ID，本仓例如 `agent-teams`、`harness`；跨仓使用 `<repository>/<module-id>`。D 可不关联模块，缺省、null 或 [] 只告警；已填写的错误关联必须报错。实际代码路径写入 `files`。固定 Git 来源中原样保留的历史模块声明单独告警，由 DOCUMENT_MODULE_MAP.yaml 解释，不作为新关联示例。
跨模块设计在各模块下展示，全局计数按文档去重；
缺少该字段的设计归入“未分类”，`domain` 仅作为领域信息保留。

从 core 根目录生成索引：

```bash
source .venv/bin/activate
export PYTHONPATH=.:$PYTHONPATH
python .agents/skills/jw-design/scripts/generate_index.py --root .agents/agent-docs/designs
```

当前契约维护在 `../specs/`，实施与决策归档在 [feature-impl](../feature-impl/INDEX.md)，故障记录维护在 `../bugfix/`。设计状态不替代代码事实与验证结果。
