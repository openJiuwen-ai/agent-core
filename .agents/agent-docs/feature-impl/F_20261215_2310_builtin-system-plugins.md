---
id: F_20261215_2310_builtin_system_plugins
title: 系统插件开关与只读安装目录
type: F
author: lizhiyuan
author_email: lizhiyuan65@huawei.com
modules: [extension-management]
files:
  - openjiuwen/core/extension/__init__.py
  - openjiuwen/core/extension/conflicts.py
  - openjiuwen/core/extension/docs/specs/S_01_package-loading.md
  - openjiuwen/core/extension/docs/specs/S_02_registry-and-bus.md
  - openjiuwen/core/extension/install_report.py
  - openjiuwen/core/extension/install_state.py
  - openjiuwen/core/extension/management/handlers.py
  - openjiuwen/core/extension/management/types.py
  - openjiuwen/core/extension/package_manager.py
  - tests/unit_tests/core/extension/test_install_state.py
designs: []
design_note: 依据已确认的仓外《内置系统插件设计》，本仓没有单独的设计编号。
path_date: '2026-12-15'
path_topic: builtin-system-plugins
path_date_note: 原稿 .agents/agent-docs/features/F_20261215_2310_builtin_system_plugins.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
path_time: '23:10'
path_time_note: 保留原文件名中的分钟精度。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/F_20261215_2310_builtin_system_plugins.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 0ce78105900edb6cfd8d48d8d2ebfa426c135008
  migration_sha256: 3dd8e7d20ce636274627bfc075e114b999726148e378b2a95ed7e401fbd6da27
- migration_source: .agents/agent-docs/features/F_20261215_2310_builtin_system_plugins.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 0ce78105900edb6cfd8d48d8d2ebfa426c135008
  migration_sha256: 3dd8e7d20ce636274627bfc075e114b999726148e378b2a95ed7e401fbd6da27
migration_source: .agents/agent-docs/features/F_20261215_2310_builtin_system_plugins.md
migration_revision: 348ea4d2accf5d2122a728b02be9c56cd983904e
migration_blob: 0ce78105900edb6cfd8d48d8d2ebfa426c135008
migration_sha256: 3dd8e7d20ce636274627bfc075e114b999726148e378b2a95ed7e401fbd6da27
---

# 系统插件开关与只读安装目录

## 实施范围

应用需要从普通目录和内置目录加载插件，还要保存用户对普通插件的选择。Core 提供可选接口，发布方决定的 ZIP 来源和安装时机由应用处理。契约见 `openjiuwen/core/extension/docs/specs/S_01_package-loading.md`。

| 场景 | Core 的处理 |
| --- | --- |
| 读取与更新开关 | `PackageManager.switches` 由宿主提供。宿主未设置时保留原来的清单逻辑 |
| 加载内置插件 | 按插件 ID 和版本逐个登记只读路径。校验目录边界后才放行，禁止覆盖、修改和卸载 |
| 多进程更新 | `InstallState.update` 在锁内读出最新记录，只修改本次涉及的字段。冲突检测可共用同一份记录 |

## 实施决策与设计差异

Windows 下读取运行报告的进程可能暂时阻止替换文件。启动联调中出现过一次拒绝访问，导致依赖方仍显示等待。安装记录与运行报告现在共用有限重试，最多尝试 5 次。持续占用时返回原错误，保留上一次成功写入的文件。

宿主接管开关后，启用分三步。先准备插件，再保存开关，最后才允许插件处理请求。这样即使 Windows 暂时锁住安装记录，用户看到启用失败时，插件也不会在后台继续处理请求。解除占用后可以直接重试。

组合包的根目录只用于发现成员。内置插件与普通副本同 ID 时，无论宿主传入路径还是扫描安装目录，都在选版本前排除普通副本，保留用户文件。

## 验证结果

2026-12-15 在 Windows 上使用仓库虚拟环境验证。

- `python -B -m pytest -o addopts= -q tests/unit_tests/core/extension` 通过 327 项。覆盖只读目录、开关、并发写入、冲突暂存与文件替换失败。
- 实际持有 Windows 文件句柄，短暂占用后两个文件均成功保存，持续占用时均保留原内容。
- 用本次 Core 搭配改造前的 JiuwenSwarm 和该版本锁定的 Gateway，插件管理、启动及恢复相关 471 项通过。改造前的 Gateway 搭配本次 Core，相关 1,065 项通过。旧宿主不主动启用新接口，也不会自动迁移工作区。

2026-12-16 复查后，在 Windows 上重跑 Core 扩展模块 340 项、Gateway 扩展模块 1,064 项和 JiuwenSwarm 插件管理 465 项，最终一轮均通过。

- 持有安装记录的文件句柄时，启用返回失败，业务事件仍由默认处理函数接收。释放句柄后再启用，重启仍然生效。
- 保存期间取消启用，或注册处理函数失败，插件没有接收业务请求，恢复开关后可以重试。
- Gateway 上传控件重载用例在修复前后都偶发返回另一种拒绝理由。两种结果都会拒绝上传，本次未修改该行为。

结果覆盖系统插件相关路径。其他业务模块及非 Windows 平台未在本地做全量回归。
