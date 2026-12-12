# openjiuwen.extensions.sys_operation.sandbox.providers.jiuwenbox

The JiuwenBox sandbox provider adapts SysOperation file-system, shell, and code-execution interfaces to the JiuwenBox HTTP API. Importing the module registers `fs`, `shell`, and `code` providers for `sandbox_type="jiuwenbox"`.

The first file or execution operation may lazily create a sandbox. Blocking creation runs in a worker thread, and concurrent operations in the same shared scope reuse one creation result. After creation fails, that scope returns the creation error immediately for 30 seconds instead of repeatedly waiting for timeouts. Creation can be retried after the cooldown expires or the shared cache is explicitly cleared.

Lazy acquisition and explicit recreation share a lifecycle lock for each `base_url|isolation`. Acquisitions wait for an ongoing recreation and reuse its published replacement, including through retained providers. Recreation drains initial creation, strictly deletes old instances (including `extra_stale_sandbox_ids`), and completes ACL revocation before granting the replacement access. A failed delete leaves its ID pending and prevents replacement creation; a failed create does not restore the old instance. Caller cancellation does not abandon queued or running recreation. This prevents a duplicate instance's cleanup from revoking the surviving Windows instance's shared-directory ACLs, without skipping revocation or widening shared roots.

Recreation requires the provider's explicit matching `shared_key`. Both creation and recreation use `build_jiuwenbox_shared_scope_key(base_url, isolation_key)`; providers without isolation use `build_jiuwenbox_shared_scope_key(base_url)`, which returns the normalized base URL. A missing/empty key, an empty isolation suffix, or a key for another service raises `ValueError` before any deletion or creation. This removes legacy service-wide recreation via `force_recreate_jiuwenbox_sandbox(base_url)`: existing callers must pass their actual scope key, and bulk policy application must rebuild each scope explicitly. `None` no longer deletes every scope and publishes a replacement under a different flat key. When `JIUWENBOX_SANDBOX_ID` is set, cache reuse does not first write a cached ID into the launcher and shadow the environment binding; existing launcher `extra_params["sandbox_id"]` priority remains unchanged. Sandbox-lost automatic retries do not bypass pending deletion: callers must retry `delete_jiuwenbox_sandbox` successfully before recreating.

Async tool calls and recreations wait for this lock without occupying thread-pool workers. HTTP creation and deletion still run in workers, so waiters cannot exhaust the workers required by the rebuilding owner. Synchronous `_get_sandbox_id` calls retain synchronous locking. Cache cleanup must not evict still-held locks from the weak-reference table: a new caller would otherwise obtain a different lock and reopen the race.

See [BaseFSProvider, BaseShellProvider, and BaseCodeProvider](../../../../openjiuwen.core/sys_operation/sandbox/providers/base_provider.md) for the base contracts. Return types are defined in [sys_operation.result](../../../../openjiuwen.core/sys_operation/result.md).

## Configuration Example

A reachable JiuwenBox service must be running before file, shell, or code operations can be executed. Applications normally select JiuwenBox through a `SysOperationCard` and the gateway rather than instantiating providers directly:

```python
from openjiuwen.core.sys_operation import OperationMode, SandboxGatewayConfig, SysOperationCard
from openjiuwen.core.sys_operation.config import (
    ContainerScope,
    PreDeployLauncherConfig,
    SandboxIsolationConfig,
)

card = SysOperationCard(
    id="jiuwenbox_sysop",
    mode=OperationMode.SANDBOX,
    gateway_config=SandboxGatewayConfig(
        isolation=SandboxIsolationConfig(
            container_scope=ContainerScope.CUSTOM,
            custom_id="my-sandbox",
        ),
        launcher_config=PreDeployLauncherConfig(
            base_url="http://127.0.0.1:8321",
            sandbox_type="jiuwenbox",
            idle_ttl_seconds=600,
        ),
        timeout_seconds=30,
    ),
)
```

If the JiuwenBox service uses Bearer authentication, set `JIUWENBOX_API_TOKEN`. Set `JIUWENBOX_SANDBOX_ID` to use an existing sandbox; otherwise, providers lazily create and share a sandbox by `base_url` and `isolation_key`.

`launcher_config.extra_params` accepts these JiuwenBox-specific options:

| Option | Type | Description |
|---|---|---|
| `sandbox_id` | str | Selects an existing sandbox. The value is reread at runtime so callers can update it. |
| `policy` | dict | Security policy sent when creating or recreating a sandbox. |
| `policy_mode` | str | Policy mode used when creating or recreating a sandbox. |
| `idle_check_interval` | int | JiuwenBox server idle-check interval; `idle_ttl_seconds` supplies the idle timeout. |
| `excluded_commands` | List[str] | Uses `fnmatch` against shell commands. Only head-anchored patterns participate (patterns starting with `*` are ignored). Matches execute on the SDK host as-is, unless the command contains shell metacharacters (`|` `&` `;` `<` `>` `(` `)` backtick, `$(`, newline) — those stay in the sandbox and never fall back to local execution on sandbox failure, because as-is host execution would also run the payload outside the matched pattern (e.g. everything after `;` in `dws ; evil`). A fallback audit record is emitted on each rejection. |
| `excluded_commands_allow_metachar` | bool | Explicit opt-in that restores as-is host pre-routing for exclude-matched commands containing shell metacharacters. Default `false` (rejected). Enable only when the matched commands are trusted and no host-side hook renders them first. |
| `excluded_code` | List[str] | Uses `fnmatch` against the first line of code for local pre-routing. Independent of `excluded_commands`; unset by default (code pre-routing disabled). |
| `fallback_on_failure` | bool | Runs on the SDK host if the sandbox execution pipeline fails. Default: `False`. |
| `preserve_files_upload` | List[dict] | Files or directories re-uploaded after recreation. Each entry contains `host_path` and `sandbox_path`; directories may set `kind="directory"`. |
| `lifecycle_hook` | Callable[[str, dict], None] | Synchronous callback receiving an event name and a shallow copy of its context. |

> **Security warning:** `excluded_commands`, `excluded_code` and `fallback_on_failure=True` execute commands or code on the SDK host and therefore bypass sandbox isolation. Pre-routed commands run **as-is** — patterns must be head-anchored and must never match untrusted input. Enable them only in controlled environments where this behavior is explicitly acceptable.

When a missing sandbox produces the recognized HTTP 404 response, the provider automatically recreates it and retries. `JIUWENBOX_SANDBOX_RECREATE_RETRIES` controls the number of recreation retries. The default is `3`; set it to `0` to disable retries.

## function build_jiuwenbox_http_client

```python
build_jiuwenbox_http_client(
    base_url: str,
    timeout_seconds: float = 30.0,
    api_token: str | None = None,
) -> httpx.Client
```

Creates a synchronous `httpx.Client` for the JiuwenBox HTTP API. A trailing `/` is removed from `base_url`. A non-empty `api_token` adds Bearer authentication; when omitted, the function reads `JIUWENBOX_API_TOKEN`.

The caller must close the returned client or use it as a context manager.

## function build_jiuwenbox_shared_scope_key

```python
build_jiuwenbox_shared_scope_key(base_url: str, isolation_key: str) -> str
```

Builds the provider's in-process shared-cache key in the form `{base_url without trailing slash}|{isolation_key}`.

## function clear_jiuwenbox_shared_sandbox

```python
clear_jiuwenbox_shared_sandbox(base_url: str) -> list[str]
```

Clears the in-process sandbox-ID cache for `base_url` and returns the deduplicated IDs that were removed. It clears local cache entries only and does not delete remote sandboxes.

## async function force_recreate_jiuwenbox_sandbox

```python
async force_recreate_jiuwenbox_sandbox(
    base_url: str,
    *,
    shared_key: str | None = None,
    policy: dict | None = None,
    policy_mode: str | None = None,
    timeout_seconds: float = 30.0,
    preserve_files_upload: Any = None,
    extra_stale_sandbox_ids: Sequence[str] | None = None,
    lifecycle_hook: Callable[[str, dict], None] | None = None,
    reason: str = "sandbox_lost",
) -> str
```

Serializes with acquisition on the explicit provider scope, completes stale-sandbox deletion and ACL revocation, then creates and publishes the replacement. Failed cleanup blocks creation; failed creation does not restore an already deleted old sandbox.

**Parameters**:

- **base_url** (str): JiuwenBox service URL.
- **shared_key** (str, required): The provider's cache key, built with `build_jiuwenbox_shared_scope_key(base_url, isolation_key)`, or with only `base_url` for a provider without isolation. Missing, empty, or mismatched keys raise `ValueError` before remote mutation. Only this scope is rebuilt.
- **policy** (dict, optional): Security policy for the new sandbox.
- **policy_mode** (str, optional): Policy mode.
- **timeout_seconds** (float): HTTP timeout in seconds. Default: `30.0`.
- **preserve_files_upload** (Any, optional): Local files or directories to upload after creation.
- **extra_stale_sandbox_ids** (Sequence[str], optional): Additional stale sandbox IDs to delete before replacement creation.
- **lifecycle_hook** (Callable, optional): Synchronous lifecycle callback. Recreation emits `before_recreate` and `after_recreate`.
- **reason** (str): Recreation reason included in callback context. Default: `"sandbox_lost"`.

**Returns**: The new sandbox ID.

Cancelling the caller does not hide an already-started remote recreation: its task finishes publication/cleanup in the background and remains visible to bulk deletion until completion.

## async function delete_jiuwenbox_sandbox

```python
async delete_jiuwenbox_sandbox(
    *,
    sandbox_id: str | None = None,
    shared_key: str | None = None,
    delete_all: bool = False,
    reason: str = "teardown",
    timeout_seconds: float = 30.0,
    raise_on_error: bool = False,
) -> list[str]
```

Deletes remote sandboxes associated with the in-process cache. An explicit `sandbox_id` selects that ID within the supplied `shared_key`; otherwise the ID is resolved from the cache. With `delete_all=True`, it selects all process-wide cached and pending entries, removing each only after remote deletion succeeds.

Cached lifecycle callbacks receive `before_delete` and `after_delete`. A remote deletion failure is logged and processing continues; the return value contains only successfully deleted sandbox IDs. With `raise_on_error=True`, a `RuntimeError` preserves the original deletion failure as its cause.

Failed deletions retain the cache and callback as pending cleanup. Reuse and automatic recreation are blocked until explicit deletion retry succeeds. A successful `before_delete` is not repeated on retry; `after_delete` runs once after successful deletion. A failing after-hook does not restore a deleted entry.

Bulk cleanup gates new sandbox acquisitions, waits for initial creations and automatic recreations already in progress, then includes their returned IDs in deletion. This also applies to external services: strict success cannot precede cleanup of a sandbox whose creation request was already sent. A failed DELETE retains the returned ID as pending for retry. Gateway endpoints/providers and their derived launcher IDs are invalidated even when deletion fails, so later session rebuilds resolve the current endpoint and policy rather than reviving an old provider. Other sandbox types are unaffected.

## class JiuwenBoxFSProvider

```python
class JiuwenBoxFSProvider(BaseFSProvider)
```

JiuwenBox file-system provider registered as `("jiuwenbox", "fs")`.

### Constructor

```python
JiuwenBoxFSProvider(
    endpoint: SandboxEndpoint,
    config: SandboxGatewayConfig | None = None,
)
```

- **endpoint**: Sandbox endpoint containing `base_url`, optional `sandbox_id`, and optional `isolation_key`.
- **config**: Gateway configuration used to read timeouts, launcher settings, and `extra_params`.

### File Methods

```python
async read_file(path: str, mode: str = "text", **kwargs) -> ReadFileResult
async write_file(path: str, content: str | bytes, mode: str = "text", **kwargs) -> WriteFileResult

async list_files(
    path: str,
    *,
    recursive: bool = False,
    max_depth: int | None = None,
    sort_by: str = "name",
    sort_descending: bool = False,
    file_types: list[str] | None = None,
    **kwargs,
) -> ListFilesResult

async list_directories(
    path: str,
    *,
    recursive: bool = False,
    max_depth: int | None = None,
    sort_by: str = "name",
    sort_descending: bool = False,
    **kwargs,
) -> ListDirsResult

async search_files(
    path: str,
    pattern: str,
    exclude_patterns: list[str] | None = None,
) -> SearchFilesResult
```

`read_file` supports `mode="text"` and `mode="bytes"`. Text mode accepts one of `head`, `tail`, or `line_range=(start, end)`; these selectors cannot be combined. Byte mode does not support line selection. `write_file` accepts `append`, `prepend_newline`, and `append_newline`.

List results can be sorted by `name`, `modified_time`, or `size`. `list_files` can also filter on the file type returned by JiuwenBox through `file_types`.

### Streaming and Transfer Methods

```python
async read_file_stream(
    path: str,
    *,
    mode: str = "text",
    head: int | None = None,
    tail: int | None = None,
    line_range: tuple[int, int] | None = None,
    encoding: str = "utf-8",
    chunk_size: int = 8192,
    **kwargs,
) -> AsyncIterator[ReadFileStreamResult]

async upload_file(
    local_path: str,
    target_path: str,
    *,
    overwrite: bool = False,
    create_parent_dirs: bool = True,
    preserve_permissions: bool = True,
    chunk_size: int = 0,
    **kwargs,
) -> UploadFileResult

async upload_file_stream(
    local_path: str,
    target_path: str,
    *,
    overwrite: bool = False,
    chunk_size: int = 1048576,
    **kwargs,
) -> AsyncIterator[UploadFileStreamResult]

async download_file(
    source_path: str,
    local_path: str,
    *,
    overwrite: bool = False,
    create_parent_dirs: bool = True,
    preserve_permissions: bool = True,
    chunk_size: int = 0,
    **kwargs,
) -> DownloadFileResult

async download_file_stream(
    source_path: str,
    local_path: str,
    *,
    overwrite: bool = False,
    chunk_size: int = 1048576,
    **kwargs,
) -> AsyncIterator[DownloadFileStreamResult]
```

Uploads read `local_path` from the SDK host, and downloads write to `local_path` on that host. The current upload, download, shell, and code “streaming” methods complete the remote operation before yielding stream result objects; they do not relay the JiuwenBox HTTP response in real time.

## class JiuwenBoxShellProvider

```python
class JiuwenBoxShellProvider(BaseShellProvider)
```

JiuwenBox shell provider registered as `("jiuwenbox", "shell")`.

### async execute_cmd

```python
async execute_cmd(
    command: str,
    cwd: str | None = None,
    timeout: int | None = 300,
    environment: dict[str, str] | None = None,
    **kwargs,
) -> ExecuteCmdResult
```

Runs the command through `bash -lc` inside the sandbox. Both `cwd="."` and an omitted `cwd` use the JiuwenBox default working directory. A non-positive `timeout` does not set an execution timeout on the remote request.

### async execute_cmd_stream

```python
async execute_cmd_stream(
    command: str,
    *,
    cwd: str | None = None,
    timeout: int | None = 300,
    environment: dict[str, str] | None = None,
    **kwargs,
) -> AsyncIterator[ExecuteCmdStreamResult]
```

After the command completes, yields stdout and stderr line chunks followed by a final chunk containing the exit code. This method waits for `execute_cmd` and does not provide real-time remote output.

## class JiuwenBoxCodeProvider

```python
class JiuwenBoxCodeProvider(BaseCodeProvider)
```

JiuwenBox code-execution provider registered as `("jiuwenbox", "code")`. It currently supports `language="python"` and `language="javascript"`, invoking `python3` and `node` inside the sandbox.

### async execute_code

```python
async execute_code(
    code: str,
    *,
    language: str = "python",
    timeout: int = 300,
    environment: dict[str, str] | None = None,
    cwd: str | None = None,
    options: dict[str, Any] | None = None,
    **kwargs,
) -> ExecuteCodeResult
```

Executes Python or JavaScript code. With `options={"force_file": True}`, it creates and runs a temporary script under `/tmp`; otherwise, it uses the interpreter's command-line argument. The current implementation always executes under `/tmp`, so `cwd` does not change the working directory.

### async execute_code_stream

```python
async execute_code_stream(
    code: str,
    *,
    language: str = "python",
    timeout: int = 300,
    environment: dict[str, str] | None = None,
    cwd: str | None = None,
    options: dict[str, Any] | None = None,
    **kwargs,
) -> AsyncIterator[ExecuteCodeStreamResult]
```

After execution completes, yields stdout and stderr line chunks followed by a final chunk containing the exit code. This method waits for `execute_code` and does not provide real-time remote output.

## Error Handling and Lifecycle

### Retiring an owned service

```python
async def retire_jiuwenbox_service(base_url: str) -> list[str]
```

Hosts may call this only after confirming that their owned service process has exited and its child processes have been torn down. Use the same event loop as the provider's in-flight deletion tasks and await completion before starting replacement sandboxes. A connection error, timeout, or changed URL alone does not prove service exit; unreachable external services retain strict DELETE/retry behavior.

Retirement also invalidates Gateway endpoint/provider caches and derived launcher IDs for the exact service URL. Other URLs remain cached. Reusing the same isolation key after a stop, including on the same port, resolves a fresh provider with the current configuration.

Retirement repeatedly joins in-flight deletes for that URL, including tasks registered while a previous join was awaiting. If concurrent teardown reaches an identity during local batch cleanup, retirement waits for that task and then applies stopped-service semantics instead of inheriting its transport failure or repeating hooks for an already completed identity. Retirement initiates no HTTP request to the stopped endpoint; requests already issued by other callers are allowed to finish. It clears shared IDs, creation locks/failures, hooks, and idle-timeout state for that URL only, returning the retired sandbox IDs. Hooks retain their strict failure semantics. For ordinary disable/restart cleanup, use `delete_jiuwenbox_sandbox(delete_all=True, raise_on_error=True)` to include cached and pending entries across all process-known historical URLs. Failed remote deletions remain pending for retry.

Bulk cleanup attempts every matching entry even if an earlier DELETE or lifecycle hook fails. Successful entries converge immediately; failed remote deletions retain their cache and pending state. Strict cleanup raises the first error after traversal, preserving its original cause, and still blocks replacement creation. Hook failures propagate after traversal regardless of `raise_on_error`.

Failed remote DELETEs are retried within the same deletion task: at most three attempts (the initial attempt plus two retries), with a one-second async wait between attempts. Each attempt uses the caller's `timeout_seconds`; total duration includes HTTP waits as well as the two retry delays. Cache ownership, hooks, and pending state remain intact throughout, blocking acquisition and replacement creation. Concurrent callers share this retry budget, and caller cancellation does not abandon started cleanup. Exhaustion reports the attempt count, last cause, and `replacement creation blocked` to strict callers; ordinary callers log the failure and return other successful IDs. The failed identity stays pending for another explicit delete/restart, rather than retrying indefinitely in the background. A successful `before_delete` is not repeated, `after_delete` runs once after remote success, and hook failures themselves are not automatically retried. Confirmed stopped-service retirement performs local convergence without initiating requests to the dead endpoint.

Provider methods generally convert file-system, shell, and code-execution exceptions into the corresponding error `*Result` rather than raising them directly. Automatic recreation occurs only for an HTTP 404 that can be identified specifically as “sandbox not found”; an ordinary missing-file or missing-directory 404 does not trigger recreation.

File-system, shell, and code providers with the same `base_url` and `isolation_key` share one sandbox. Lifecycle callbacks may receive these events:

- `before_create`, `after_create`
- `before_recreate`, `after_recreate`
- `before_delete`, `after_delete`

Callbacks run synchronously in the calling thread. Exceptions raised by a callback propagate to the caller.
