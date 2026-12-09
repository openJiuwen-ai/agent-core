NL2SQL 强化学习示例
===================

请先阅读仓库文档 **[DeepAgent 强化学习](../../docs/zh/2.开发指南/高阶用法/DeepAgent强化学习.md)**，其中说明了详细的 **verl**、**vLLM / vllm-ascend**、OpenYuanrong 等环境与依赖部署，以及通用训练流程。

本示例基于 Spider NL2SQL 数据集，利用 openjiuwen 的 `openjiuwen.agent_evolving.agent_rl` 模块提供一个自然语言转化为 SQL 的 DeepAgent（Harness 运行时）。

目录结构
--------

- `prepare_data.py`：将原始 Spider 的 JSON 数据（question / query / tables.json 等）转换为 RL 训练使用的 Parquet 数据。
- `sample_processing.py`：把 Parquet 中的每一行映射为 **`query`**（由库标识、Schema 文本与自然语言问题拼成的任务输入）和 **`ground_truth`**（含 gold SQL 等标注的字符串，reward 据此打分）。
- `prompts.py`：NL2SQL 场景的系统提示词模板。
- `tools.py`：`execute_sql` 工具，直接在 SQLite 上执行 SQL，并返回详细结果 / 错误信息，供模型调试和纠错。
- `sql_eval.py`：SQL 执行匹配逻辑（执行 gold / pred 两条 SQL，比较结果集是否等价）。
- `reward.py`：奖励函数，调用 `sql_eval` 做执行结果匹配，等价记 1 分，否则 0 分。
- `train.py`：训练入口，配置 `RLConfig`，注册 reward / tool / task_data_fn，创建 `OfflineRLOptimizer` 并调用 `train()` 开启训练。

运行步骤
--------

1. 安装 SQL 依赖：

   ```bash
   pip install sqlparse
   ```

2. 准备 Spider 数据（两种来源，任选其一；两者目录结构相同，后续步骤一致）：

   **方式 A：示例自带的压缩包**

   从 [spider_data.zip](https://drive.google.com/file/d/1uHoxsz3yaalgv3QMfq910UqdvQu3-KwM/view?usp=drive_link)
   下载压缩包并解压，得到 Spider 数据根目录（下文记为 `SPIDER_DIR`）。

   **方式 B：按 Spider 官方指引下载**

   按 <https://yale-lily.github.io/spider> 页面的 Download 指引，下载
   `spider_data.zip`（官方在 Google Drive 上的同一份打包）。解压后目录结构为：

   ```
   $SPIDER_DIR/
     train_spider.json       # 7000 条 / 140 库
     train_others.json       # 1659 条 / 6 库（与上者合并才是官方训练集）
     dev.json                # 1034 条 / 20 库
     tables.json             # 166 个库的表结构
     database/<db_id>/<db_id>.sqlite
     test.json, test_tables.json, test_database/   # 可选，仅 test 集需要
   ```

   两种来源解压出来是同一套文件，`prepare_data.py` 不区分来源，**无需额外转换**，
   直接走第 3 步。它按固定文件名读取：
   - 训练集 = `train_spider.json` + `train_others.json`（后者存在才合并）；
   - 验证集 = `dev.json`；
   - `test.json` 存在时额外生成 `test.parquet`，并优先用 `test_tables.json`。

   若下载到的压缩包多套了一层目录（如 `spider_data/spider_data/...`），把
   `SPIDER_DIR` 指到真正含 `tables.json` 的那一层即可。

3. 准备数据库环境变量：

   ```bash
   SPIDER_DIR=/path/to/spider_data
   ```

4. 生成 Parquet 数据：

   ```bash
   cd examples/rl_nl2sql

   python prepare_data.py \
     --spider_dir "$SPIDER_DIR" \
     --output_dir /path/to/output
   ```

   会在输出目录下生成 `train.parquet` / `dev.parquet`（以及可选的 `test.parquet`），
   列为 `question / gold_sql / db_id / db_source / schema_text`。

5. 配置 Spider 数据路径供工具和奖励函数使用：

   ```bash
   export SPIDER_DATA_DIR=$SPIDER_DIR
   ```

6. 编辑并启动训练：

   打开 `examples/rl_nl2sql/train.py`，至少配置好以下：

   - **Parquet 训练/验证数据**：修改文件顶部的 `DATA_DIR`，使其指向第 4 步 `prepare_data.py` 的 `--output_dir`（目录中应有 `train.parquet`、`dev.parquet`）。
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
   cd examples/rl_nl2sql
   python train.py
   ```

训练结束或重启训练服务时关闭元戎：
   ```bash
   yr stop
   ```

运行设备与分布式后端
--------------------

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
