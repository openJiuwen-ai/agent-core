---
description: Test location, style, async patterns, mocking, and running conventions for agent-core.
language: chinese
paths:
  - "tests/**/*.py"
alwaysApply: false
---

# Testing Rules

## Test Location

- Prefer targeted unit tests that mirror the source path.
  Example: `openjiuwen/harness/deep_agent.py` -> `tests/unit_tests/harness/test_deep_agent.py`
- `tests/unit_tests/`: fast deterministic coverage, used in CI.
- `tests/system_tests/`: higher-level E2E; may require real model/API credentials and are commonly skipped in CI.

## Choosing Test Patterns

| Pattern | When to Use | Characteristics |
|---------|-------------|----------------|
| **Unit test** | Isolated logic, no I/O, fast feedback | Mock all dependencies |
| **Integration test** | Component interaction, shared state | May use real storage, skip in CI |
| **System/E2E test** | Full workflow, end-to-end correctness | Requires credentials, skipped in CI |

**Decision rules**:
- If it touches the filesystem, network, or external service -> integration or system test
- If it tests a single class/function in isolation -> unit test
- If the harness subsystem changes -> ensure both unit and integration coverage
- Coverage gate: 80% minimum for `openjiuwen/core/` and `openjiuwen/harness/`

For pytest-specific conventions (markers, fixtures, async patterns), see
`python/testing.md` and `skills/python-testing`.

## Test Style

- This repo uses both `pytest` and `unittest.IsolatedAsyncioTestCase`.
- Use `pytest` fixtures for shared setup; use `IsolatedAsyncioTestCase` for async test classes.
- Test class naming: `Test<Feature>` or `Test<FeatureName>`.

## Credentials and Mocks

- Use mock defaults for credentials in tests, for example: `os.getenv(..., "mock-api-key")`.
- Never hard-code real API keys in test files.
- Mark tests that require real credentials with `@pytest.mark.skip(reason="requires real credentials")`.

## Async Tests

- Use `pytest-asyncio` with `loop_scope="function"` (set in `pyproject.toml`).
- Example async test class:

```python
import pytest
from unittest import IsolatedAsyncioTestCase

class TestMyFeature(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.fixture = await setup_fixture()

    async def test_it_works(self) -> None:
        result = await my_async_fn()
        self.assertEqual(result, expected)
```

## Assertions and Coverage

- Use descriptive assertion messages for non-obvious conditions.
- New public API changes require corresponding test updates.
- When behavior changes are user-visible, update `docs/` and `examples/` alongside tests.

## Running Tests

- Run all tests: `make test`
- Run targeted test: `make test TESTFLAGS="tests/unit_tests/harness/test_deep_agent.py"`
- `make check` runs linting; it does NOT run tests.

## 异步阻塞门禁

`openjiuwen/harness` 热路径新增同步阻塞调用会在测试阶段被拦截。`make test`
会执行 `test_repository_gate_passes`，等价于：

```bash
python scripts/check_async_blocking.py
```

规则：`async def` 内直接 `open` / `Path.read_text` / `Path.write_text` /
`gzip` / `requests` / `time.sleep` / `subprocess` 失败；放进 `asyncio.to_thread`
或普通 `def` 内通过。存量调用记录在 `config/async_blocking_baseline.json`，
刷新用 `python scripts/check_async_blocking.py --write-baseline`。

注意：门禁只做静态 AST 检查。`async def` 回调里调用一个同步辅助函数（该函数
内部再读文件）不会被识别，这类间接阻塞仍需在调用点用 `asyncio.to_thread`
包住，并用线程断言的单测兜住。
