# persistent_agent/docs

新 F 直接平铺于仓库根 `.agents/agent-docs/feature-impl/`，使用 `F_YYYYMMDD_HHMM_<topic>.md`（Asia/Singapore 创建分钟）；存量 F 在对应迁移批次前保留原位置、编号和入口。现行建档遵循根 `AGENTS.md`，原有关系声明保持。

现有 `features/` 及业务目录中的 F 在对应迁移批次前保留原稿、旧路径和阅读入口，维护旧稿不强制迁移或重编号。迁移时保持稳定 ID、署名／邮箱、原时间精度和原 designs／modules／files，固定原 Git 路径、revision／blob／SHA256 并建立直接迁移映射。本文现有历史 F 链接仍指向实际旧位置；新目录不推断 D 所属、双链或模块关系。


本目录维护 Persistent Agent 的通用执行契约、整体设计、特性记录和开发计划。
本文按 [Harness 公共文档规范](../../docs/AGENTS.md)的章节组织，通用要求引用相应章节，
并保留本模块的目录、职责、架构确认和具体计划入口；代码行为以实现和测试为准。

## 适用范围与规则入口

- 本目录采用 [公共文档规范](../../docs/AGENTS.md)。各节说明采用的公共要求及本模块补充，
  具体设计写入对应文档。
- Persistent Agent 负责 `agent-core` 中指定 Session 内的执行、调用状态隔离、上下文组装、
  窗口与归档、历史检索、办公空间访问和续做能力。
- AgentServer 的配置发布、渠道绑定、会话排队、单一执行者保证、候选结果接收与渠道投递
  在 `jiuwenswarm` 仓维护；跨仓接口在这里说明 Persistent Agent 一侧的输入、输出与约束，
  并标注对端文档或代码位置。
- [PersonalContext](../../personal_context/)负责知识采集与发布；这里记录获授权知识版本在
  Execution 开始及后续读取中的使用。DeepAgent、Rail、工具和工作空间的公共契约引用
  [Harness 公共规约](../../docs/specs/)，不在本目录复制定义。

## 文档分类与目录用途

分类、内容分工和按需建档采用公共规范的
[文档分类与目录用途](../../docs/AGENTS.md#文档分类与目录用途)。本目录的实际入口如下：

| 目录 / 文件 | 用途 | 创建或更新时机 |
| --- | --- | --- |
| [AGENTS.md](AGENTS.md) | 本目录入口、公共规范引用与模块专属要求 | 模块职责、规则或维护入口变化时 |
| [designs/](designs/) | 概览、详细架构、开发计划、备选方案和待确认问题 | 整体方案、范围或开发安排变化时 |
| [specs/](specs/) 中的 `S_NN_*.md` | 按主题维护接口、状态、边界和不变量 | 新契约形成或关联契约变化时 |
| [features/](features/) 中的 `F_NN_*.md` | 具体特性或重构的方案、决策、实施影响和验证记录 | 实现前建档，开发中补充，落地后保留历史 |

### 主要设计文件

| 文件 | 主要内容 |
| --- | --- |
| [设计概览](designs/persistent-agent-overview.md) | 整体工作链路、职责与能力边界 |
| [详细架构](designs/persistent-agent-architecture.md) | 整体方案、跨模块约束及待验证前提 |
| [开发计划](designs/persistent-agent-development-plan.md) | 特性拆分、验收、依赖、认领、状态与证据的统一入口 |

## 命名与编号

文件命名、独立递增编号、历史编号保留及日期维护采用
[公共命名与编号规则](../../docs/AGENTS.md#命名与编号)。保留现有概览、架构和开发计划的文件名。

计划条目使用 `PA-NN`，feature 文件使用 `F_NN`，两者分别编号；在 feature 中标注关联
计划条目，在计划中链接对应方案，不默认编号相同。

## 模板与必要内容

新增或修改文档前，按 [公共模板与必要内容要求](../../docs/AGENTS.md#模板与必要内容)
阅读并参考相应模板。模板统一维护在[公共模板目录](../../docs/templates/)，本目录不另建模板表
或章节骨架。

本模块文档须写清执行侧与宿主的职责、输入输出及确认依据，并区分已确认设计、当前实现、
接入缺口和实际验收边界；通用的 spec / feature 内容及验证证据要求采用公共规范。

## 开发与文档同步

设计先于实现、契约变化同步 spec / feature、过时事实修正及实际验证记录采用
[公共同步流程](../../docs/AGENTS.md#开发与文档同步)。公共契约变化同步其归属文档，
模块专属契约在本目录维护。

实现过程中需要改变已确认的[架构方案](designs/persistent-agent-architecture.md)时，先说明
修改内容、原因及对当前特性的影响，取得开发者确认后更新架构文档并按确认方案实现；
已有明确授权的调整按该授权执行。仅纠正过时事实或引用时按公共同步规则处理，
涉及方案变更时执行上述确认流程。

## 特性认领与进度维护

新增特性、认领与开工、进展及阻塞更新、联动与完成判断采用
[公共进度维护要求](../../docs/AGENTS.md#特性认领与进度维护)。本模块使用
[开发计划](designs/persistent-agent-development-plan.md)的既有状态、统计口径和记录位置：

| 维护事项 | 位置 |
| --- | --- |
| 特性定义及验收要求 | [第 2 节：要开发的特性](designs/persistent-agent-development-plan.md#2-要开发的特性) |
| 开工依赖及交付关系 | [第 3 节：依赖关系与并行开发](designs/persistent-agent-development-plan.md#3-特性依赖关系与并行开发) |
| 负责人、状态、进展、关联 PR 与证据 | [第 4.1 节：特性与交付节点进展](designs/persistent-agent-development-plan.md#41-特性与交付节点进展) |
| 历史变更及阶段依据 | [附录 B.1：历史变更记录](designs/persistent-agent-development-plan.md#b1-历史变更记录) |

## 模块规则索引

所属及关联模块的规则入口与阅读要求采用
[公共模块规则索引](../../docs/AGENTS.md#模块规则索引)。本文件维护 Persistent Agent 的专属
文档要求，公共规范集中维护通用要求与 Harness 目录内的规则导航；不重复抄录索引表。

## 引用与提交检查

### 提交约定

scope、Issue 关联、实现 / 测试 / 文档提交顺序及归档要求采用
[公共提交约定](../../docs/AGENTS.md#提交约定)。

### 引用与一致性检查

相对路径、章节锚点、跨仓定位及提交前检查采用
[公共引用与一致性检查](../../docs/AGENTS.md#引用与一致性检查)。本模块还须核对架构、spec、
feature 与开发计划中的范围、依赖、状态及证据一致，跨仓引用明确对端仓库和路径。
