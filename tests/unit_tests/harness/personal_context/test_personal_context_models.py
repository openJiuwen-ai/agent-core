from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from openjiuwen.harness.personal_context.models import FetchBatch, PersonalContextStatus, RawChangeItem


def _item(**overrides):
    value = {
        "logical_id": "source/item",
        "revision_id": "revision-1",
        "operation": "upsert",
        "title": "A title",
        "content": "body",
        "original_ref": "https://example.com/item",
        "metadata": {"source": "test"},
        "raw_snapshot": None,
    }
    value.update(overrides)
    return value


def test_raw_change_item_requires_content_and_rejects_delete_for_first_release():
    with pytest.raises(ValidationError):
        RawChangeItem(**_item(content=None))

    with pytest.raises(ValidationError):
        RawChangeItem(**_item(operation="delete", content="body"))


def test_raw_change_item_enforces_content_snapshot_and_metadata_boundaries():
    with pytest.raises(ValidationError):
        RawChangeItem(**_item(content="x" * 2_000_001))

    with pytest.raises(ValidationError):
        RawChangeItem(**_item(raw_snapshot=b"x" * (2 * 1024 * 1024 + 1)))

    with pytest.raises(ValidationError):
        RawChangeItem(**_item(metadata={"large": "x" * (64 * 1024)}))


def test_raw_change_item_metadata_is_json_serializable_and_copied():
    metadata = {"nested": {"value": 1}}
    item = RawChangeItem(**_item(metadata=metadata))
    metadata["nested"]["value"] = 2

    assert item.metadata["nested"]["value"] == 1
    json.dumps(item.model_dump(mode="json"))


def test_fetch_batch_enforces_size_pairing_and_cursor_json_boundary():
    item = RawChangeItem(**_item())
    batch = FetchBatch(batch_id="batch-1", items=[item], next_cursor={"offset": 1})

    assert isinstance(batch.items, tuple)
    with pytest.raises(ValidationError):
        FetchBatch(batch_id="batch-1", items=[item] * 21)
    with pytest.raises(ValidationError):
        FetchBatch(batch_id="batch-1", items=[item], materialized_source_path="candidate")
    with pytest.raises(ValidationError):
        FetchBatch(batch_id="../batch", items=[])
    with pytest.raises(ValidationError):
        FetchBatch(batch_id="a" * 129, items=[])

    bounded_batch = FetchBatch(batch_id="a" * 128, items=[])
    assert bounded_batch.batch_id == "a" * 128

    json.dumps(batch.model_dump(mode="json"))


def test_fetch_batch_requires_complete_disjoint_candidate_outcomes():
    item = RawChangeItem(**_item())
    batch = FetchBatch(
        batch_id="batch-1",
        items=[item],
        attempted_count=3,
        success_offsets=[0],
        skipped_offsets=[1],
        failures=[
            {
                "offset": 2,
                "item_ref": "notes/broken.pdf",
                "code": 154002,
                "message": "文件读取或解析失败",
            }
        ],
    )

    assert batch.attempted_count == 3
    assert batch.success_offsets == (0,)
    assert batch.skipped_offsets == (1,)
    assert batch.failures == (
        {
            "offset": 2,
            "item_ref": "notes/broken.pdf",
            "code": 154002,
            "message": "文件读取或解析失败",
        },
    )

    invalid_batches = (
        {"attempted_count": 2, "success_offsets": [0], "skipped_offsets": [], "failures": []},
        {"attempted_count": 1, "success_offsets": [0], "skipped_offsets": [0], "failures": []},
        {"attempted_count": 1, "success_offsets": [], "skipped_offsets": [1], "failures": []},
        {
            "attempted_count": 1,
            "success_offsets": [],
            "skipped_offsets": [],
            "failures": [{"offset": 0, "item_ref": "", "code": 154002, "message": "bad"}],
        },
        {
            "attempted_count": 1,
            "success_offsets": [],
            "skipped_offsets": [],
            "failures": [{"offset": 0, "item_ref": "item", "code": True, "message": "bad"}],
        },
    )
    for outcome in invalid_batches:
        with pytest.raises(ValidationError):
            FetchBatch(batch_id="batch-1", items=[item], **outcome)


def test_fetch_batch_keeps_legacy_items_as_implicit_success_outcomes():
    item = RawChangeItem(**_item())

    batch = FetchBatch(batch_id="batch-1", items=[item])

    assert batch.attempted_count == 1
    assert batch.success_offsets == (0,)
    assert batch.skipped_offsets == ()
    assert batch.failures == ()


def test_personal_context_status_is_frozen_and_copies_nested_state():
    states = {"notes": "RUNNING"}
    progress = {
        "notes": {
            "service_id": "notes",
            "run_state": "running",
            "progress_percent": 15,
            "total_items": 20,
            "completed_items": 3,
            "last_error": None,
        }
    }
    status = PersonalContextStatus(
        configured=True,
        collection_enabled=True,
        agent_use_enabled=True,
        state="RUNNING",
        pipeline_running=True,
        pipeline_queue_size=0,
        fetch_service_states=states,
        fetch_service_errors={},
        fetch_run_progress=progress,
        context_root="/tmp/context",
        context_ready=True,
        last_error=None,
    )
    states["notes"] = "FAILED"
    progress["notes"]["completed_items"] = 20

    assert status.fetch_service_states["notes"] == "RUNNING"
    assert status.fetch_run_progress["notes"]["completed_items"] == 3
    with pytest.raises(ValidationError):
        status.state = "FAILED"


def test_personal_context_status_accepts_stopping_fetch_run_progress():
    status = PersonalContextStatus(
        configured=True,
        collection_enabled=True,
        agent_use_enabled=False,
        state="RUNNING",
        pipeline_running=True,
        pipeline_queue_size=0,
        fetch_service_states={"notes": "STOPPING"},
        fetch_service_errors={},
        fetch_run_progress={
            "notes": {
                "service_id": "notes",
                "run_state": "stopping",
                "progress_percent": 50,
                "total_items": 2,
                "completed_items": 1,
                "last_error": None,
            }
        },
        context_root="C:/personal_context/workspace/context",
        context_ready=False,
        last_error=None,
    )

    assert status.fetch_run_progress["notes"]["run_state"] == "stopping"


@pytest.mark.parametrize(
    ("run_state", "completed_items", "failed_items", "last_error"),
    (
        ("partial_succeeded", 17, 3, None),
        ("failed", 0, 20, None),
    ),
)
def test_personal_context_status_accepts_terminal_item_failure_outcomes(
    run_state,
    completed_items,
    failed_items,
    last_error,
):
    status = PersonalContextStatus(
        configured=True,
        collection_enabled=True,
        agent_use_enabled=False,
        state="RUNNING",
        pipeline_running=True,
        pipeline_queue_size=0,
        fetch_service_states={"notes": "RUNNING"},
        fetch_service_errors={},
        fetch_run_progress={
            "notes": {
                "service_id": "notes",
                "run_state": run_state,
                "progress_percent": 100,
                "total_items": 20,
                "completed_items": completed_items,
                "failed_items": failed_items,
                "quarantined_items": failed_items,
                "item_errors": [
                    {
                        "item_ref": "notes/broken.pdf",
                        "code": 154002,
                        "message": "文件读取或解析失败",
                        "failed_at": "2026-09-21T12:00:00Z",
                    }
                ],
                "omitted_item_errors": failed_items - 1,
                "last_error": last_error,
            }
        },
        context_root="C:/personal_context/workspace/context",
        context_ready=True,
        last_error=None,
    )

    progress = status.fetch_run_progress["notes"]
    assert progress["run_state"] == run_state
    assert progress["failed_items"] == failed_items


@pytest.mark.parametrize("total,completed,failed,valid", [
    (0, 0, 0, True),
    (1, 1, 0, True),
    (2, 1, 1, True),
    (1, 0, 1, False),
])
@pytest.mark.parametrize("with_vision", [False, True])
def test_partial_status_preserves_deferred_only_but_rejects_all_failed(total, completed, failed, valid, with_vision):
    progress = {
        "service_id": "UP", "run_state": "partial_succeeded", "progress_percent": 100,
        "total_items": total, "completed_items": completed, "failed_items": failed,
        "quarantined_items": 0, "item_errors": [], "omitted_item_errors": 0, "last_error": None,
        "collection_coverage": {"pending_items": 1, "incomplete_lanes": []},
    }
    if with_vision:
        progress["vision_processing"] = {
            "images_total": 0, "images_succeeded": 0, "images_failed": 0, "images_skipped": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0, "unknown_calls": 0},
        }
    if valid:
        assert PersonalContextStatus.validate_fetch_run_progress({"UP": progress})["UP"] == progress
    else:
        with pytest.raises(ValueError, match="partial fetch run"):
            PersonalContextStatus.validate_fetch_run_progress({"UP": progress})


def test_personal_context_status_rejects_inconsistent_item_failure_diagnostics():
    progress = {
        "service_id": "notes",
        "run_state": "partial_succeeded",
        "progress_percent": 100,
        "total_items": 2,
        "completed_items": 1,
        "failed_items": 1,
        "quarantined_items": 1,
        "item_errors": [],
        "omitted_item_errors": 0,
        "last_error": None,
    }

    with pytest.raises(ValidationError, match="quarantined diagnostics"):
        PersonalContextStatus(
            configured=True,
            collection_enabled=True,
            agent_use_enabled=False,
            state="RUNNING",
            pipeline_running=True,
            pipeline_queue_size=0,
            fetch_service_states={"notes": "RUNNING"},
            fetch_service_errors={},
            fetch_run_progress={"notes": progress},
            context_root="C:/personal_context/workspace/context",
            context_ready=True,
            last_error=None,
        )


def test_personal_context_status_accepts_staged_progress_before_success():
    status = PersonalContextStatus(
        configured=True,
        collection_enabled=True,
        agent_use_enabled=False,
        state="RUNNING",
        pipeline_running=True,
        pipeline_queue_size=0,
        fetch_service_states={"notes": "RUNNING"},
        fetch_service_errors={},
        fetch_run_progress={
            "notes": {
                "service_id": "notes",
                "run_state": "running",
                "progress_percent": 80,
                "total_items": 20,
                "completed_items": 20,
                "last_error": None,
            }
        },
        context_root="C:/personal_context/workspace/context",
        context_ready=False,
        last_error=None,
    )

    assert status.fetch_run_progress["notes"]["progress_percent"] == 80


def test_personal_context_status_rejects_100_percent_before_success():
    with pytest.raises(ValidationError):
        PersonalContextStatus(
            configured=True,
            collection_enabled=True,
            agent_use_enabled=False,
            state="RUNNING",
            pipeline_running=True,
            pipeline_queue_size=0,
            fetch_service_states={"notes": "RUNNING"},
            fetch_service_errors={},
            fetch_run_progress={
                "notes": {
                    "service_id": "notes",
                    "run_state": "running",
                    "progress_percent": 100,
                    "total_items": 20,
                    "completed_items": 20,
                    "last_error": None,
                }
            },
            context_root="C:/personal_context/workspace/context",
            context_ready=False,
            last_error=None,
        )


def test_status_reports_independent_collection_and_agent_use_switches():
    status = PersonalContextStatus(
        configured=True,
        collection_enabled=False,
        agent_use_enabled=True,
        state="RUNNING",
        pipeline_running=True,
        pipeline_queue_size=0,
        fetch_service_states={"notes": "STOPPED"},
        fetch_service_errors={},
        fetch_run_progress={},
        context_root="C:/personal_context/workspace/context",
        context_ready=True,
        last_error=None,
    )
    dumped = status.model_dump(mode="json")
    assert status.collection_enabled is False
    assert status.agent_use_enabled is True
    assert "enabled" not in dumped
    assert "fetching_enabled" not in dumped


def test_personal_context_status_last_error_has_a_bounded_public_shape():
    with pytest.raises(ValidationError):
        PersonalContextStatus(
            configured=True,
            collection_enabled=True,
            agent_use_enabled=True,
            state="RUNNING",
            pipeline_running=True,
            pipeline_queue_size=0,
            fetch_service_states={},
            fetch_service_errors={},
            fetch_run_progress={},
            context_root="/tmp/context",
            context_ready=True,
            last_error={
                "code": 154000,
                "status": "ValidationError",
                "message": "bad",
                "operation": "configure",
                "params": {"token": "secret"},
            },
        )


def test_personal_context_status_rejects_unknown_fetch_service_state():
    with pytest.raises(ValidationError):
        PersonalContextStatus(
            configured=True,
            collection_enabled=True,
            agent_use_enabled=True,
            state="RUNNING",
            pipeline_running=True,
            pipeline_queue_size=0,
            fetch_service_states={"notes": "BROKEN"},
            fetch_service_errors={},
            fetch_run_progress={},
            context_root="/tmp/context",
            context_ready=True,
            last_error=None,
        )


def test_personal_context_status_rejects_nested_last_error_values():
    with pytest.raises(ValidationError):
        PersonalContextStatus(
            configured=True,
            collection_enabled=True,
            agent_use_enabled=True,
            state="RUNNING",
            pipeline_running=True,
            pipeline_queue_size=0,
            fetch_service_states={},
            fetch_service_errors={},
            fetch_run_progress={},
            context_root="/tmp/context",
            context_ready=True,
            last_error={
                "code": 154000,
                "status": "ValidationError",
                "message": {"token": "SECRET"},
                "operation": "configure",
            },
        )


def test_personal_context_status_rejects_non_string_last_error_message():
    with pytest.raises(ValidationError):
        PersonalContextStatus(
            configured=True,
            collection_enabled=True,
            agent_use_enabled=True,
            state="RUNNING",
            pipeline_running=True,
            pipeline_queue_size=0,
            fetch_service_states={},
            fetch_service_errors={},
            fetch_run_progress={},
            context_root="/tmp/context",
            context_ready=True,
            last_error={
                "code": 154000,
                "status": "ValidationError",
                "message": 123,
                "operation": "configure",
            },
        )
