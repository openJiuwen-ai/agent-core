---
title: F_02 Configured Paid Search
author: m056838700
author_note: 按 Git 最早可追溯的文档新增提交署名；不代表代码 owner
id: F_02_configured-paid-search
type: F
modules:
- openjiuwen/harness
files: []
designs: null
design_note: 历史设计关联待核实，不等同于没有关联设计
author_email: xiangxiaoneng@h-partners.com
path_date: '2026-09-09'
path_topic: configured-paid-search
path_date_note: 原稿 .agents/agent-docs/features/harness/F_02_configured-paid-search.md
  的原日期；固定 Git 来源见 migration_revision / migration_blob。
migration_previous_sources:
- migration_source: .agents/agent-docs/features/harness/F_02_configured-paid-search.md
  migration_revision: 179dfeabd77309d2638b378fadb207d22ece03ac
  migration_blob: ab9dab2f04377cf2dda3342e019e59e87185f66b
  migration_sha256: b7abe4ec02f013bcc8d18413575a662de6bc2be6bfde1a75e820e8c81a8f1c62
- migration_source: .agents/agent-docs/features/harness/F_02_configured-paid-search.md
  migration_revision: 2374bcfa3bd0fe608eeea38dfe1c965736b7231d
  migration_blob: ab9dab2f04377cf2dda3342e019e59e87185f66b
  migration_sha256: b7abe4ec02f013bcc8d18413575a662de6bc2be6bfde1a75e820e8c81a8f1c62
migration_source: .agents/agent-docs/features/harness/F_02_configured-paid-search.md
migration_revision: 145dcabde753bd53a2cfc0bb004e2265c40e5209
migration_blob: ab9dab2f04377cf2dda3342e019e59e87185f66b
migration_sha256: b7abe4ec02f013bcc8d18413575a662de6bc2be6bfde1a75e820e8c81a8f1c62
---

# F_02 Configured Paid Search

## Metadata

| Item | Value |
|---|---|
| Date | 2026-09-09 |
| Issue | #1252 |
| Scope | Paid-search metadata, dispatch, and same-ID tool reload |
| Spec | `S_05_tools-contract.md` |
| Tests | `tests/unit_tests/harness/tools/web/test_paid_search_configuration.py` |

## Background

The paid-search tool was gated by the presence of any API key, but its model-facing
description listed every provider. Explicit selections could therefore dispatch
to a provider guaranteed to fail because no key was configured.

## Decisions

- Derive bilingual descriptions and the provider enum from the same configured
  provider reader used by automatic dispatch. Whitespace-only keys are absent.
- Keep `auto` and explicit configured-provider selection. Preserve the existing
  fallback order and HTTP request implementations.
- Re-read configuration at invocation and before each fallback. A queued call
  naming a removed provider uses the current configured fallback list. An
  unavailable environment override does not replace that list.
- Reload paid-search cards with changed metadata even when their IDs are stable.
  Do not change the same-ID reload behavior of other tools.

## Rejected Alternatives

- Registration order alone cannot constrain provider choices inside one tool.
- Returning a missing-key error for an obsolete choice wastes another model turn.
- Hiding the provider parameter entirely would remove valid explicit selections.

## Validation

Offline tests cover each provider in both languages, request/response handling,
key rotation, missing and blank keys, stale choices, environment overrides,
mid-fallback removals, and same-ID reload without changing other tool behavior.

## Limits

Presence of a key does not prove validity, quota, or network availability.
Requests already in flight cannot be recalled when configuration changes.
Hosts must refresh registered cards when applying configuration updates.
