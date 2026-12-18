# Topology 路由与常驻 verifier 真源注入（C1）

| 项 | 值 |
|---|---|
| 类型 | feature |
| 编号 / slug | F_89 / topology-and-standing-verifier-baseline |
| 日期 | 2026-12-15 |
| 分支 | `team_optimize` |
| 关联设计 | `团队模式效果优化/topology路由开发指导方案.md`；`常驻verifier设计方案.md`；`需求真源与任务契约设计与开发指导.md` C1 |
| 前序 | [[F_88]] |

## 目标

1. **topology**：`build_team(topology=solo|reviewed|multi)` 落地交付编制；省略默认 `reviewed`；非法枚举失败。  
2. **常驻 verifier 配方**：`reviewed`/`multi` 返回 `verifier_spawn_recipe`（`contract-verifier` + `contract_verifier.md`）。  
3. **真源注入**：仅 `contract-verifier` 成员经 `TeamContextTracker` 历史注入 `USER_REQUEST` 验收基准块（S_09，非静态 KV）。  
4. **人数薄闸**：`solo`≤1、`reviewed`≤2 名 LLM teammate。

## 实际做法

- `schema/topology.py`：枚举规范化、cap、`topology_needs_verifier`。  
- `team_info.topology` 列 + migration；`CapabilityOverrides.topology`；`BuildTeamTool` schema/返回/map_result。  
- `prompts/verifier_recipe.py` + `prompts/{cn,en}/contract_verifier.md`。  
- `TeamContextTracker`：`user_request_emitted` + `build_user_request_baseline_text`。  
- 提示词：`build_team*.md`、`leader_policy`、`dispatch_*_leader`；jiuwenclaw Accel Leader 最小交付一行偏置。

## why / why-not

- **why 配方而非自动 spawn：** Leader 仍决策用人；返回结构化参数降低抄错；人数闸兜底超员。  
- **why 仅 verifier 注入全文：** 执行侧避免第二 Leader；验收需要双源。  
- **why-not 改 SwarmFlow/scheduled 临时 harness：** 本阶段主路径是 default 常驻看板。

## 验证

- `tests/unit_tests/agent_teams/test_topology_and_verifier_baseline.py`

## 遗留

- C2：契约硬字段 / required_paths。  
- 自动注册常驻 verifier（V2）。  
- predefined / hybrid 解释 topology。  
- 送审 nudge 红队加厚。
