# ReActAgent Tool-Call Numeric Evidence Verification Example

This self-contained example demonstrates host-side verification of structured numeric claims against **individual tool invocations** using openJiuwen's `AgentRail` lifecycle hooks (`before_invoke`, `before_tool_call`, `after_tool_call`, `on_tool_exception`, `after_invoke`).

## Why Verify Per Invocation ID?

When an agent calls the same tool multiple times in a single run, grouping observations by tool name or scanning concatenated tool outputs can hide mis-citations:

| Call ID | Tool Observation |
| --- | --- |
| `stock:1` | `Zone A has 13 items (availability 98.537%).` |
| `stock:2` | `Zone B has 3 items (availability 100%).` |

If the model claims `"Zone A has 3 items"` and cites `stock:1`:
- A substring search finds `"3"` inside `"13"`.
- A run-wide number scan finds `3` inside `stock:2`.

`ToolEvidenceRail` avoids both traps by keeping a host-owned per-run map keyed by `tool_call.id` (safe even when parallel tool calls complete out of order), verifying optional verbatim quotes against that exact invocation, preserving exact integers while allowing explicit `ROUND_HALF_UP` decimal rounding, and routing unsupported claims to human review (`needs_review=True`) without echoing raw tool observations.

## Host integration

Start each invocation in its own async task. Create parallel tool tasks after
`BEFORE_INVOKE` so they inherit that run's context. Every invocation starts
empty. Only successful results with unambiguous call IDs can support claims.
When `@rail` retries the same call, it keeps its original ID (explicit or
generated). Only the final successful result can support a claim. If all
attempts fail, the ID remains reserved but has no evidence. Two independent
calls sharing an ID invalidate it for the run, even if the first has already
finished. Generated IDs skip previously assigned IDs.

While a run is active, call `rail.verify_claims(claims)` in that context.
For delayed review, keep a read-only snapshot in the host after all tools have
finished. The demo uses this sequence:

```python
snapshot = evidence_rail.snapshot()
await invoke_ctx.fire(AgentCallbackEvent.AFTER_INVOKE)
report = evidence_rail.verify_claims(claims, snapshot=snapshot)
```

Pair the snapshot with its own run's claims. It contains raw observations, so
keep it private and release it after verification. Only IDs and counts go into
`ctx.extra`. Outside an active run, checking without a snapshot produces
`unknown_source` for well-formed claims. A late tool callback cannot add a
source to a closed invocation.

A malformed entry receives `invalid_claim` and keeps its original index.
Other entries are still checked. An empty list returns `needs_review=True`
with no checks. The host must supply a sequence and an observation mapping.

## Run Offline (No API Keys Required)

From the repository root:

```bash
python examples/react_agent/evidence_verification/demo.py
```

## Run Unit Tests

```bash
pytest tests/unit_tests/core/single_agent/test_evidence_verification_example.py -v
```

## Limitations

Numeric evidence must appear as whole tokens. Quoting `3` from `13`, `-3`
or `3%` cannot support a count of three. Digits inside ASCII identifiers
such as `rack3` are excluded. Write a space between a number and an ASCII
unit, for example `8 kW`. A quote must support its numbers at one occurrence.

Matching a source ID, quote, and number only proves that the cited number appeared in that tool invocation's output. It does **not** prove semantic correctness, entity/field binding, negation handling, or physical units (beyond `%`). Treat `needs_review=False` as a baseline grounding filter rather than a substitute for domain review.
