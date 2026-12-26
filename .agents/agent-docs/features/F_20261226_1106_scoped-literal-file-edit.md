---
id: F_20261226_1106_scoped-literal-file-edit
title: 按工具实例开放受限未读精确编辑
type: F
author: MengHan18
author_email: hanmeng22@huawei.com
modules:
- openjiuwen/harness
files:
- openjiuwen/harness/tools/filesystem.py
- tests/unit_tests/harness/tools/test_direct_file_edit.py
designs: []
design_note: 用户确认按一体机 A 版最终时间线迁移，复用现有文件锁、版本检查和覆盖保护。
---

# 按工具实例开放受限未读精确编辑

## 背景

一体机 A 版的 Normal 评测沙箱允许模型在已知原文且能唯一定位时直接局部编辑。此次迁移保留 Core 原有默认预读行为，通过 EditFileTool._can_edit_unread(path) 让指定子类显式选择该路径。调用者需要自己限定适用目录、文件类型及大小。

## 当前行为和决策

1. 默认方法返回 False，普通 EditFileTool 仍要求先调用 read_file。
2. 只有没有读取状态、本地路径、非 replace_all、非空原文且子类同意时进入直接编辑。
3. 按换行规范化后的原始 old_string 精确匹配一处。直接编辑不使用引号容错或 XML 反转义扩大匹配。
4. 沿用每文件锁和已有后端条件写。写入前另核对设备、inode、mtime、ctime 和大小。外部进程仍可能在普通非条件写后端的最后一次检查后竞争，因此不承诺跨进程原子性。
5. 内部读取不登记为模型显式阅读全文。成功编辑保留部分读取状态，不能随后直接覆盖整份文件。已有过期或其他调用者私有状态不能借此绕过。
6. Normal 的评测沙箱子类负责限制在项目内、不超过 512 KiB 的普通文本文件。该策略不写入 Core 的全局默认。

## 采用与放弃

保留本分支此前的写入者隔离和完整覆盖范围修复。没有照搬现场使用 tuple 比较 owner 的旧代码。grep 和 glob 沿用 A 版最终恢复的原生行为，未带回曾撤销的搜索顺序修改。模型异常、任务调度和评测用语由 Swarm 维护。

## 验证

文件工具相关回归 147 项通过，排除 6 项 grep 相关用例。初次包含所有文件工具的运行中，5 项 grep 在 Windows 路径上失败，其余 147 项通过。grep 命令拼接问题在历史调研中已有记录，测试和结果需区分。

新增回归通过真实文件入口覆盖默认拒绝、单处成功、禁止全文覆盖、重复匹配、空白原文、replace_all、引号和 XML 近似匹配、外部改写及已读状态过期。Swarm 联调结果在配套迁移清单记录。

## 集成顺序

Core 和 Swarm 修复分支需要配套使用。为使分支联调可复现，Swarm 修复分支临时固定本 Core fork 的完整提交号，不使用浮动分支。提交上游时先合入 Core，再将 Swarm 依赖切换为官方仓库实际包含修复的 SHA 并更新锁文件；不得把 fork 的联调 pin 当作上游发布依赖。源码联调通过不等同于已在一体机部署或复测。
