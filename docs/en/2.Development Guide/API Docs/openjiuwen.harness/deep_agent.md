# openjiuwen.harness.deep_agent

## class openjiuwen.harness.DeepAgent

```python
class DeepAgent(BaseAgent)
```

The primary agent harness runtime. Wraps a `ReActAgent` with a task loop, workspace, sub-agents, rails, and prompt assembly to form a fully-featured autonomous agent capable of handling complex, multi-step tasks.

Use the [`create_deep_agent`](./factory.md#function-openjiuwenharnesscreate_deep_agent) factory for convenient construction, or instantiate directly and call `configure()`.

**Attributes**:

- **deep_config** ([DeepAgentConfig](./schema/config.md#class-openjiuwenharnessschemadeepagentconfig)): The resolved configuration for this agent.
- **react_agent** (ReActAgent): The inner `ReActAgent` that executes tool-calling rounds.
- **loop_coordinator** ([LoopCoordinator](./task_loop/task_loop.md#class-openjiuwenharnesstask_looploopcoordinator)): Tracks iteration count, token usage, abort requests, and continuation decisions.
- **loop_controller** ([TaskLoopController](./task_loop/task_loop.md#class-openjiuwenharnesstask_looptaskloopcontroller)): Submits rounds, drains follow-ups, and coordinates round completion.
- **event_queue** (PriorityQueue): Internal priority queue for loop events (follow-ups, steers, aborts).
- **event_handler** ([TaskLoopEventHandler](./task_loop/task_loop.md#class-openjiuwenharnesstask_looptaskloopteventhandler)): Processes loop events such as task interactions, completions, and failures.
- **is_initialized** (bool): Whether `configure()` has been called.
- **is_invoke_active** (bool): Whether an `invoke()` or `stream()` call is currently in progress.

### method configure

```python
configure(config: DeepAgentConfig) -> DeepAgent
```

Initialize the agent with the given configuration. Sets up the inner `ReActAgent`, task loop, workspace, rails, tools, sub-agents, and prompt builder.

**Parameters**:

- **config** ([DeepAgentConfig](./schema/config.md#class-openjiuwenharnessschemadeepagentconfig)): Full agent configuration.

**Returns**:

**DeepAgent**: `self`, for method chaining.

### async method invoke

```python
async invoke(
    inputs: dict,
    session: Session,
) -> Dict
```

Run the agent to completion on the given inputs and return the final result.

**Parameters**:

- **inputs** (dict): Input dictionary, typically `{"input": "user message"}`.
- **session** (Session): The session instance for state persistence and streaming.

**Returns**:

**Dict**: Result dictionary containing the agent output.

### async method stream

```python
async stream(
    inputs: dict,
    session: Session,
    stream_modes: list[str] | None = None,
) -> AsyncIterator
```

Run the agent and yield intermediate streaming events.

**Parameters**:

- **inputs** (dict): Input dictionary.
- **session** (Session): The session instance.
- **stream_modes** (list[str], optional): Stream mode filters. Default: `None`.

**Returns**:

**AsyncIterator**: An async iterator of streaming events.

### async method follow_up

```python
async follow_up(
    msg: str,
    task_id: str | None,
    session: Session,
) -> None
```

Enqueue a follow-up message for the currently running task loop.

**Parameters**:

- **msg** (str): The follow-up message content.
- **task_id** (str | None): Optional task ID to target a specific task.
- **session** (Session): The current session.

### async method steer

```python
async steer(
    msg: str,
    session: Session,
) -> None
```

Enqueue a steering message that redirects the agent mid-run.

**Parameters**:

- **msg** (str): The steering instruction.
- **session** (Session): The current session.

### async method abort

```python
async abort(
    session: Session,
) -> None
```

Request the agent to abort the current task loop gracefully.

**Parameters**:

- **session** (Session): The current session.

### Background tools in an interaction session

On a `DeepAgent` instance, register the host callback before calling `await agent.start(session=session)`.
The callback receives the session ID. When pending user input and approval allow it, call
`stream = await agent.attach_output()`. If it returns `None`, retry when the session is eligible.

For managed Shell calls the combined stdout/stderr prefix and temporary overflow each have a
`max_output_bytes` budget. Pipes continue draining after both budgets are exhausted, and a
foreground result carries a truncation marker for the affected channel.

Configure `allow_background` and optional `auto_background_after_ms` on the tool card's `background` policy. LOCAL Bash accepts `run_in_background=true` and PowerShell accepts `background=true` for immediate handoff. False or omission still observes the configured foreground window. Explicit background requests without a managed runtime return a recoverable error. The receipt keeps the original tool call ID and carries a `background_task_id` and an optional `output_file`. Completion arrives as a framework-originated `UserMessage` at a legal tool-result boundary or in an independent system turn.

Jobs with committed receipts survive `cancel_round`. Stopping the interaction terminates its remaining jobs.
Tasks are process-local.

### method set_background_turn_wakeup_callback

```python
def set_background_turn_wakeup_callback(
    self, callback: Callable[[str], Any] | None, *,
    require_request_id: bool = False, require_tool_admission: bool = False
) -> None
```

**Parameters** — A synchronous or asynchronous `callback(session_id)` signals pending work.
Pass `None` to unregister it. With `require_request_id=True`, register the system turn's receiver before
calling `await agent.attach_output(background_request_id=request_id)`. With `require_tool_admission=True`,
the host must set `_background_tools_admitted=True` on each eligible user input.

### method set_background_task_state_callback

```python
def set_background_task_state_callback(self, callback: Callable[[dict], Any] | None) -> None
```

**Parameters** — A synchronous or asynchronous callback receives running and terminal task snapshots.
Pass `None` to stop observing.

### method set_background_output_dir_resolver

```python
def set_background_output_dir_resolver(self, resolver: Callable[[str], Path | None]) -> None
```

**Parameters** — The synchronous resolver returns the private workspace for a session ID.
If the workspace is unavailable or the write fails, the completion notice includes a bounded excerpt.

### method list_background_tasks

```python
def list_background_tasks(self) -> list[dict]
```

**Returns** — Running task snapshots for this session.

### method has_background_work

```python
def has_background_work(self) -> bool
```

**Returns** — True while executions or undelivered notices still need this session.

### async method cancel_background_task

```python
async def cancel_background_task(self, task_id: str) -> str
```

**Parameters** — The task ID from the original launch receipt.
**Returns** — `cancelled`, `already_terminal`, or `not_found`.

### async method attach_output

```python
async def attach_output(
    self, *, steal: bool = False, background_request_id: str | None = None
) -> Optional[InteractionOutputStream]
```

**Parameters** — `steal` controls replacement of an ordinary reader. For a dedicated background
reader, pass the nonempty ID already registered by the host and leave `steal=False`.

**Returns** — `InteractionOutputStream | None`. Pending user work, an existing reader, an active goal or a pending interaction
can prevent admission. The method then returns `None` immediately. The host can retry when the session becomes eligible.

An explicitly identified background reader closes after its granted round. Input queued after the grant runs on the next available reader. Background receipts whose context write is temporarily unverifiable are reconciled while the session is idle. A verified notification append can continue the same round when the writer raises after committing it.

Rails can use `AgentCallbackContext.has_pending_user_steering()`, `user_steering_pending_count()` and `drain_user_steering(limit)` for user input. `claim_background_notices(channel, limit)` returns a batch with ordered `items` and a `claim_id` for `steer` or `follow_up`. Confirm only after the context write, using `commit_background_notices(claim_id)`, or return the batch using `release_background_notices(claim_id)`. Unconsumed items can be moved with `move_background_notices_to_follow_up(limit)`. `has_pending_background_notices()` reports queued work.

### method add_rail

```python
add_rail(rail: Rail) -> DeepAgent
```

Register an additional guardrail on the agent.

**Parameters**:

- **rail** (Rail): The rail instance to add.

**Returns**:

**DeepAgent**: `self`, for method chaining.

### method create_subagent

```python
create_subagent(
    subagent_type: str,
    subsession_id: str,
) -> DeepAgent
```

Create and return a configured sub-agent of the given type.

**Parameters**:

- **subagent_type** (str): The sub-agent type identifier (e.g. `"browser"`, `"code"`, `"research"`).
- **subsession_id** (str): A unique session ID for the sub-agent.

**Returns**:

**DeepAgent**: The newly created sub-agent instance.

### method load_state

```python
load_state(session: Session) -> DeepAgentState
```

Load the persisted agent state from the session.

**Parameters**:

- **session** (Session): The session to load from.

**Returns**:

**[DeepAgentState](./schema/state.md#class-openjiuwenharnessschemastate-deepagentstate)**: The loaded state, or a fresh default state if none was persisted.

### method save_state

```python
save_state(
    session: Session,
    state: DeepAgentState,
) -> None
```

Persist the agent state into the session.

**Parameters**:

- **session** (Session): The session to save into.
- **state** ([DeepAgentState](./schema/state.md#class-openjiuwenharnessschemastate-deepagentstate)): The state to persist.

### method clear_state

```python
clear_state(
    session: Session,
    clear_persisted: bool = True,
) -> None
```

Reset the in-memory agent state and optionally remove the persisted copy.

**Parameters**:

- **session** (Session): The session whose state to clear.
- **clear_persisted** (bool, optional): Whether to also remove the persisted state from the session store. Default: `True`.
