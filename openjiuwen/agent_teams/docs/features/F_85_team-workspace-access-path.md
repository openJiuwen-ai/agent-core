# 团队共享工作区短绝对路径

| 项 | 值 |
| --- | --- |
| 类型 | feature |
| 编号 / slug | F_85 / team-workspace-access-path |
| 日期 | 2026-12-01 |
| 关联 spec | [共享工作区](../specs/S_13_team-workspace.md)、[提示词与 Rails](../specs/S_09_prompts-and-rails.md) |

成员的当前目录可以是项目或 worktree，团队共享目录在独立磁盘位置。本地成员收到指向同一物理目录的短绝对路径，可以用文件工具、Shell 和外部 CLI 直接打开。文件锁、Git 版本和持久化数据继续使用原有工作区。旧会话在目录引用变化时重新收到团队信息。

Windows 别名目录沿用用户临时目录的 ACL，并支持目录名中的中文和空格。短路径无法使用时记录原因，旧 `.team/{team_name}/…` 继续解析到共享根下的对应文件。

Linux 上验证文件写入、Shell 读取、链接冲突保护、清理与重建。Windows junction 需要实机验证。

`workspace_meta` 与文件工具按解析后的工作区相对路径检查同一把锁。启用 `LOCK` 策略后，其他成员持有有效锁时跳过写入并报告持锁人。
