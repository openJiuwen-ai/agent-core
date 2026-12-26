from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.fetch.base import ContextFetchService
from openjiuwen.harness.personal_context.models import RawChangeItem


def _config(tmp_path: Path, *, interval: float = 0.01) -> PersonalContextConfig:
    return PersonalContextConfig.from_dict(
        {
            "collection_enabled": True,
            "agent_use_enabled": False,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [
                {
                    "service_id": "notes",
                    "provider": "local_files",
                    "enabled": True,
                    "interval_seconds": interval,
                    "time_range": {"mode": "all"},
                    "source": {"root_dir": str(tmp_path)},
                    "credentials": {},
                }
            ],
        }
    )


def _manual_config(
    tmp_path: Path,
    *,
    collection_enabled: bool = True,
    services: dict[str, bool] | None = None,
) -> PersonalContextConfig:
    service_states = services or {"notes": True}
    return PersonalContextConfig.from_dict(
        {
            "collection_enabled": collection_enabled,
            "agent_use_enabled": False,
            "strategy_profile": "rules",
            "model_client": None,
            "model_request": None,
            "fetch_services": [
                {
                    "service_id": service_id,
                    "provider": "local_files",
                    "enabled": service_enabled,
                    "interval_seconds": 3600.0,
                    "time_range": {"mode": "all"},
                    "source": {"root_dir": str(tmp_path / service_id)},
                    "credentials": {},
                }
                for service_id, service_enabled in service_states.items()
            ],
        }
    )


class _EmptyPreparedProvider(ContextFetchService):
    async def prepare_run(
        self,
        *,
        run_id: str,
        run_started_at: datetime,
        cursor: dict[str, object] | None,
        include_failed: bool = False,
    ) -> tuple[dict[str, object], ...]:
        del run_id, run_started_at, cursor, include_failed
        return ()


def _run_candidate(index: int) -> dict[str, object]:
    return {
        "stable_id": f"item-{index}",
        "revision_id": f"revision-{index}",
        "candidate_time": "2026-08-25T00:00:00Z",
        "resource_lane": "document",
        "locator": f"file:///notes/item-{index}",
    }


def _run_item(index: int) -> RawChangeItem:
    return RawChangeItem(
        logical_id=f"notes/item-{index}",
        revision_id=f"revision-{index}",
        operation="upsert",
        title=f"Item {index}",
        content=f"Body {index}",
        original_ref=f"file:///notes/item-{index}",
    )


def summarize_fetch_batches(batches):
    """Summarize per-file outcomes without assuming one round is one batch."""
    items, successes, skips, failures = [], [], [], []
    attempted = 0
    for batch in batches:
        outcomes = (*batch.success_offsets, *batch.skipped_offsets,
                    *(failure["offset"] for failure in batch.failures))
        assert sorted(outcomes) == list(range(batch.attempted_count))
        items.extend(batch.items)
        successes.extend(attempted + offset for offset in batch.success_offsets)
        skips.extend(attempted + offset for offset in batch.skipped_offsets)
        failures.extend({**failure, "offset": attempted + failure["offset"]} for failure in batch.failures)
        attempted += batch.attempted_count
    return SimpleNamespace(items=tuple(items), success_offsets=tuple(successes), skipped_offsets=tuple(skips),
                           failures=tuple(failures), attempted_count=attempted)
