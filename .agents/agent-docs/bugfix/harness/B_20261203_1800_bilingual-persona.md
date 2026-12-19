---
id: B_20261203_1800_bilingual-persona
title: persona / instruction / AGENT 假双语导致英文会话仍注入中文人设
type: B
author: cursor-agent
author_email: null
modules:
- openjiuwen/harness
- openjiuwen/agent_teams
files:
- openjiuwen/harness/resources/extension_loader.py
- openjiuwen/agent_teams/experts/agent_group.py
- tests/unit_tests/harness/resources/test_persona_i18n.py
- tests/unit_tests/agent_teams/experts/test_agent_group.py
- tests/unit_tests/rsi/test_checkpoint_plugin_manifest.py
- tests/unit_tests/rsi/test_plugin_manifest.py
- tests/unit_tests/rsi/test_final_harness_publication.py
- tests/unit_tests/rsi/test_diagnosis_harness_context.py
designs: []
design_note: 无独立 D；契约修订见 S_13_resources-packages；关联 GitCode #217 P0-A / agent-core !4151。
---

# persona / instruction / AGENT 假双语导致英文会话仍注入中文人设

## 现象与影响

Hub `agent-group` 与仓库内置团的人设 markdown 实际多为单语（中文），但加载器把同一段正文写入
`identity` 的 `{"cn": text, "en": text}`。会话语言切到 `en` 时仍注入中文人设，表现为「英文界面 /
英文会话却说中文」。`display_name` 早已是 `{zh, en}` 真双语，缺的是人设文件布局与加载契约。

Hub 实勘：没有任何包使用分语种目录；主流是 `persona.dir="."` + 根上 `persona.md` / leader
`AGENT.md`，少数 `persona/identity.md` 或 `persona/<role>.md`。

## 关联设计与当前契约

无独立设计文档。加载与解析契约以 `S_13_resources-packages` 为准；本修复同步修订其中
「persona / 未知单语文案禁止假双语」不变量。Issue：GitCode #217 P0-A。

## 根因与修复决策

`_build_persona_prompt_sections` 与 AgentGroup 的 `instruction` / leader `AGENT.md` 路径把单语正文
复制进两个运行时槽，掩盖「缺英文资产」。

决策：

1. **包内语言标识统一 `zh` / `en`**（与 `display_name` 同形）：`persona/{zh,en}/*.md`，leader 用
   `AGENT.zh.md` / `AGENT.en.md`，根 `instruction` 用 `{zh, en}`。**新包禁止再写 `cn`。**
   加载器将包侧 `zh` 映射到运行时 prompt 槽位 `cn`；存量误用的 `cn` 目录 / 后缀 / 字典键仍可读。
2. **加载优先级固定**：语言子目录 → `*.{zh|en}.md`（及存量 `*.cn.md`）后缀 → 平铺单槽
   （`persona.language` 或默认中文槽）。缺双语对时打 WARN `[persona-single-language]`，**永不**把同一正文复制进两个槽。
3. **存量兼容不强制改包**：平铺 `persona.md` / `AGENT.md` / 字符串 `instruction` 仍可加载，但只填
   一个槽；英文会话经 `_select_content` 回落到已有槽时行为可观测（有 WARN），不再假装有 `en` 键。
4. **未知单语 `_section_content` 同样单槽**：Plugin / legacy sidecar 读到的无语言标注正文只进
   `cn`，与 persona 同一纪律。

拒绝的方案：只改 UI / 「回复跟 query」；包内并列推荐 `cn` 与 `zh`；只认分语种目录不兼容平铺；
继续双槽复制；把 Hub `swarmskill` `roles/*.md` 塞进本加载器。

## 回归证据与适用范围

- 语言子目录：`zh` / `en` → 运行时 `cn` / `en` 槽文本不同，`en` 无 CJK。
- 仅平铺 `persona.md`：`content.keys() == {"cn"}`（或声明语）。
- `instruction: {zh, en}` → 两槽分立；字符串 instruction → 单槽 `cn`。
- `AGENT.zh.md` + `AGENT.en.md` + 窄 `persona.dir` → leader rules 分语种。
- 本机：`tests/unit_tests/harness/resources/test_persona_i18n.py` 与
  `tests/unit_tests/agent_teams/experts/test_agent_group.py` 相关用例通过。
- 未在本记录验证：部署节点联调、Hub 存量包补英文资产后的端到端英文注入。

## 防错模式与资料同步

- 禁止「未知单语 → 双槽镜像」；共享原语
  `localized_markdown_content` / `localized_markdown_files` / `localized_mapping_content`。
- 已同步：`S_13_resources-packages` 不变量 2c；creator 侧规范在 jiuwenswarm `persona-spec` /
  `package-spec`（另仓）。
- 模块地图 `AGENTS.md` 未改：本修复不新增公开 API / 术语，索引靠本 B 与 S_13 即可定位。

## 遗留与后续

- 存量 Hub `agent-group` 仍需补英文人设资产，才有真正的英文 identity 注入。
- Hub `swarmskill` `roles/*.md` 双语不在本修复范围。
- Issue #217 P0-B（build 模式 ask_user 提示词）另案处理。

## !4151 检视 / CI 跟进（2026-12-04）

- rsi 测试随 `_section_content` 单槽改为断言 `content["cn"]`（此前 `["en"]` 导致 UT KeyError）。
- 空 `persona/{zh|en}/` 不再短路；无 markdown 时回退后缀 / 平铺。
- 空白字符串 `instruction` 视同未配置；成员禁 AGENT 文案含 `AGENT.{zh|en}.md`；
  `_is_agent_markdown` 用 `removeprefix` 避开 CodeCheck G.FMT.04。
