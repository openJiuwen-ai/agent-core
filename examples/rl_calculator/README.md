Calculator 强化学习示例
=======================

请先阅读仓库文档 **[DeepAgent 强化学习](../../docs/zh/2.开发指南/高阶用法/DeepAgent强化学习.md)**，其中说明了详细的 **verl**、**vLLM / vllm-ascend**、OpenYuanrong 等环境与依赖部署，以及通用训练流程。


本示例演示如何使用 openjiuwen 的 `openjiuwen.agent_evolving.agent_rl` 模块训练一个借助计算器工具求解数学题的 DeepAgent（Harness 运行时）。

目录结构
--------

- `sample_processing.py`：将 Parquet 行转换为 agent 输入（`query` + `ground_truth`）。
- `prompts.py`：计算器场景的系统提示词模板。
- `tools.py`：计算器工具，支持算术、代数化简和方程求解。
- `reward.py`：奖励函数，答案正确记 1 分，否则 0 分。
- `train.py`：训练入口，配置 `RLConfig`，注册 reward / tool / task_data_fn，创建 `OfflineRLOptimizer` 并调用 `train()` 开启训练。

运行步骤
--------

1. 安装计算器工具依赖：

   ```bash
   pip install simpleeval
   ```

2. 准备 Calc-X 数据（两种来源，任选其一）：

   **方式 A：示例自带的压缩包（数据已按本示例整理好，最省事）**

   从 [calc-x-data.zip](https://drive.google.com/file/d/1bQF0Etkw2TC6W7SX-LPA6Aq4XmLZC4e6/view?usp=drive_link)
   下载并解压，得到一个含 `train.parquet` 与 `test.parquet` 的目录。
   Parquet 含 `question`、`result` 两列，分别对应题目与标准答案，**无需再做转换**。

   **方式 B：Hugging Face 官方数据集 `MU-NLPC/Calc-X`**

   该数据集是 Calc-X 各子集的合并版本，也是方式 A 的上游。下载：

   ```bash
   hf download --repo-type dataset --local-dir /path/to/Calc-X MU-NLPC/Calc-X
   ```

   下载后是数据集仓库的原始布局，需要一步处理才能喂给 `train.py`：

   ```
   /path/to/Calc-X/
     README.md
     data/
       train-00000-of-00001-<hash>.parquet        # 319169 行
       validation-00000-of-00001-<hash>.parquet   #   3277 行
       test-00000-of-00001-<hash>.parquet         #   6096 行
   ```

   - 列与方式 A 不同：除 `question` / `result` 外还有 `id`、`chain`、`source_ds`。
     `sample_processing.py` 只读 `question` / `result`，多出来的列不影响训练。
   - `train.py` 默认找 `train.parquet` / `test.parquet`，而这里带 split 前缀和
     hash 后缀。**任选一种**处理：
     - 建软链，保持 `DATA_DIR` 不变：

       ```bash
       cd /path/to/Calc-X/data
       ln -s train-00000-of-00001-<hash>.parquet train.parquet
       # 本示例的 val_files 指向 test.parquet，所以下面这个就是验证集
       ln -s validation-00000-of-00001-<hash>.parquet test.parquet
       ```

       即 `val_files` 实际读的是 HF 的 `validation` split。想改用 HF 的 `test`
       split 做验证，把第二条软链指向 `test-00000-of-00001-<hash>.parquet` 即可。
     - 或直接把 `TrainingConfig.train_files` / `val_files` 改成真实文件名，
       跳过 `DATA_DIR`。
   - **已知限制**：`result` 列并非全是数值——`aqua_rat`、`math_qa` 两个子集是
     选择题（`A`/`B`/`C`…），全量 319169 行里约 15.6 万行是数值答案。
     `reward.py` 按数值比较判分，选择题行基本拿不到分。想快速得到有意义的
     reward 曲线，建议按 `source_ds` 过滤出数值子集（如 `gsm8k`、`mawps`、
     `ape210k`）：

     ```bash
     python - <<'PY'
     import pandas as pd
     df = pd.read_parquet("/path/to/Calc-X/data/train-00000-of-00001-<hash>.parquet")
     df = df[df["result"].astype(str).str.fullmatch(r"-?\d+(\.\d+)?")]
     df.to_parquet("/path/to/Calc-X/data/train.parquet", index=False)
     PY
     ```

3. 编辑并启动训练：

   打开 `examples/rl_calculator/train.py`，至少配置好以下内容：

   - **Parquet 训练/验证数据**：修改文件顶部的 `DATA_DIR`，使其指向第 2 步的目录
     （目录中应有 `train.parquet`、`test.parquet`；用方式 B 时见上面的软链说明）。
   - **基座模型**：在 `TrainingConfig` 中设置 `model_path`，指向本机 Hugging Face 格式的模型目录。
   - **其它**：按需调整 `save_path`（checkpoint 输出）、`n_gpus_per_node`、`visible_device` 等。

启动元戎分布式计算框架，其中log_path为日志输出的路径：
   ```bash
   yr start --master -l DEBUG -d log_path
   ```

配置环境变量，终端中输入ifconfig查看ifname和ip：
   ```bash
eth0: flags=4163<UP,BROADCAST,RUNNING,MULTICAST>  mtu 1442
        inet XX.XX.XX.XX  netmask 255.255.0.0  broadcast 0.0.0.0
        ether 02:55:ac:10:00:6f  txqueuelen 1000  (Ethernet)
        RX packets 2296835  bytes 4487448162 (4.1 GiB)
        RX errors 0  dropped 0  overruns 0  frame 0
        TX packets 1850832  bytes 685011490 (653.2 MiB)
        TX errors 0  dropped 0 overruns 0  carrier 0  collisions 0

lo: flags=73<UP,LOOPBACK,RUNNING>  mtu 65536
        inet 127.0.0.1  netmask 255.0.0.0
        loop  txqueuelen 1000  (Local Loopback)
        RX packets 21306806  bytes 3990489575 (3.7 GiB)
        RX errors 0  dropped 0  overruns 0  frame 0
        TX packets 21306806  bytes 3990489575 (3.7 GiB)
        TX errors 0  dropped 0 overruns 0  carrier 0  collisions 0**
   ```
配置环境变量：
   ```bash
export HCCL_SOCKET_IFNAME=eth0
export GLOO_SOCKET_IFNAME=eth0
export VLLM_DP_MASTER_IP=XX.XX.XX.XX
export DISTRIBUTED_BACKEND=yr 
export HCCL_EXEC_TIMEOUT=3600
export HCCL_CONNECT_TIMEOUT=3600
export HCCL_IF_BASE_PORT=48890
export TASK_QUEUE_ENABLE=1
export VLLM_ASCEND_ENABLE_NZ=0
export VLLM_USE_V1=1
   ```

启动训练：
   ```bash
   cd examples/rl_calculator
   python train.py
   ```

训练结束或重启训练服务时关闭元戎：
   ```bash
   yr stop
   ```

运行设备
--------

上面是昇腾（NPU）+ 元戎（`yr`）的默认路径。在非昇腾（GPU）主机上按下面做。

**GPU 主机**：`trainer.device` 自动判定为 `cuda`，无需在 `train.py` 里设置。
需要强制指定时：

```bash
export VERL_DEVICE=cuda
```

卡数与可见设备仍由 `TrainingConfig` 的 `n_gpus_per_node` / `visible_device` 决定。

**没有 OpenYuanrong（`yr`）时**：跳过元戎相关步骤。

- 不执行 `yr start` / `yr stop`。
- 不设置 `DISTRIBUTED_BACKEND` 及 HCCL 相关变量。
- 分布式后端自动回退到上游 Ray。

Ray 临时目录与 `PYTHONPATH`：

```bash
export RAY_TMPDIR=/path/to/large/disk/ray
export PYTHONPATH="$REPO_ROOT:$EXAMPLE_DIR"
```

GPU 主机上建议设置：

```bash
export VERL_DISABLE_IMAGE_PROBE=1
export VERL_ROLLOUT_CONCURRENCY=4
export VERL_AGENT_MAX_ITERATIONS=4
```

| 变量 | 说明 |
|---|---|
| `VERL_DISABLE_IMAGE_PROBE` | 置 1 跳过图像能力探测 |
| `VERL_ROLLOUT_CONCURRENCY` | 并行 rollout worker 数，默认 40 |
| `VERL_AGENT_MAX_ITERATIONS` | 单次 rollout 内 ReAct 迭代上限，默认 10 |
