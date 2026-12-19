---
name: verification-loop
description: Select the applicable implementation pipeline or scoped verification for M/D/F/S/B/P governance and related skill maintenance.
disable-model-invocation: true
---

# Verification Loop

For implementation work, select the applicable pipeline below subject to repository/local execution restrictions. M/D/F/S/B/P document governance and maintenance of related skills, templates or rules use the scoped section first.

## Document Governance and Skill Maintenance

For M/D/F/S/B/P governance and related skill maintenance, this section takes precedence over the generic six-phase pipeline and example report below:

- For actual document assets, verify the changed naming, original time precision, stable IDs, metadata associations/backlinks, type, lifecycle, references and indexes under their current rules. Select the applicable existing document checks and document tests.
- A skill, template or workflow/rule file itself is not an M/D/F/S/B/P asset. Its maintenance does not automatically create assets, assign IDs or trigger asset migration, original-text archival or write synchronization. Preserve source evidence when explicitly requested; do not infer a new mandatory archival process from this example.
- Text-only maintenance checks the actual instructions, links and applicable examples. Changes to a document validator or document test need the authorized, relevant behavior regressions. Do not run product-wide tests, collect product-wide coverage, install tools or apply the generic build/lint/security pipeline solely for this document scope. Existing execution restrictions still apply.
- If the same task changes product behavior, verify that separate scope using its applicable rules. Do not treat documentation checks as product verification.
- Report the actual candidate, checks, results, evidence and limitations. Investigate a failed document check and fix within the authorized scope before claiming it passed; record unresolved or unavailable checks without copying the example PASS values below. Verification does not authorize commits, pushes or extra changes.

Source excerpts are retained in the [C9 boundary record](../../../.agents/agent-docs/history/document-governance/source-c9-document-governance-boundaries.md#verification-loop).

## When to Run

- Before every commit (or `git push`)
- After any significant change spanning multiple modules
- After dependency changes (`pyproject.toml`, `requirements*.txt`)
- Before marking a PR as ready for review

## 6-Phase Verification

Run each phase in order. Stop immediately on failure.

### Phase 1 — Build Check

Verify all modules compile without syntax errors:

```bash
python -m py_compile openjiuwen/
```

### Phase 2 — Type Check

```bash
make type-check
```

Address all `error:` messages. `warning:` messages are acceptable but
should be reduced over time.

### Phase 3 — Lint

```bash
make check
```

Fix Ruff violations. If a rule is a false positive, add a per-line
suppression comment, not a blanket disable in the config.

### Phase 4 — Tests + Coverage

```bash
make test
```

If any test fails, fix the test or the implementation before proceeding.
For `@pytest.mark.slow` tests, run selectively:

```bash
pytest -m "not slow"
```

Verify coverage stays above 80% for all modules under `openjiuwen/core/`
and `openjiuwen/harness/`. If coverage dropped, add tests for the
missing paths.

### Phase 5 — Security Scan

```bash
bandit -r openjiuwen/ -ll
```

Address all HIGH and CRITICAL findings. SECURITY-level findings require
a code change, not a suppression. Only suppress with a documented reason.

### Phase 6 — Diff Review

```bash
git diff --stat
git diff openjiuwen/
```

Review every changed line. Check for:
- No unintended changes (stale debug code, accidental formatting changes)
- All new public APIs have corresponding tests
- Commit message accurately describes the change

## Structured Verification Report

After running the full loop, report the result:

```
Verification Report
==================
Build:     PASS
TypeCheck: PASS (2 warnings)
Lint:      PASS (0 errors)
Tests:     PASS (142 passed, 3 skipped)
Coverage:  PASS (84.3% overall)
Security:  PASS (0 HIGH/CRITICAL)
Diff:      3 files changed, +47 -12
Status:    READY
```

## Continuous Mode (CI)

In CI pipelines, run the full loop without stopping on the first failure.
Collect all failures and report them together:

```bash
# CI mode: run all phases, report all failures at the end
set +e
make type-check 2>&1 | tee /tmp/typecheck.log
make check      2>&1 | tee /tmp/lint.log
make test       2>&1 | tee /tmp/test.log
bandit -r openjiuwen/ -ll 2>&1 | tee /tmp/bandit.log
set -e

# Report consolidated results
```

## Partial Verification

For small, isolated changes, you may skip phases 1-2 if they are clearly
unaffected. Use judgment:

| Change type | Can skip phase 1-2? |
|-------------|---------------------|
| M/D/F/S/B/P or related skill docs | Use the scoped section above; other documentation follows its actual task/project rules |
| Test-only change | Yes (phases 3, 4, 6) |
| Source code change | No (all phases) |
| Dependency change | No (all phases, especially 5) |

When skipping phases, state which ones were skipped and why in the
verification report.
