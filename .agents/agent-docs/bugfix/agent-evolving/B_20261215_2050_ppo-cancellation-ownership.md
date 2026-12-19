---
id: B_20261215_2050_ppo-cancellation-ownership
title: PPO 取消与产物及样本归属一致性
type: B
author: alan_cheng
author_email: chengshuo5@huawei.com
modules: [agent-evolving]
files:
  - openjiuwen/agent_evolving/agent_rl/online/backends/rl/ppo_engine.py
  - openjiuwen/agent_evolving/agent_rl/online/backends/rl/trainer.py
  - openjiuwen/agent_evolving/agent_rl/online/training_runner.py
  - tests/unit_tests/agent_evolving/agent_rl/online/test_ppo_cancellation_lifecycle.py
designs: []
design_note: 修正既有取消和固定样本批次的实现，保留 Run 枚举与序列化格式。
---

# PPO 取消与产物及样本归属一致性

Refs: #2776 / 原 PR !4377，第 1、2 项及初始化窗口、外层取消反馈。

## 根因与修复决策

仅在导出前检查取消，无法覆盖 RPC 返回前后的竞态；外层 task.cancel 没有设置同一个取消标志。
新增短时线程锁保护取消请求与发布准入，锁内只决定归属，不执行发布 IO。发布前取消阻止发布；
准入之后不能把已发布产物对应样本重新放回队列。外层取消等待实际结果并把产物交回 runner，
runner 记录 ACTIVATING 的归属后结束为 CANCELED，跳过激活。

公共 stop 曾在执行器限时返回后再次无界等待线程，而且 close 不在限时内。
执行器现在让 close 和 worker 共享一个后台清理任务；Runner 将锁和工作等待控制在 30 秒内。
清理未结束时返回仍 active 的既有 Run，样本继续被该 Run 占用，重复 start 返回该 Run。
工作线程结束后才能恢复未发布样本或提交产物归属并结束 Run。未采用强杀 Python 线程，
也未提前写 CANCELED/归还样本，以免尚存写者影响下一批。

Run.status/stage 枚举与持久 JSON 格式不变；stop 返回 active 的含义在操作文档中明确。
跨进程强制退出仍遵循现有 recover 规则，本次没有为宿主增加新的任务协议。

## 回归证据

Python 3.11 独立环境，真实 PPOBatchEngine、PPOTrainingExecutor、TrainingRunner，替身 Ray、
converter、repo、Redis/trajectory store，不启用 GPU 或真实服务。
Event 固定初始化、导出、发布三个窗口，分别执行 stop 和 task.cancel：发布前 publish=0、
pending=2；发布准入后 publish=1、trained=2、pending=0，Run 保留产物。下一批可复用归还样本。
另外将执行器等待缩至 20ms、runner 缩至 30ms，分别阻塞 worker 与 close，公共 stop 均在
200ms 测试上界内返回 active，重复停止和 start 不释放所有权；放行后最终 CANCELED、样本恢复。
补充验证 queued stop 在 executor 启动前生效，以及初始化完成后新建 actor 的最终清理。
含 Service/配置的定向目录：57 passed，4 skipped（torch/verl 可选依赖）。
最新基线组合回归：970 passed，7 skipped。

## 遗留

未执行 GPU 真训、Ray 实集群、外部 Redis、真实 LoRA 发布/热加载或 AIGW 宿主退出验证。
默认 30 秒内部等待上界不替代 Redis/网络自己的超时设置。
