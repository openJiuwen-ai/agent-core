# Tool permissions (execution guard)

This document describes how **openjiuwen** enforces **allow / ask / deny** on tool calls and how a product integrates via **`ToolPermissionHost`**.

It complements:

- [Security Notes](./Security%20Notes.md) — transport, SSRF, custom components.
- [Security Guardrail](./Advanced%20Usage/Security%20Guardrail.md) — content-risk backends on LLM/tool I/O.

**Guardrail** is mainly **content safety**; **permissions** are **execution control** (whether a tool may run, confirm interrupts, YAML persistence).

---

## 1. Components

| Piece | Role |
|--------|------|
| **`SecurityRail`** | Default harness rail: safety-oriented prompts / scope hints. |
| **`PermissionInterruptRail`** | Runs on **`before_tool_call`** for **all tools**; `ask` uses the Confirm interrupt flow. |
| **`PermissionEngine`** | Holds `permissions` policy and evaluates decisions. |
| **`ToolPermissionHost`** | Injected by the app or CLI: YAML path, hot snapshot, ACP, persistence, workspace, optional channel gate and scene hook. |

Runnable example (repo root):

```bash
uv run python examples/permissions/permission_demo.py
```

Public API surface: `openjiuwen.harness.security`.

Native FileGuard extracts Shell paths per segment: `cd child && node a.js` checks the script's `exec` permission
under the changed directory. Bare script names, common interpreter options and Node file preload options are supported.
Redirects use their segment's directory. On Windows Bash/Sh, `/e/code/x` maps to `E:/code/x`; `auto` reuses
the executor's shell selection predicates, so cmd switches `/b`, `/s` and `/d` are not drive roots.
Bash/Sh expands unquoted `~`; unresolved variables are not literal directories. Only a single valid `cd` operand
advances cwd. Conditional branches and pipelines retain possible directories and can be more conservative than
execution. Extraction is bounded to 128 cwd candidates and 1024 segment/cwd checks, shared across literal Bash/Sh
`-c` recursion (maximum depth 4); a child shell does not change its parent's cwd. Literal CMD `/c` and
PowerShell `-Command` wrappers are also analyzed recursively with the child's dialect and a separate cwd.
For example, `cmd /c "cd child && type inside.txt" && cat ./outside.txt` checks `outside.txt` relative to
the parent directory. Both basic path extraction and extraction of scripts/redirections preserve this boundary.
Limits raise a tagged framework
error that `check_permission()` converts to DENY with rule `file_guard:analysis_limit`. Operands following unknown
options are conservatively checked as possible scripts. Dynamic inline code, module resolution and file access
inside scripts still require appropriate runtime protection.

---

## 2. Enabling on DeepAgent

1. Pass a **`permissions`** dict with **`enabled: true`** into **`create_deep_agent(..., permissions=..., permission_host=...)`** (host recommended in production).
2. **`DeepAgent._queue_pending_rails`** calls **`build_permission_interrupt_rail`**, which returns **`None`** unless `permissions.get("enabled")` is true.

Minimal example (evaluated by `tiered_policy.evaluate_tiered_policy`; `schema` is optional documentation):

```python
permissions = {
    "enabled": True,
    "schema": "tiered_policy",
    "permission_mode": "normal",
    "tools": {"read_file": "ask", "write_file": "deny"},
    "defaults": {"*": "allow"},
    "rules": [],
    "approval_overrides": [],
}
```

The engine no longer supports a separate legacy “pattern-only” path; express policy with `tools`, `defaults`, `rules`, and `approval_overrides`.

ASK/DENY command globs (`*` and `?`) inspect the complete command text, including
arrays, parentheses, pipelines and semicolons, even with unknown-structure checking
disabled. This does not evaluate variables or dynamic code. ALLOW rules and approval
overrides retain their bounded wildcard matching; remembered command scopes are
unchanged. Regex and literal patterns retain their existing semantics.
Subcommand receipts require one fully parsed literal child. Opaque arrays or
expressions can still use exact whole-command approval. `permission.rail.resolve/result`
correlate decisions by session and tool-call ID; `permission.shell_grant.match` records
the receipt ID and command hash. Composed ASK/DENY rules missing `layer` produce a
`permission.composition.unlayered_restrictions` warning without assigning a source
or changing source priority.

Command DENY/ASK rules also inspect literal argv views: full executable path,
basename, and (on Windows) the name without `.exe`. Windows executable casing is
normalized without changing argument casing. Shell quote decoding is limited to
one statically verifiable invocation; dynamic commands remain subject to runtime
checks. Hosts can bind authenticated native words with `bind_native_command`, so
native arguments are never parsed again as shell syntax. Values are independently
quoted, and flags, empty values, boundaries and order are retained. An exact rule
`git version` does not match `git --version` or `git version extra`; use an explicit
regex/wildcard rule when those variants should also be restricted.

A host may set `permissions.shell_guard.cross_tool_restrictions: true` in its
effective runtime policy. DENY/ASK rules targeting only shell tools then apply to
every shell tool in `permissions.categories.shell` (or the SDK defaults). This is
appropriate for a product-wide command-security editor whose older saved rules
list only Bash and legacy command tools. Ordinary hosts retain explicit per-tool
scope by default. Tool baselines, ALLOW rules and remembered approvals keep their
existing scope and matching behavior; these restriction views never grant access.

Package command rules ask before recursive, forced root deletion with `rm`
(including `/`, quoted roots, Windows drive roots and bare drive letters),
PowerShell `Remove-Item` and its deletion aliases, and CMD `rd`/`rmdir`/`del`/`erase /s`.
This includes PowerShell parameter prefixes such as `-Rec`/`-Fo`, attached
CMD switches such as `rd/s/q`, literal dot roots (`/./`, `C:/.`), and Windows
extended/device prefixes (`\\?\C:\`, `\\.\C:\`).
Root-content wildcards such as `/*`, `C:\*`, and `C:\*.*` are also covered. Ordinary
file or directory deletion is left to the host's product rules. These are
command-text checks; they do not resolve variables or inspect script bodies.
Hosts must keep permission checks and package command rules enabled for this
protection to apply. Existing explicit approval grants retain their semantics.

---

## 3. `ToolPermissionHost` (summary)

See **`openjiuwen.harness.security.host.ToolPermissionHost`**.

| Field | Purpose |
|--------|---------|
| **`get_permissions_snapshot`** | Returns a dict shaped like the **`permissions`** section; rail may **`update_config`** before each check. |
| **`permissions_snapshot_required`** | Optional bool or callable, default False. When enabled, a missing/failed snapshot rejects the check instead of using stale static policy. |
| **`request_permission_confirmation`** | Async **ASK** confirmation hook: returns **`PermissionConfirmResponse`**, the literal **`"interrupt"`** (fall back to built-in Confirm), or **`None`** (failure). “Always allow” is **`approved: true` with `auto_confirm: true`** (merge `permissions`, update memory, then persist). Products may implement ACP; see **`RequestPermissionConfirmationHook`**. |
| **`persist_allow_rule`** | ``(permissions: dict, *, approval_grants: list[dict]) -> bool``: called once after the rail merges and `update_config`; persist only the supplied approval batch; return `False` to roll back memory. If unset, YAML write uses **`write_permissions_section_to_agent_config_yaml`**. |
| **`resolve_workspace_dir`** | Workspace root for path checks. |
| **`permission_yaml_path`** | Agent **config YAML** path; **`persist_*`** writes the **`permissions:`** subtree. File may not exist yet if the **parent directory** exists; first write can bootstrap from the global engine config. |
| **`tool_permission_checks_active`** | `Callable[[], bool]`. If it returns **False**, tool permission checks are **skipped** (allow). If **unset**, checks always run. The host decides what “active” means (e.g. product-specific entry routing). |
| **`permission_scene_hook`** | Optional async hook before tiered evaluation; product-specific (e.g. digital-avatar flows in a host repo). |

---

## 4. What is “read”?

1. **In-memory `permissions`** passed at **`create_deep_agent`** (caller may load YAML first).
2. Optional **`get_permissions_snapshot()`** to refresh from disk or config service before a tool call.
3. **`PermissionEngine.config`** — authoritative for evaluation after updates.

There is **no** framework-fixed filename; the host chooses paths via **`permission_yaml_path`** and snapshots.

---

## 5. What is “written”?

Persistence targets the full **`permissions`** policy dict after merges and in-memory **`update_config`**. **Exactly one** sink is used:

- **`ToolPermissionHost.persist_allow_rule` is set**: after “always allow” merges succeed, the rail calls **only** this hook with the full merged **`permissions`** dict (host writes DB, remote config, etc.). The built-in **`write_permissions_section_to_agent_config_yaml`** is **not** invoked. If the hook returns **`False`**, the rail **rolls back** `PermissionEngine.config` in memory.
- **Hook unset**: the rail uses **`write_permissions_section_to_agent_config_yaml`** to write the **`permissions:`** subtree into the **root agent YAML**.

For the built-in YAML writer, **`_resolve_agent_config_yaml_path`** uses **only** the explicit **`config_yaml_path`** argument (typically **`ToolPermissionHost.permission_yaml_path`** passed by the rail). If missing, persistence cannot locate a file. Environment variables such as **`OPENJIUWEN_AGENT_CONFIG`** are **not** used for this resolution.

Permission interrupt metadata includes `authorization_scopes`: `exact` plus the applicable `parent` (files), `domain` (URLs), or `subcommands` (reliably parsed shell calls, including single commands). When confirmation fields are omitted, the server selects the applicable broader scope, falling back to `exact`; client changes are not required. Explicit `exact`, or `authorization_mode: allow` alone, retains exact authorization. A scope-only reply infers the matching mode. Split shell approval creates `shell_subcommand` records, binding each literal child to the original invocation directory, tool and interpreter. Both children of `cd repo && git status` retain that initial directory. Approved children can be reused independently or in new combinations and cover Shell ASK on the combined text; DENY, structural checks and other guards remain effective.

When a remembered `subcommands` approval contains one actual command, the rail also includes an `exact_operation` record for that complete invocation. For example, remembering `cat ./secret.txt` preserves combination reuse while also satisfying FileGuard ASK on the identical command. The exact record remains bound to the command, invocation directory, tool and interpreter; it does not cover changed calls or newly composed commands. Multiple commands (including repeated identical children) do not receive this extra whole-command record. No broad session auto-confirm shortcut is written for `subcommands`; allow-once still saves no grant, and DENY still wins over either record type. Existing exact grants are not converted.

All persistence hooks receive `approval_grants: list[dict]` and are called once per remembered approval. This applies to exact/file/URL grants as well as shell batches; a single-object grant is a one-element list. Save only this delta, without promoting unrelated snapshot/session grants. There is no singular delta parameter or per-record callback fallback. Session approvals use `persist_session_allow_rule` with the same batch and the session ID; an exception or `False` return rolls back in-memory configuration. Hosts implementing these hooks must accept the list keyword.

Shell grant splitting validates source spans before slicing UTF-8 bytes. Invalid spans or decoding failures return no reusable children, so a non-ASCII command on the conservative parser fallback receives ordinary exact-command confirmation instead of crashing or producing partial grants.

---

## 6. Composed source snapshots

Hosts can supply a native `permissions.composition` snapshot instead of letting
the engine inject package rules. Core supports schema versions 1 and 2;
`COMPOSITION_SCHEMA_VERSION` remains `1` for older hosts, while
`SUPPORTED_COMPOSITION_SCHEMA_VERSIONS` declares `(1, 2)`.
The legacy `DEFAULT_SOURCE_ORDER` remains `user, cloud, builtin`.

Version 2 also accepts `user_group`, `cloud_group` and `builtin_group` layers.
`DEFAULT_LAYER_ORDER` pairs each owner with its group layer. The host selects
enabled layers and provides `source_order` in priority order. A group layer
requires its owner in that list. Core does not store or manage groups: the host
expands them into native paths, commands, tool values and URLs before ingestion.
Within each native policy module, any matching enabled deny wins; otherwise
the existing source priority and matching rules apply. Cross-module strict
merging and remembered approval behavior remain unchanged.

```yaml
composition:
  schema_version: 2
  revision: sec-example
  source_order: [user, user_group, cloud, cloud_group, builtin, builtin_group]
  workspace_layer: user_group
file_guard:
  enabled: true
  defaults: {read: ask, write: ask, exec: deny}
  workspace: {read: allow, write: allow}
```

`workspace_layer` is v2 host metadata and accepts `user` or `user_group`.
Its default is `user`; a workspace rule contributes only when that layer is
enabled. The actual path comes from the engine's `workspace_root`, so separate
engines can bind the same snapshot to different roots. A missing root contributes
no workspace rule. Version 2 uses only explicitly configured workspace axes
(read deny still denies all axes); the example does not grant exec. Version 1
keeps its historical implicit ask for omitted workspace axes. This metadata does
not itself connect a product session to its root or allow Shell deletion.

On a v2 rail refresh, `resolve_workspace_dir` is evaluated again and may return
`None` to revoke a previously bound root. `PermissionEngine.update_workspace_root`
is also available to hosts managing the engine directly. The host must return
its locked project root rather than the changing execution directory.

V2 resolves relative operands against Core's actual execution CWD and a Shell
call's explicit workdir. CWD supplies no workspace authorization. When the root
is unavailable, FileGuard still checks static paths and defaults using execution
CWD; it does not grant CWD as an implicit workspace. V1 retains its previous
extraction and missing-root behavior.

### 6.1 Finite workspace file deletion

V2 hosts may publish backend-derived `workspace_delete_defaults` and
`tool_layers` metadata in composition. This metadata records controlled product
ASK contributions; it is not an input to ordinary rule or group editing APIs.
An ordinary rule ID, including a copied product ID, establishes no such identity.
Hosts must revoke the identity on explicit edits, including same-value edits.
Unknown legacy ASK values remain ASK until explicit backend migration.

The rail verifies the actual manager-owned `BashTool`/`PowerShellTool` instance
and its native local `SysOperation` before supplying a `LocalDeleteExecution`
to the engine. A tool name or model-provided `shell_type` alone is insufficient.
Hosts that wrap tools or own a bound command adapter can provide
`ToolPermissionHost.resolve_shell_execution(ctx, tool_call, args)`. It returns
`LocalDeleteExecution` or None, synchronously or asynchronously. A configured
hook replaces native inference; failure, None or an untyped result never falls
back to a less-specific executor. The rail reads the permission snapshot before
dialect binding and executor verification, then restores that call's configuration
and workspace root after asynchronous verification. It does not reuse another
session's refresh. Swarm uses this for its fixed-shell wrappers and its owned
local `mcp_exec_command`; external MCP names establish no executor identity.

`ToolPermissionHost.resolve_shell_type(ctx, tool_call, args)` accepts a synchronous
or asynchronous resolver for Shell calls. It returns `bash`, `sh`, `cmd` or
`powershell` (case-insensitive, with surrounding whitespace ignored), or `None`
for native inference. Successful binding updates both checked and executed
arguments, even when checks are disabled. Resolver errors or invalid dialects
reject while checks are enabled; otherwise the original arguments continue to
the engine, preserving its disabled-check contract. Native inference uses
`BashTool.resolve_shell_type(inputs)`: JiuwenBox `auto` resolves to Bash, while
local mode returns `None` to preserve local selection.
Currently the finite subset is `rm -- <literal files>` on native POSIX shells,
or `Remove-Item -LiteralPath <one literal file>` on Windows PowerShell. Remote
providers, MCP terminals, Windows POSIX path translation, recursive deletion,
globs, expressions, scripts, and compound commands retain ordinary checks.

Every target must be strictly below the bound workspace, with an active explicit
workspace write-allow grant. Existing directories, symlinks, NT reparse points,
provider/device paths, and uncertain boundaries do not qualify. The complete
recognized targets are also checked by normal FileGuard rules, including bare
filenames. Missing literal targets may be recognized; this is not an existence
condition in the policy language. Path observations are not an atomic sandbox.

Only controlled default ASK contributions are removed from the per-operation
policy input. Normal source ordering, explicit ASK/DENY, immutable control roots,
network/host evaluation and deletion thresholds still apply. Batch counting uses
the verified execution cwd. The rail also binds this cwd into the actual finite
ToolCall's workdir, so a parallel cwd change cannot move the checked operation.
This is neither a global Shell allow nor a remembered
approval, and it never rewrites a final ASK to ALLOW. Disabling the workspace or
its source removes this contribution on refresh. V1 has no such exception.

### 6.2 Host outbound redirects and opaque readers

Network patterns may specify a host and port, such as `127.0.0.1:8080`, `[::1]:8080`,
or `*.internal.example:443`. Both must match; IPv6 addresses compare by value.
Bare host/IP patterns still cover all ports, and scheme-qualified URL patterns retain
their prefix/glob behavior. HTTP/HTTPS URLs without explicit ports use 80/443;
scheme-less connection endpoints must include their port.

Host applications publish `permissions.net_guard` through the outbound policy registry.
While host enforcement is active, built-in HTTP clients check every redirect target before
connecting. Web fetch reports an `OutboundBlockedError` as `[PERMISSION_DENIED]`, retaining
the `outbound blocked` reason and matched rule instead of treating it as a transport failure.

The async fetch tool does not retry HTTP 401/403/429 through `r.jina.ai` while host enforcement
is active. The shared exit also rejects direct or redirected reader wrappers, including
canonical hostname variants, even if the outer reader domain has an allow rule. Remote
reader redirects cannot be checked locally; validating only the embedded URL cannot secure
the subsequent chain. Ordinary allowed redirects retain their existing behavior.

Reader fallback remains available in `unset`, `disabled` and `not_enforced` modes. Its WARNING
records source/reader hostnames and status, without full query URLs. A policy-build error
remains fail-closed. This is host-process HTTP enforcement, not an OS-level sandbox guarantee.

Hosts can import `check_reader_url` and `reader_fallback_allowed` from
`openjiuwen.harness.security.outbound`; delegate to these helpers rather than copying hostname
normalization or policy-state checks. Core maintains the immutable `OPAQUE_READER_HOSTS`
registry in `outbound/policy.py`. Review and add future opaque reader domains there; the
registry is code-owned, not a user-configurable permission exemption. Paid search at
`deepsearch.jina.ai` is a separate service and is not in this registry.

### 6.3 Inclusive URL-length boundary and diagnostics

`MAX_URL_CHARS = 8192` is inclusive: the host exit rejects only `len(url) > 8192`.
The measurement is the complete Python string passed to the check, including scheme,
path and query, not its UTF-8 byte count or a serialized HTTP request-line length.
For enforced non-loopback MCP endpoints, configuration validation and SSE connection
validation check the saved `server_path`; the existing loopback exemption is separate.

A length rejection retains `host_exit:url_size` and includes `url_length=<actual>` and
`limit=8192` in its reason. Configuration skip logs and SSE failure logs identify the
server name and measured length. When testing several boundary legs in one process,
correlate the server name, length and request interval; finding the rule name anywhere
in a shared log window does not establish that the current leg was rejected.

Regression tests cover 8191/8192/8193/9000 and run the installed SSE SDK with a mocked
HTTP transport: 8192 reaches the transport unchanged, while 8193 and 9000 do not send.
A transport receiving a request may still reject the SSE/MCP handshake; that is not a
URL-size denial. These tests do not establish the cause of a separate full-suite log.

## 7. Source index

### Permission provenance and operation observation

`PermissionResult.matches` is a tuple of `PermissionMatch` records: category, target,
permission, rule ID, source, optional operation and `is_default`. These records describe
actual matcher results; they do not replace `PermissionResult.permission`. A default
ALLOW must not be reported as a user-authored rule. A source is present only when the
effective composed policy identifies it. Each public evaluation isolates its trace with
ContextVars, including concurrent tools.

`PermissionEvaluationRequest.engine` exposes the same effective engine to the trusted
host observer. `engine.inspect_tool_resources(name, arguments)` returns concrete structured
API targets and their match records for reporting. Its overall permission is deliberately
UNDETERMINED: the host must still enforce the original whole-tool decision. CLI targets
are empty; this reporting API does not parse shell text or grant permission to run it.

Hosts can bind `bind_operation_observer(async_callback)` from
`core.sys_operation.local.operation_observer` around an actual tool invocation. The
callback receives an operation name and arguments, returns a boolean, and completes
before SDK local file I/O or HTTP dispatch. File authorization runs before file locks and
destination directory creation. Returning false fails that operation without repeating
the tool. Reporting traffic from inside the observer is protected against reentry.

Synchronous HTTP tools should run via `asyncio.to_thread`. `before_operation_sync` carries
the callback to the owning loop; it refuses to block that same loop. Hosts own cloud I/O,
prompting, cancellation, process injection, reporting queues and protocol serialization.
Without a bound observer, existing SDK I/O behavior remains unchanged.

The prototype retains package allow entries for `localhost` and `127.0.0.1` when NetGuard and package rules
are enabled. Explicit host/URL ASK or DENY rules can tighten them; no additional IPv6 or loopback-range
allow is added. The metadata hosts `169.254.169.254` and `metadata.google.internal` remain denied.
PEM protection uses the `**/*key*.pem` / `**/*private*.pem` name patterns and existing credential directories.
Other PEM files follow ordinary FileGuard policy, including explicit DENY. These are path rules, not PEM
content inspection; a private key with an unrelated filename is not automatically identified.

Git hooks, Git configuration and repository redirection metadata have an independent
once/exact ASK floor for write, execute and delete operations. It remains active in
full-access mode and cannot be bypassed by scene approvals or remembered grants. Reads and
inactive `*.sample` writes keep their ordinary behavior. Approval metadata exposes only the
exact scope and the `approve`/`reject` options. Shell history files (`.bash_history`,
`.zsh_history`, `.python_history` and `ConsoleHost_history.txt`) require approval through both
native resource checks and tool argument checks.

Runtime hosts normalize approval-card `access` to `read` and `delete` to `write`, without overriding DENY.
SDK and host persistence share `operation_grants.merge_operation_grants`: update existing IDs in place,
append new IDs in batch order, and keep repeated saves stable. After a successful save, the SDK refreshes
the host snapshot before recording the runtime approval; later policy changes still invalidate it.
For native children of PowerShell calls, local Bash-AST command checks omit PowerShell's leading `&`;
host/cloud requests retain the literal PowerShell invocation. Actual process argv and original shell scripts
are unchanged. Quoting tests alone are insufficient: test the resulting ALLOW/ASK/DENY decisions as well.

| Path | Notes |
|------|--------|
| `openjiuwen/harness/security/core.py` | `PermissionEngine` |
| `openjiuwen/harness/security/host.py` | `ToolPermissionHost` |
| `openjiuwen/harness/security/factory.py` | `build_permission_interrupt_rail` |
| `openjiuwen/harness/rails/security/tool_security_rail.py` | `PermissionInterruptRail` |
| `openjiuwen/harness/security/patterns.py` | Matching + YAML **`persist_*`** |
| `openjiuwen/harness/deep_agent.py` | Queues permission rail when enabled |
| `examples/permissions/permission_demo.py` | Demo script |
