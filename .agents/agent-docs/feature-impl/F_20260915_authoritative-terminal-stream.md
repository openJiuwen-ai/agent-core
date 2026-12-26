---
title: F_04 Authoritative Terminal Stream
author: m056838700
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: F_04_authoritative-terminal-stream
type: F
modules:
- openjiuwen/harness
files: []
designs: null
design_note: 历史设计关联待核实，不等同于没有关联设计
author_email: xiangxiaoneng@h-partners.com
path_date: '2026-09-15'
path_topic: authoritative-terminal-stream
path_date_note: 原稿 .agents/agent-docs/features/harness/F_04_authoritative-terminal-stream.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/harness/F_04_authoritative-terminal-stream.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: 559f62a50a9bb8d2533dadf39c8fdf5ff7dd9caa
  migration_sha256: d23bed45d32825fc67f23010a2c866177f89e2f0ef6e3c35609e6b01adeb4567
- migration_source: .agents/agent-docs/features/harness/F_04_authoritative-terminal-stream.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: 559f62a50a9bb8d2533dadf39c8fdf5ff7dd9caa
  migration_sha256: d23bed45d32825fc67f23010a2c866177f89e2f0ef6e3c35609e6b01adeb4567
migration_source: .agents/agent-docs/features/harness/F_04_authoritative-terminal-stream.md
migration_revision: 145dcabde753bd53a2cfc0bb004e2265c40e5209
migration_blob: 559f62a50a9bb8d2533dadf39c8fdf5ff7dd9caa
migration_sha256: d23bed45d32825fc67f23010a2c866177f89e2f0ef6e3c35609e6b01adeb4567
---

# F_04 Authoritative Terminal Stream

## Metadata

| Item | Value |
| --- | --- |
| Date | 2026-09-15 |
| Scope | DeepAgent terminal delivery, ReAct result envelope, Browser Rail, TaskTool |
| Spec | S_02 DeepAgent architecture |
| Tests | test_deep_agent_terminal_stream.py and neighboring lifecycle/TaskTool suites |
| Refs | Local reproduction of a completed Bing weather read reported as missing authority |

## Background

DeepAgent forwarded the inner answer before AFTER_INVOKE ran. Both the outer
stream and TaskTool copied this payload. Adding authority later could not update
the result already delivered. An omitted session also left outer rails without
the state that the inner ReAct created. ReAct's answer emitter dropped extension
fields, and TaskTool raised on structured partial outcomes as if they were
unstructured exceptions.

## State and Decisions

No new manager, completion schema, model protocol or browser lifecycle is added.
The invocation keeps one pending terminal chunk and its existing result object.

- Restore a single-round session for an explicit conversation_id before outer
  BEFORE_INVOKE; share it with ReAct. Calls without both session and conversation_id
  retain their existing sessionless outer lifecycle and expert-role behavior.
  Do not reuse the parent session or change task-loop ownership.
- Continue streaming intermediate events immediately. Buffer answers, finalize
  through existing rails, save state, then emit the final result once.
- Preserve envelope metadata and honor replacement of InvokeInputs.result.
- Forward interrupt events without synthesizing success from provisional text.
- Preserve ReAct result extension fields and structured Browser error outcomes.
- Log Browser task_end after finalization so its result keys describe the result
  that is actually delivered. A missing payload is an internal transport error,
  not evidence of a website blocker.

## Rejected Alternatives

- TaskTool reading private DeepAgent attributes or checkpoints after streaming:
  this duplicates ownership and introduces timing-dependent recovery.
- Emitting an initial answer followed by a corrected answer: consumers could act
  on the first one or duplicate user output.
- Always accepting the model's natural-language completion claim: this hides
  genuine missing fields and blockers.
- Reintroducing the paused target/price/evidence heuristics in the same change:
  their independent effects need separate validation.

## Verification

Tests cover dict and OutputSchema envelopes, implicit/explicit sessions, rail
replacement of a result, state-save ordering, text-only fallback, multiple inner
answers, interrupts, cancellation and method-level aclose. A real
TaskTool -> DeepAgent -> ReAct stream -> BrowserRuntimeRail path uses mocked model
and browser I/O only, covering completed, partial, blocked, execution error and
max-iteration outputs. Unstructured errors still raise.

## Known Boundaries

- This fixes delivery, not evidence inference. Weather text returned as
  `{sel, text}` may still require evidence normalization; no unsupported
  completed status is fabricated to hide that separate issue.
- Instance-level aclose and producer cancellation were subsequently closed in
  F_05_browser-task-integrity, including public ReAct stream regression tests.
- Caller-owned sessions keep their existing persistence ownership. No Chrome,
  profile, cookie, MCP cold-start, locator, replan or timeout policy is changed.
- Packaged applications must include this SDK change; editing the source checkout
  does not patch an already-installed executable.
