---
id: B_20261221_0939_posix-guardian-reaping-sandbox-procfs
title: OHOS 平台串未走 procfs 分支致 shell guardian 永不回收、进程配额耗尽
type: B
author: dufengyang
author_email: dufengyang@h-partners.com
modules:
- openjiuwen/core/sys_operation
files:
- openjiuwen/core/sys_operation/_process_owner.py
- tests/unit_tests/core/sys_operation/test_process_owner.py
designs: []
design_note: 针对 _posix_members 平台路由的定向修复（平台串枚举加入 ohos），不改条目级 fail-safe 契约，日常明确修复，无独立设计。
---

# OHOS 平台串未走 procfs 分支致 shell guardian 永不回收、进程配额耗尽

## 现象与影响

HarmonyOS PC 应用（沙箱 POSIX 环境）内运行的 agent，每次 bash 工具调用净增一个常驻
sh 会话，形态一致：`/bin/sh -c "trap '… kill -TERM -$$ …' 0; IFS= read -r _"`，全部
阻塞在 `read`、无子进程。泄漏数与调用次数 1:1 线性增长（实测累积 147 个），不自愈，
最终耗尽应用级 pids cgroup 配额：`fork()` 返回 `EAGAIN`，所有外部命令集体报
`[Errno 11] Resource temporarily unavailable`，而文件读写类工具（不 fork）正常。

预期行为：命令执行完、进程组空后，reaper 线程应在 ~2s 内回收 guardian。

## 关联设计与当前契约

`_posix_members` 的既有契约（docstring）："inability to inspect must not mean empty"
——成员检查失败时宁可保留组也不误判为空。本次修复仅改**平台路由**：成员扫描的
平台判定从 `sys.platform.startswith("linux")` 显式枚举加入 `"ohos"`。条目级契约
不变：stat 畸形（`ValueError`）与 stat 拒读
（`PermissionError`）均维持整扫抛错的 fail-safe，"未知成员不得产出空快照"的不变量
原样保留（`aea1c0712` 曾对 `PermissionError` 定向放宽为跳过，现场证据修正后回退，
见根因与修复决策）。

## 根因与修复决策

第一版诊断（`aea1c0712`）假设设备走 Linux procfs 分支、卡在沙箱 foreign 条目 stat
拒读（`PermissionError`），并据此加了"跳过拒读条目"的防御。现场复盘证明该分支在
设备上**从未执行**，防御基于未证实的推断场景。设备侧 agent 取证确认真实故障链
（`sys.platform == "ohos"` 已现场确认）：

1. 每次调用创建一个 guardian（`PosixProcessOwner`），设计上不随命令退出（设备上
   `/bin/sh` 与 `process_group=0` 均正常，guardian 创建成功）；
2. reaper 每秒调 `is_empty()` → `_posix_members()`。**HarmonyOS 的 HNP Python
   `sys.platform` 为 `"ohos"`** → `startswith("linux")` 不命中，procfs 分支被跳过，
   落入 macOS 回退分支 `/bin/ps -axo pid=,pgid=,stat=`；
3. 鸿蒙 toybox ps 不支持 BSD 风格 `-axo` → `subprocess.check_output` 抛
   `CalledProcessError`（ps 分支内部只捕获 `ValueError`），经 `is_empty()` 透传；
4. `reap_completed()` 对检查失败是 fail-safe 跳过——每秒警告一次、永不回收；
5. guardian 同主进程共享应用 pids cgroup，只记账不销账，计满后组内 fork 全部 EAGAIN。

这解释了第一版期待的 `[Errno 13]` 日志指纹始终未取到：真实异常是 `CalledProcessError`。

修复（治根，路由层）：`_posix_members` 的平台判定由
`sys.platform.startswith("linux")` 改为
`sys.platform.startswith(("linux", "ohos"))`。OHOS 内核即 Linux、`/proc` 为
标准 procfs，procfs 分支的 stat 解析在设备上原生成立；平台串 `"ohos"` 已现场
确认。

PermissionError 防御的回退决策：走通 procfs 分支后设备上未观测到 foreign 条目
stat 拒读（泄漏根因唯一且已由路由修复解释）；"跳过拒读条目"实质是让部分扫描产出
空组判定，与既定 fail-safe 契约（"inability to inspect must not mean empty"）相
悖。不基于未证实的场景放宽契约，完整回退 `aea1c0712`（源码防御与配套测试），
恢复基线 `22d431aa3` 的原参数化契约测试（stat 拒读 → 整扫抛 `OSError`）。若后续
真实环境出现 procfs 拒读案例，按新证据单独提案。

Windows 真实运行不受影响：`create_process_owner` 在 `os.name == "nt"` 下分流到
`WindowsProcessJob`，`_posix_members` 不参与 Windows 生命周期；测试中平台串均为
monkeypatch。

考虑过的备选及拒绝原因：

- 运行时探测（`os.path.isdir("/proc")`）：FreeBSD、AIX 等非 Linux 系统也可能挂
  载 `/proc` 但格式与 Linux procfs 异构，探测会把它们误路由到 Linux stat 解析；
  显式平台串枚举不改变任何既有系统的行为，只在已确认的 OHOS 上新增路由，保守
  可预期。
- `is_empty()` 加"连续失败 TTL 后视为可回收"兜底：可覆盖 scandir 整体失败等未知
  失效模式，但有意破坏 fail-safe 语义（检查失败即杀），涉及组的存活策略取舍，
  本次不引入；如后续出现非 per-entry 的检查失败案例再单独提案。
- 在 jiuwenswarm 侧过渡 patch：SDK 内部实现，上游修复可直接到达受影响版本链，
  无需叠加补丁层。

## 回归证据与适用范围

- 候选：`core_8623` worktree（基于 `prime/develop` @ `22d431aa3`）。
- 单元证据（Windows 本机已执行）：新增
  `test_ohos_platform_scans_procfs_not_bsd_ps` 通过——`sys.platform = "ohos"` 时
  走 procfs 分支正确归组、`ps` 未被调用（修复前该场景落入 ps 分支）；基线契约
  测试（含 `PermissionError("denied")` 参数化案例）原样通过，证明条目级 fail-safe
  未被触碰。同文件 27 项通过、3 项 POSIX 门控跳过；5 项
  `test_await_posix_process_group_*` 失败为 Windows 平台既有问题
  （`os.getpgid` 属性缺失），与本次改动无关。
- 端到端证据（未执行，需 POSIX/设备环境）：修复版本在 HarmonyOS 设备上连续调用
  bash 工具 N 次后静置 ~3s，`ps` 中 `IFS= read -r` 特征会话应归零；agent 日志中
  每秒一条的 `Could not inspect shell execution` 警告（带 `ps` 报错正文）应消失。
- 影响范围：平台路由与 Linux procfs 分支；macOS `ps` 回退分支（显式排除，行为
  不变）与 Windows Job 路径不受影响。

## 防错模式与资料同步

- 移植版 Python（OHOS HNP 等）可能报非标准 `sys.platform` 平台串，按平台串路由的
  分支新增此类系统时必须显式枚举并配套路由测试（本次 `test_ohos_platform_scans_
  procfs_not_bsd_ps` 固化）；平台串库或路由判定变动时回归本模块单元测试。
- 未证实的故障场景不作为改契约的依据：防御性修复若无现场证据支撑，宁可回退并
  保持原契约，待新证据出现再提案。
- 未发现需要回写 AGENTS/spec 的跨模块模式。

## 遗留与后续

- 设备端确认新路由生效的最小验证：在设备 agent 会话里执行
  `python3 -c "import sys; print(sys.platform)"`（预期 `ohos`）并观察修复版本
  下 guardian 归零（见重验条件）。
- procfs 条目 stat 拒读（`PermissionError`）若在设备上真实出现，当前行为是整扫
  fail-safe 抛错（guardian 保留、日志每秒警告）——届时按新证据重新评估
  `aea1c0712` 式的条目级放宽提案。
- scandir 整体失败场景仍会永久保留 guardian（沿用 fail-safe）；出现实际案例时再
  评估 TTL 兜底提案。
