# openjiuwen.agent_evolving.trainer

`openjiuwen.agent_evolving.trainer` 提供自演进训练编排：评估 → 前向 → 更新器生成更新 → 写回算子 → 再评估，并支持检查点与恢复。

---

## class openjiuwen.agent_evolving.trainer.trainer.Trainer

编排「评估 → 生成更新 → 写回」的自进化循环，依赖 `Updater` 与 `BaseEvaluator`，可选检查点与恢复。

```text
class Trainer(
    *,
    updater: Updater,
    evaluator: BaseEvaluator,
    extractor: Optional[TrajectoryExtractor] = None,
    callbacks: Optional[Callbacks] = None,
    num_parallel: int = TuneConstant.default_parallel_num,
    early_stop_score: float = TuneConstant.default_early_stop_score,
    checkpoint_dir: Optional[str] = None,
    resume_from: Optional[str] = None,
    checkpoint_every_n_epochs: int = 1,
    checkpoint_on_improve: bool = True,
    checkpoint_manager: Any = None,
    admission: Optional[AdmissionFn] = None,
)
```

**参数**：

* **updater**(Updater)：根据轨迹与评估结果生成参数更新。
* **evaluator**(BaseEvaluator)：对模型输出与期望答案打分。
* **extractor**(TrajectoryExtractor，可选)：从 Session 抽取轨迹；默认 `TrajectoryExtractor()`。
* **callbacks**(Callbacks，可选)：训练生命周期钩子。
* **num_parallel**(int，可选)：推理与评估的并行数。默认值：`TuneConstant.default_parallel_num`。
* **early_stop_score**(float，可选)：验证分数达到该值即停止。默认值：`TuneConstant.default_early_stop_score`。
* **checkpoint_dir**(str，可选)：检查点目录；为 `None` 则关闭检查点。
* **resume_from**(str，可选)：从中恢复的检查点路径。
* **checkpoint_every_n_epochs**(int，可选)：每 N 轮保存一次。默认值：`1`。
* **checkpoint_on_improve**(bool，可选)：验证提升时也保存。默认值：`True`。
* **checkpoint_manager**(Any，可选)：自定义检查点管理器；默认使用 `DefaultCheckpointManager`。
* **admission**(AdmissionFn，可选)：更新的准入判断，见[准入](#准入)。默认值：`None`，每次更新都生效。

### set_callbacks(callbacks: Callbacks) -> None

设置训练生命周期回调（如进度打印、指标上报）。

### train(agent, train_cases=None, val_cases=None, num_iterations=TuneConstant.default_iteration_num, **kwargs) -> BaseAgent

执行自演进训练：先做验证基线评估，再多轮「训练前向 → 更新器更新 → 验证评估 → 检查点」。通过 `agent.get_operators()` 获取可优化算子并应用更新。

**参数**：

* **agent**(BaseAgent)：被优化的智能体，需实现 `get_operators()` 且支持带 session 的 invoke。
* **train_cases**(CaseLoader，可选)：训练集；黑盒优化器可不依赖此前向数据。
* **val_cases**(CaseLoader，可选)：验证集；未提供时使用 train_cases。
* **num_iterations**(int，可选)：最大训练轮数。
* **kwargs**：透传给 updater.update 的 config。

**返回**：

**BaseAgent**，训练后的智能体（内部参数已被 updater 更新）。未设置 `admission` 时返回最后一版，其分数可能低于之前某一版，也可能低于起点。

### forward(agent, cases) -> Tuple[float, List[EvaluatedCase], List[Trajectory], List[Any]]

单轮前向：对 cases 推理 → 评估 → 从各 Session 抽取轨迹。

**返回**：

**(平均分数, EvaluatedCase 列表, 轨迹列表, Session 列表)**。

### evaluate(agent, cases) -> Tuple[float, List[EvaluatedCase]]

仅推理与评估，不抽轨迹；返回平均分数与评估结果列表。

### predict_only(agent, cases) -> List[Dict]

仅推理，返回每条的模型输出列表，不返回 Session。

### predict(agent, cases) -> Tuple[List[Dict], List[Any]]

对每条 case 调用 agent.invoke（带 Session），并行度由 num_parallel 控制。

**返回**：

**(模型输出列表, Session 列表)**；Session 用于后续轨迹抽取。

### staticmethod apply_updates(operators: Dict[str, Operator], updates: Updates) -> None

将更新器给出的 updates 应用到算子字典；对 SingleDimUpdater 直接写回时 updates 可能为空，本方法会跳过。

---

## class openjiuwen.agent_evolving.trainer.progress.Progress

训练进度（当前/最大轮数、最佳分数、当前轮分数等），并提供按轮/按 batch 的迭代。

* **start_epoch**(int)：起始轮（恢复时用）。默认值：`0`。
* **current_epoch**(int)：当前轮。默认值：`0`。
* **max_epoch**(int)：最大轮数。默认值：`TuneConstant.default_iteration_num`。
* **current_batch_iter**(int)：当前 batch 步。默认值：`0`。
* **max_batch_iter**(int)：每轮 batch 步数。默认值：`1`。
* **best_score**(float)：历史最佳验证分数，取值范围 [0, 1]。默认值：`0.0`。
* **best_batch_score**(float)：当前轮内最佳 batch 分数。默认值：`0.0`。
* **current_epoch_score**(float)：本轮更新前在训练用例上前向的平均分（黑盒 updater 为 `0.0`）；第一轮开始前是验证基线的分数。默认值：`0.0`。

### run_epoch() -> Generator[int, None, None]

迭代 1..max_epoch，每轮更新 current_epoch 并 yield 轮号。

### run_batch() -> Generator[int, None, None]

迭代 batch 步，更新 current_batch_iter；开始时会将 best_batch_score 置 0。

---

## class openjiuwen.agent_evolving.trainer.progress.Callbacks

训练生命周期钩子；子类可重写以接入日志、早停、指标上报等。

### on_train_begin(agent, progress, eval_info) -> None

训练开始（验证基线评估已完成）时调用。

### on_train_end(agent, progress, eval_info) -> None

训练结束时调用；`eval_info` 是返回的智能体最近一次验证评估结果。

### on_train_epoch_begin(agent, progress) -> None

单轮训练开始时调用。

### on_train_epoch_end(agent, progress, eval_info) -> None

单轮训练结束时调用（best_score 已更新/参数已写回）。`eval_info` 是智能体当前版本最近一次验证评估结果；本轮提议被 `admission` 拒绝时，就是保留版本的评估。

### on_update_rejected(agent, progress, eval_info, reason) -> None

`admission` 拒绝了本轮全部提议时调用，此时算子已恢复，时机在 `on_train_epoch_end` 之前。`eval_info` 是被拒提议的验证评估结果（多个候选时取分数最高者），`reason` 是准入函数返回的原因。其他回调不会收到被拒提议的评估。

---

## 准入

默认情况下 `Trainer` 应用每一次更新；有多个候选时只在候选之间选最好的，不与当前版本比较。传入 `admission` 后，新版本通过检查才保留：

```python
from openjiuwen.agent_evolving.trainer import Trainer, require_higher_mean_score

trainer = Trainer(updater=updater, evaluator=evaluator, admission=require_higher_mean_score)
```

`require_higher_mean_score` 仅在验证平均分严格提高时接受。自定义准入函数拿到两个版本按验证用例顺序排列的逐条结果，返回 `AdmissionDecision(accepted, reason)`：

```python
from openjiuwen.agent_evolving.trainer import AdmissionDecision


def no_case_regresses(current, proposed):
    worse = [new.case_id for old, new in zip(current, proposed) if new.score < old.score]
    return AdmissionDecision(not worse, f"cases got worse: {worse}")
```

设置准入后：

* 按更新后的算子状态判断：updater 返回的更新、直接写入算子的更改，或两者兼有，都作为一个版本评估；状态与保留版本相同时不评估。
* 被拒绝的更新通过 `Operator.load_state` 撤销，updater 中途失败时已经写入的更改同样撤销；多个候选时提交被接受者中分数最高的一个。
* 返回的智能体和 `latest.json` 中的算子状态都是保留版本。`progress.best_score` 和早停以它的分数为准，`on_train_epoch_end` 和 `on_train_end` 收到的是它的评估。断点续训时该分数会重新测量。
* 接受一次更新即视为 `checkpoint_on_improve` 的提升。每个被评估的提议都会记一行日志，包含分数、结论和原因。
* 黑盒 updater 也会评估验证基线，且必须提供验证（或训练）用例。
* 每个版本只评估一次。评估器有噪声时，准入函数应要求一定的提升幅度。
* 算子的 `get_state()` 为空时（例如 Skill 经验算子和上下文演进算子），对它的更改既发现不了也无法撤销。`agent.get_operators()` 中有这类可调算子时，`train()` 在写入之前直接报错。
* 只恢复算子状态，updater 内部保存的状态不回滚。
