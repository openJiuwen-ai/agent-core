---
id: F_20261222_1454_trainer-update-admission
title: Trainer 更新准入与保留版本
type: F
author: yangchunwanwusheng
author_email: wangshuo66_0630@qq.com
modules:
- agent-evolving
files:
- openjiuwen/agent_evolving/trainer/admission.py
- openjiuwen/agent_evolving/trainer/trainer.py
- openjiuwen/agent_evolving/trainer/progress.py
- openjiuwen/agent_evolving/trainer/__init__.py
- openjiuwen/agent_evolving/__init__.py
- tests/unit_tests/agent_evolving/trainer/test_trainer.py
designs: []
design_note: 单模块、默认关闭的小范围扩展，未单独出设计文档；取舍记录在本文。
---

# Trainer 更新准入与保留版本实施记录

## 问题

`Trainer` 对单个更新直接写回，多候选只在候选之间取最优，返回最后一版，`latest.json` 每轮覆盖。
验证分数变差时，返回的智能体可能低于起点，且无法从检查点找回较好的版本。
另外 `on_train_end` 收到的是训练前基线评估。

## 实际实现与决策

- 新增可选参数 `admission(current, proposed) -> AdmissionDecision`，内置 `require_higher_mean_score`。
  接受才保留，拒绝用 `Operator.load_state` 恢复并调用 `Callbacks.on_update_rejected`。
- 默认 `None`，行为不变。原因：现有调用方依赖“每次更新生效”；部分算子 `get_state()` 为空，无法撤销；
  单次评估有噪声，是否退回应由使用方决定。
- 只用一个开关，没有另加 keep_best：准入开启后当前算子始终是保留版本，返回值与 `latest.json`
  随之正确，检查点结构不变。
- 评估的是 `update()` 结束后的算子状态。返回的更新、updater 直接写回算子的更改、两者兼有，都作为一个版本评估，
  按结果提交或恢复；状态与保留版本相同则不评估。优化器直接写回并返回空字典是已有用法，若先恢复保留版本再应用
  返回值，这类更新会被丢弃，也从不评估。
- 保留版本的状态在 `update()` 之前深拷贝。消息列表形式的提示词可能被原地修改，只保存引用时保留版本会一起改变，
  无法恢复。`update()` 中途失败时同样恢复保留版本。
- 各候选的快照和每次恢复也都深拷贝。`Operator` 没有约定 `get_state()` 返回副本、`load_state()` 不留用传入对象，自定义算子
  两边都直接用内部对象时，后一个候选的原地修改会改到前面已通过的版本，或带着上一个候选的改动去评估。
- 可调算子的 `get_state()` 为空时，在 `train()` 开始处报错，早于任何写入：对它的直接写入既发现不了也撤销不了。
  代价是智能体只要暴露这类算子就不能开启准入，即使 updater 不改它；仓内提供 `get_operators()` 的只有
  `ReActAgentEvolve`，其算子都能恢复。
- `on_train_end` 改为传入返回版本最近一次验证评估（默认行为的缺陷修复）。
- `on_train_begin`、`on_train_epoch_end`、`on_train_end` 收到的都是智能体当时所持版本的评估，被拒提议的评估只经
  `on_update_rejected` 给出。轮末回调触发时算子已恢复，`best_score` 也是保留版本的分数；若此时传入被拒提议的评估，
  按 `eval_info` 记录指标的回调会把它算到保留版本上。
- 交给准入函数和轮末回调的评估列表是副本。保留版本的评估还要参与后续各轮比较，对方原地排序会打乱按用例的配对。
- 每个被评估的提议记一行日志，包含分数、结论和原因，与默认模式多候选的日志对应。

## 与设计的偏差

无。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 | 实际结果 | 未覆盖项 |
| --- | --- | --- | --- | --- |
| 2026-12-23 单元测试 | 基于 develop 487ba9397，Windows 11，CPython 3.11 | `pytest -o addopts="" tests/unit_tests/agent_evolving --continue-on-collection-errors` | 2080 通过、39 跳过、16 失败，`test_ppo_executor.py` 因缺少 omegaconf 无法收集；未修改的 develop 为 2040 通过，失败项和收集错误逐项相同 | 真实模型与系统测试未运行，未在 Linux 上运行 |
| 2026-12-23 直接写回回归 | 同上 | `pytest -o addopts="" tests/unit_tests/agent_evolving/trainer/test_trainer.py` | 相关用例 18 项，其中 15 项在“先恢复再应用返回值”的实现上失败，现全部通过 | 同上 |
| 2026-12-23 多候选原地修改 | 同上，自定义算子直接交出并留用内部对象 | 同上 | 用例 3 项，其中 2 项在快照不隔离的实现上失败，现全部通过 | 同上 |
| 2026-12-23 回调与所持版本对应 | 同上 | 同上 | 用例 6 项，在轮末传入被拒评估的实现上全部失败，现全部通过；该文件共 93 项通过 | 同上 |
| 2026-12-23 随机更新序列核对 | 同上，真实 `LLMCallOperator` 与检查点文件，替身 updater、evaluator 和准入函数；脚本未入库 | 开启准入与默认模式各 1500 组，参照结果按接口约定独立推演 | 回调收到的评估、`best_score`、准入入参与日志、`latest.json`、返回版本和续训结果全部一致 | 同上 |
| 2026-12-23 智能体核对 | 基于 develop 348ea4d2a、调整轮末回调之前的版本；真实 `ReActAgentEvolve` 与 `SingleDimUpdater`，替身模型与 evaluator | 直接写回较好、较差版本，含原地修改消息列表 | 较好版本保留；较差版本被拒后，算子状态和智能体的 `prompt_template` 都恢复 | 同上 |
| 2026-12-22 复现脚本 | 真实 `LLMCallOperator`，替身 updater/evaluator | 三个退化场景 | 默认仍返回较差版本；开启准入后保留最好版本 | 同上 |

## 已知遗留

| 遗留项 | 性质 | 影响 | 后续入口 |
| --- | --- | --- | --- |
| `SingleDimUpdater.get_state()` 恒为空 | 范围外 | 内置优化器不跨轮保存状态，未观察到丢失；带状态的自定义优化器续训会丢失 | 需要时让 updater 委托优化器 |
| updater 内部状态不随拒绝回滚 | 有意取舍 | 仅影响有内部状态的 updater | 需要时扩展 Updater 协议 |
| 未开启准入时，`_select_best_candidate_on_val` 的快照仍是引用 | 原有行为，范围外 | 只影响直接交出并留用内部对象的自定义算子；仓内 `LLMCallOperator` 整值替换，不受影响 | 需要时用同样的拷贝处理 |
| 单次评估无统计裕度 | 有意取舍 | 噪声评估器下可能误接受或误拒绝 | 自定义准入函数 |
