---
id: B_20261209_0946_revert-action-text-in-chinese
title: 中文撤销结果里动作说明和结果消息仍是英文
type: B
author: Song Haoran
author_email: song.haoran@h-partners.com

modules:
  - openjiuwen/harness
files:
  - openjiuwen/harness/revert/presentation.py
  - openjiuwen/harness/revert/reasons.py
  - openjiuwen/harness/revert/manager.py
  - openjiuwen/harness/revert/dependencies.py
  - openjiuwen/harness/revert/external.py
  - tests/unit_tests/harness/revert/test_revert_shown_text.py
designs:
  - D-20261129-1937-tool-undo
design_note: null
---

# 撤销动作文字的中文显示 修复记录

本文用到的词：
- **动作说明**（`RevertAction.detail`）：撤销单上每个动作后面的补充，例如模型给的反向命令在哪个目录执行、恢复环境时哪些包回到哪个版本。
- **结果消息**（`RevertAction.message`）：动作执行后写的说明，例如命令为什么没有执行、失败时的报错。

例子（2026-12-09 WorkSwarm 实测，中文界面）：撤销一个带反向命令的 bash 调用，结果页显示
「已执行命令 pwd > /tmp/…/临时状态.txt given by the model; runs in /tmp/…/reverse/inventory」。

## 现象与影响

动作说明是 Core 写死的英文：`given by the model; runs in <目录>`、`given by the model; the directory it ran in was not recorded`、
`built from the package lists`，恢复环境的 `uninstall bar 2.0`、`the whole environment, as before the call`。
结果消息也一样，如 `` `<命令>` failed: <输出> ``、`the directory the call ran in, <目录>, no longer exists, …`、`the command is denied by the permission policy (…)`。
宿主只翻译了阻碍原因（`reason_text`），中文页面原样显示这两类文字。确认卡（`plan_action`）自己翻了一部分，与页面不一致。

## 根因与修复决策

记录和撤销单统一存英文（下一轮写给模型的说明按 Agent 语言生成，要用原文），翻译留给显示的一侧。阻碍原因有这套机制，动作说明和结果消息没有。

- **动作说明**：新增 `presentation.detail_text(action, cn)`。例子显示为「模型给出；在 /tmp/…/reverse/inventory 执行」，
  目录未记录时「模型给出；原执行目录没有记录，不会执行」，包清单生成的命令「按包清单生成」，
  恢复环境「foo 1.1 → 1.0，卸载 bar 2.0，重新安装 baz 1.0」，整体恢复时前面加「整个环境回到调用前：」。
  命令、路径、包名、版本原样保留；撤销工具的参数（JSON）和权限变化（`0700 → 0755`）本来就不是英文句子，不动。
  英文原句改为 `RUNS_IN`、`CWD_UNKNOWN`、`WHOLE_ENVIRONMENT` 常量，生成和翻译用同一份；确认卡和写给模型的说明复用同一段包文字。
- **结果消息**：撤销自己写的消息改为 `reasons.py` 的模板常量并配中文，`reason_text` 照翻阻碍原因的方式匹配：命令被拦截或被权限策略拒绝、
  执行目录未记录或已不存在、工具超时或结果未知、包已是调用前版本、环境管理器变化、包管理器命令失败或结果不一致、缺少 conda/pip/uv、
  外部路径备份缺失或写不回、人工核实、同一对象撤销失败。
  例：`` `/w/.venv/bin/python -m pip install foo==1.0` 执行失败：ERROR: Could not find … ``。
- **不翻译**：程序和工具自己的输出（pip 报错、撤销工具回复的 `status = deleted: …`）；工作区文件写回时的 `chmod failed` 这类底层消息仍是英文，出现得少，没有一起改。

宿主侧（Swarm `model_view`）在中文页面显示前用这两个函数转换动作，见 Swarm 同名修复记录。

## 回归验证

`tests/unit_tests/harness/revert/test_revert_shown_text.py`：各类动作说明的中英文；确认卡与模型说明的包文字；pip 失败消息保留命令和输出；
真实撤销中模型给的命令说明和"执行目录已不存在"的消息译为中文。`test_revert_reasons.py` 对每个模板常量逐一核对中英文，覆盖新增的结果消息。
撤销测试目录（`tests/unit_tests/harness/revert/`）全部 293 个用例通过。
