---
id: B_20261208_1017_cron-delete-unconfirmed-reported-done
title: 定时任务删除未成功或未确认，撤销仍报告全部完成
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/effects.py
  - openjiuwen/harness/revert/models.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/tools/cron.py
  - tests/unit_tests/harness/revert/test_revert_cron.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 定时任务删除未成功或未确认，撤销仍报告全部完成 修复记录

本文用到的词：
- **撤销工具**：撤销一次调用时要调用的另一个工具。`cron_create_job` 的撤销工具是 `cron_delete_job`，参数取创建结果里的任务 id。
- **回执**：撤销工具的返回值。swarm 生产环境走带确认的传输：AgentServer 把删除请求发给 Gateway，Gateway 删完回一条
  `{"deleted": true|false}`；只确认收到报文的传输（旧的、自定义的）只能回"已提交"。
- **任务存储**：Gateway 持有的 `cron_jobs.json`，以它为准判断任务在不在。

贯穿全文的例子：用 `cron_create_job` 建四个禁用的测试提醒，各自从撤销看板撤销。
"拒绝删除"一条让 Gateway 回 `{"deleted": false}`；"暂不投递"一条让传输层收下删除请求但不投递；"正常删除"一条走真实 Gateway；
"抛异常对照"一条事先用 Gateway 接口删掉，让删除工具抛出 `job not found`。

## 现象与影响

- 实际（修复前）："拒绝删除"的删除工具返回裸 `False`，"暂不投递"返回 `True`，两者看板都显示"全部完成"，任务存储里任务仍在。
  下一轮模型收到"已撤销：已执行 cron_delete_job … 整体结果：全部完成"。只有抛异常的对照报告了失败。
- 预期：删除没成功记失败；请求已提交但没确认记"已提交、待确认"，不算撤掉，可以再撤；只有拿到 Gateway 的删除确认才报告已删除。
- 影响：用户以为提醒已删，提醒却还会按时触发；模型也会据此回答"已经删掉了"。

## 关联设计与当前契约

设计 D-04 规定声明了撤销工具的调用"调用撤销工具"，没有规定怎样算撤掉。S_20 不变量 8 只把 `FAILED`、`CANCELLED` 当作没撤掉。
本次在 D-04、§5.8 各补一条，S_20 新增不变量 18，不变量 8 加上 `PENDING`。

## 根因与修复决策

根因有两处：

- core：`_run_command` 只把抛异常和 `success: false` 当失败，裸 `False` 和"只提交"的回执都算成功。
- swarm：`CronTools.delete_job` 只要任务在 AgentServer 的本地视图里，就发出删除并返回 `True`，不看 Gateway 回的 `deleted`；
  传输层只回"已提交"时同样返回 `True`。

修复：

- 撤销声明新增回执检查 `EffectDeclaration.revert_check`（`RevertCheck(field, done, pending)`）。`effects.revert_outcome` 读回执：
  裸 `False` 或 `success: false` 为失败；字段值在 `done` 中为完成；在 `pending` 中或没有该字段为"已提交、待确认"；其他值为失败。
- 新结果 `EffectOutcome.PENDING`。有这个结果的操作不记撤销（不填 `reverted_by`），整单 `PARTIAL`；
  说明写"已提交、尚未确认：执行 cron_delete_job {"job_id": "…"}（…）；它的效果可能还在"，整体结果写"部分完成（有撤销已提交、尚未确认）"。
- core 的 cron 工具用 `delete_receipt` 把后端返回值统一成 `{"job_id", "status", "deleted", "message"}`，`status` 为 `deleted`、`pending`、`not_deleted`；
  后端返回布尔值时 `True` 为 `deleted`、`False` 为 `not_deleted`。`cron_create_job` 的声明带 `CRON_DELETED` 检查。
- swarm 新增 `CronTools.delete_job_receipt`（见 swarm 的 F 文档），只有 Gateway 回 `deleted: true` 才给 `deleted`；`delete_job` 保持布尔返回。

考虑过但没有采用：

- 删除后再向 Gateway 查一次任务是否还在：带确认的传输上，Gateway 的删除回执本身就是存储的结果；只确认收到报文的传输又查不了。
- 把"已提交"记为失败：请求之后可能生效，报失败同样不真实；记待确认并允许再撤更符合实际。

## 回归证据与适用范围

候选：agent-core-undo `feature/tool-undo` 的 8e3c00b27（修复）与 a9a50665f（测试）；swarm 的 86fb11260、7dce144be（功能）与 5711c1902（测试）。

单元测试（`tests/unit_tests/harness/revert/test_revert_cron.py`）：

- `test_a_cron_delete_counts_as_done_only_when_the_backend_confirms_it`：四个任务分别得到 `False`、待确认回执、确认删除、抛异常。
  结果依次为 `FAILED`（任务还在）、`PENDING`（任务还在，操作仍可撤）、`REVERTED`（`status = deleted`）、`FAILED`；下一轮说明逐项对应。
- `test_a_delete_receipt_says_whether_the_job_is_gone`、`test_a_revert_result_is_read_by_its_check`：回执与判定规则本身。
- 修复前的代码上这些测试全部失败；变异检查新增 6 项（裸 `False` 算完成、不读检查、未确认算完成、待确认也记撤销、无状态算删除、`False` 算删除），全部被发现。

真实 WorkSwarm 链路（2026-12-08，临时实例：独立 home、端口和本地假模型）。"拒绝删除"和"暂不投递"是故障注入：临时实例的 `sitecustomize`
在 AgentServer 发出删除时按任务 id 返回注入的 Gateway 回复或"已提交"，不到达 Gateway，并把每次回执写进 `instruments.jsonl`。
"正常删除"走真实 Gateway。看板操作是真实页面（无头 Chrome 点选、确认、读结果）；任务存储直接读文件；模型说明取自下一轮发给模型的请求。

修复前（core 3939f4d9a，swarm 87c3d1576）：

| 任务 | job_id | 工具回执 | 看板 | 任务存储 |
| --- | --- | --- | --- | --- |
| 拒绝删除（注入） | `8158aacd…` | `False` | 全部完成 | 仍在 |
| 暂不投递（注入） | `b69285e2…` | `True` | 全部完成 | 仍在 |
| 正常删除 | `0e1b0b4d…` | `True` | 全部完成 | 已删除 |
| 抛异常对照 | `8aaa61aa…` | 抛出 `job not found` | 部分完成 | 事先已删除 |

修复后（最终代码，会话 `f5fin-c1-*`；重启前的 `f5new-c1-*` 结果相同）：

| 任务 | job_id | 工具回执（`instruments.jsonl`） | 看板结果 | 任务存储 | 下一轮发给模型的说明 |
| --- | --- | --- | --- | --- | --- |
| 拒绝删除（注入） | `13927dd7…` | `status=not_deleted`，`gateway reported the job was not deleted` | 部分完成；执行命令 cron_delete_job {"job_id": "13927dd7…"}：失败 | 仍在 | 没有完成：…（status = not_deleted …）；部分完成 |
| 暂不投递（注入） | `5e8e2c54…` | `status=pending`，`delete request submitted to gateway, not confirmed yet; the job may still exist` | 部分完成；…：已提交，待确认（效果可能还在） | 仍在 | 已提交、尚未确认：…；它的效果可能还在；部分完成（有撤销已提交、尚未确认） |
| 正常删除 | `7cf2b05f…` | `status=deleted`，`gateway confirmed the job was deleted`（Gateway 真实回复 `deleted: true`） | 全部完成；已执行命令 cron_delete_job {"job_id": "7cf2b05f…"} (status = deleted …) | 已删除 | 已撤销：已执行 …（status = deleted …）；全部完成 |
| 抛异常对照 | `e390838e…` | 抛出 `RuntimeError: 'job not found'` | 部分完成；…：失败 (cron_delete_job raised RuntimeError …) | 事先已删除 | 没有完成：…；部分完成 |

再撤待确认的操作：`f5new-c1-hold` 撤销后清单里 #1 仍可撤；解除注入后从看板再撤，Gateway 回 `deleted: true`，看板"全部完成"，任务存储里 `a2feb9f2…` 消失。

## 防错模式与资料同步

- 撤销工具"没抛异常"不等于"撤掉了"。能拿到回执就按回执判断，拿不到确认就如实说待确认。
- 已同步：设计 D-04、§5.8、§10；S_20 不变量 8、18 与数据表；`F_20261130_0350_tool-undo` 的实施演进；swarm 的 `F_20261130_1549_tool-undo-drawer`。

## 遗留与后续

- 在只确认收到报文的传输上，待确认的删除仍会把任务从 AgentServer 的本地视图里隐去（沿用原有的投影行为），模型在这一轮列任务时看不到它。
  带确认的传输（swarm 生产环境）列任务直接问 Gateway，不受影响。
- 回执说明由 core 和 swarm 用英文生成，中文看板照原文显示。
