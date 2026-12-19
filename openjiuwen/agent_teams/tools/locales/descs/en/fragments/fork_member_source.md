### Fork rules while you run on a third-party harness

These rules override the section above: you hold no local conversation to inherit, so **forks come from native teammates only**.

- Every fork must set `fork_source` to a spawned in-process native teammate, never to yourself.
- `fork=true` inherits that teammate's whole current context; `fork="xxx"` inherits a named snapshot the teammate took itself.
- You have no `checkpoint` tool: teammates take their own snapshots; confirm them with `list_checkpoints` before forking.
