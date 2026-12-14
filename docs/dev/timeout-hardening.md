# Tool and round timeout hardening

Updated 2026-12-14.

Native `bash`, `powershell` and `code` cards interpret the bare `timeout` argument as
seconds, matching their execution schema. Explicit `timeout_ms`/`timeoutMs`
retain millisecond precedence. Unknown tools retain the historical bare-value
heuristic. Positive finite card-level budgets remain authoritative, including
budgets above the default fallback limit. Invalid boolean and non-finite values
cannot silently exempt a call from its default outer protection.

The default tool budget, fallback limit, settle grace, model frame limits and
round cancellation grace are unchanged. Large bare native-shell arguments can
therefore wait longer than under the previous erroneous millisecond conversion.
Hosts with their own tool watchdog must continue to enforce their own policy.

Model.stream already distinguishes request timeouts from frame deadlines in the
baseline. Cleanup exceptions after a frame deadline now leave the original model
timeout intact. An internally cancelled close preserves the frame timeout. External task cancellation still propagates. This change does not
add a new cleanup timer or force-terminate an uncooperative stream.

TaskLoopEventHandler only cancels a round as completion_timeout when its own
AnyIO scope requested cancellation. Current scheduling only sets a result or cancels the future. As a defensive guard,
a TimeoutError injected into the round future
is propagated, including when observer timeout is disabled. The existing 1.5s
scheduler cancellation observation remains unchanged.

Regression tests live in test_ability_call_timeout.py,
test_model_stream_timeout.py and test_task_loop_timeout_origin.py. Red cases were
run before the corresponding implementation. These changes require no new host
API or protocol fields and do not depend on the accompanying Swarm patch.
