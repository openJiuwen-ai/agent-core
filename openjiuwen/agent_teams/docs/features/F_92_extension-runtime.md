# F_92 Team 扩展事件与成员构建

| 项 | 值 |
|---|---|
| 类型 | feature |
| 日期 | 2026-12-26 |
| 关联规约 | [S_18](../specs/S_18_harness-interaction-contract.md) |

## 生命周期

TeamRuntimeManager 激活时安装监控监听器，停止或入池失败时拆除。投递时重新取得当前进程总线。成员策略从 RailSpec 取得团队名，在模型调用前按订阅版本更新提示分区。可靠性检测器保留同一构建版本的观察窗口，撤销订阅后恢复默认集合。policy_context 与 reliability_context 只在相应构建期间可用。

## 插件成员补充适配

已声明的 provider 在内置后端无法解析时才走 team.create_harness，缺少供应者时显式失败。插件返回带 card 的 MemberRuntime，由团队负责装配与停止。只传显式设置，不继承进程环境。外部成员在公共策略生成后补齐私有身份。不得在跨进程载荷中传递本地总线。

测试分别位于 tests/unit_tests/agent_teams/extensions 与 external。回归覆盖未声明成员拒绝、策略分区更新、检测器撤销、插件成员的创建与停止。
