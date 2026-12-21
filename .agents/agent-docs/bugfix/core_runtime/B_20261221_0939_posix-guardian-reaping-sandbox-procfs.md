---
id: B_20261221_0939_posix-guardian-reaping-sandbox-procfs
title: 沙箱 procfs 下 shell guardian 永不回收导致进程配额耗尽
type: B
author: dufengyang
author_email: dufengyang@h-partners.com
modules:
- openjiuwen/core/sys_operation
files:
- openjiuwen/core/sys_operation/_process_owner.py
- tests/unit_tests/core/sys_operation/test_process_owner.py
designs: []
design_note: 针对 _posix_members 既定"检查失败不视为空组"契约在沙箱 procfs 场景的定向放宽，日常明确修复，无独立设计。
---

# 沙箱 procfs 下 shell guardian 永不回收导致进程配额耗尽

## 现象与影响

HarmonyOS PC 应用（沙箱 POSIX 环境）内运行的 agent，每次 bash 工具调用净增一个常驻
sh 会话，形态一致：`/bin/sh -c "trap '… kill -TERM -$$ …' 0; IFS= read -r _"`，全部
阻塞在 `read`、无子进程。泄漏数与调用次数 1:1 线性增长（实测累积 147 个），不自愈，
最终耗尽应用级 pids cgroup 配额：`fork()` 返回 `EAGAIN`，所有外部命令集体报
`[Errno 11] Resource temporarily unavailable`，而文件读写类工具（不 fork）正常。

预期行为：命令执行完、进程组空后，reaper 线程应在 ~2s 内回收 guardian。

## 关联设计与当前契约

`_posix_members` 的既有契约（docstring）："inability to inspect must not mean empty"
——成员检查失败时宁可保留组也不误判为空。本修复仅对 `PermissionError`（读单个
`/proc/<pid>/stat` 被拒）定向放宽：跳过该条目而不是让整次扫描失败。`ValueError`
（stat 畸形）仍维持抛错，"未知成员不得产出空快照"的不变量保留。

## 根因与修复决策

故障链：

1. 每次调用创建一个 guardian（`PosixProcessOwner`），设计上不随命令退出；
2. reaper 每秒调 `is_empty()` → `_posix_members()` 全量扫描 `/proc` 读每个进程的
   stat。沙箱 procfs **列得出、读不全**：外部应用的进程条目 stat 读取返回
   `PermissionError`，未被 `except (FileNotFoundError, ProcessLookupError)` 捕获，
   整次扫描抛异常；
3. `reap_completed()` 对检查失败的分支是 fail-safe 跳过——每秒警告一次、永不回收；
4. guardian 同主进程共享应用 pids cgroup，只记账不销账，计满后组内 fork 全部 EAGAIN。

修复：`_posix_members` 的 Linux 分支新增 `except PermissionError: continue`。安全性
论证：guardian 组成员必然是本进程的同 uid 后代，其 stat 恒可读；不可读条目不可能是
组成员，跳过不影响目标组的成员判定，也不引入误杀。

考虑过的备选及拒绝原因：

- `is_empty()` 加"连续失败 TTL 后视为可回收"兜底：可覆盖 scandir 整体失败等未知
  失效模式，但有意破坏 fail-safe 语义（检查失败即杀），涉及组的存活策略取舍，
  本次不引入；如后续出现非 per-entry 的检查失败案例再单独提案。
- 在 jiuwenswarm 侧过渡 patch：SDK 内部实现，上游修复可直接到达受影响版本链，
  无需叠加补丁层。

## 回归证据与适用范围

- 候选：`core_8623` worktree（基于 `prime/develop` @ `22d431aa3`）。
- 单元证据（Windows 本机已执行）：纯 stub 测试
  `test_linux_procfs_skips_unreadable_foreign_processes` 通过——同一扫描中可读条目
  正确归组、`PermissionError` 条目被跳过、不抛异常；调整后的
  `test_linux_unknown_membership_does_not_produce_an_empty_snapshot`（仅保留
  ValueError 案例）通过，证明畸形 stat 仍 fail-safe。同文件其余 26 项通过、4 项
  POSIX 门控跳过；5 项 `test_await_posix_process_group_*` 失败为 Windows 平台既有
  问题（`os.getpgid` 属性缺失），与本次改动无关。
- 端到端证据（未执行，需 POSIX 环境）：
  `test_guardian_is_reaped_while_foreign_stat_reads_are_denied`（真实 guardian +
  注入不可读外部条目）在 Linux/WSL 上执行，修复前应失败于 `PermissionError`、
  修复后应通过：
  `uv run pytest tests/unit_tests/core/sys_operation/test_process_owner.py -k reaped_while_foreign`
- 设备侧重验条件：修复合入后，在 HarmonyOS 设备上连续调用 bash 工具 N 次，静置
  ~3s 后 `ps` 中 `IFS= read -r` 特征会话应归零；agent 日志中
  `Could not inspect shell execution` 每秒警告应消失。
- 影响范围：仅 Linux procfs 分支；macOS `ps` 回退分支与 Windows Job 路径不受影响
  （`create_process_owner` 在 nt 下分流，`_posix_members` 不参与 Windows 生命周期）。

## 防错模式与资料同步

"全量枚举 + 逐项检查"类扫描在受限环境需区分**条目级失败**（跳过，属员判定不受
影响）与**枚举级失败**（保留 fail-safe）。本次已在源码注释与 docstring 中固化该
边界；未发现需要回写 AGENTS/spec 的跨模块模式。

## 遗留与后续

- 沙箱设备端日志尚未取到（`Could not inspect shell execution ... [Errno 13]` 指纹
  待确认）；建议合入前在设备上核对，若指纹不符需按 `guardian_probe.py` 的 T2/T3
  重新定位。
- scandir 整体失败场景仍会永久保留 guardian（沿用 fail-safe）；出现实际案例时再
  评估 TTL 兜底提案。
