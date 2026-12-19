### 你运行在三方 harness 上时的 fork 规则

以下规则优先于上文：你没有可被继承的本地对话，因此**只能从原生队友 fork**。

- 每次 fork 都必须填 `fork_source`，且必须是已拉起的 in-process 原生队友，不能是你自己。
- `fork=true` 继承该队友当前的全部上下文；`fork="xxx"` 继承该队友自己打的命名快照。
- 你没有 `checkpoint` 工具：快照只能由队友自己打，用 `list_checkpoints` 核对后再 fork。
