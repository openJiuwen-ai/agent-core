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

Matching a source ID, quote, and number only proves that the cited number appeared in that tool invocation's output. It does **not** prove semantic correctness, entity/field binding, negation handling, or physical units (beyond `%`). Treat `needs_review=False` as a baseline grounding filter rather than a substitute for domain review.
