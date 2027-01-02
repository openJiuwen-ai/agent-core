"""Pydantic contracts shared by the embedded PersonalContext core."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from openjiuwen.harness.personal_context._organization import diagnostic_detail_is_safe
from openjiuwen.harness.personal_context._run_token_usage_store import valid_usage_summary

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PersonalContextState = Literal["CREATED", "CONFIGURED", "STARTING", "RUNNING", "STOPPING", "STOPPED", "FAILED"]
_FetchState = Literal["STOPPED", "STARTING", "RUNNING", "STOPPING", "FAILED"]
_FETCH_RUN_STATES = {
    "idle",
    "running",
    "stopping",
    "succeeded",
    "partial_succeeded",
    "failed",
    "cancelled",
}
_FETCH_RUN_PROGRESS_FIELDS = {
    "service_id",
    "run_state",
    "progress_percent",
    "total_items",
    "completed_items",
    "failed_items",
    "quarantined_items",
    "item_errors",
    "omitted_item_errors",
    "last_error",
}
_FETCH_RUN_RESULT_FIELDS = {"created_node_count", "updated_node_count", "no_new_content"}


def _validate_capacity_maintenance(value: object) -> None:
    if not isinstance(value, dict) or value.get("status") not in {"succeeded", "failed", "over_limit"}:
        raise ValueError("invalid capacity maintenance status")
    counts = {"limit_bytes", "before_bytes", "after_bytes", "removed_count", "oversized_count"}
    expected = {"status", "reason"} if value["status"] == "failed" else {"status"} | counts
    if value["status"] == "over_limit":
        expected.add("reason")
    if set(value) != expected:
        raise ValueError("invalid capacity maintenance fields")
    if "reason" in value and (not isinstance(value["reason"], str) or not 0 < len(value["reason"]) <= 128):
        raise ValueError("invalid capacity maintenance reason")
    for key in counts & value.keys():
        if type(value[key]) is not int or value[key] < 0:
            raise ValueError("invalid capacity maintenance count")


def _validate_collection_coverage(value: object) -> None:
    if not isinstance(value, dict) or set(value) - {"speech_configuration_required"} != {
        "pending_items", "incomplete_lanes",
    }:
        raise ValueError("invalid collection coverage")
    if "speech_configuration_required" in value and not isinstance(value["speech_configuration_required"], bool):
        raise ValueError("invalid speech configuration state")
    pending = value["pending_items"]
    if isinstance(pending, bool) or not isinstance(pending, int) or pending < 0:
        raise ValueError("invalid deferred item count")
    lanes = value["incomplete_lanes"]
    if not isinstance(lanes, list) or len(lanes) > 24 or any(
        not isinstance(lane, str) or not re.fullmatch(r"[a-z_]{1,64}", lane) for lane in lanes
    ):
        raise ValueError("invalid incomplete lanes")


def _validate_vision_processing(value: object) -> None:
    counts = {"images_total", "images_succeeded", "images_failed", "images_skipped"}
    if not isinstance(value, dict) or set(value) - {"text_succeeded_image_failed_items"} != counts | {"usage"}:
        raise ValueError("invalid vision processing fields")
    if any(type(value[key]) is not int or value[key] < 0 for key in counts):
        raise ValueError("invalid vision processing count")
    if value["images_total"] != sum(value[key] for key in counts - {"images_total"}):
        raise ValueError("inconsistent vision processing counts")
    text_only = value.get("text_succeeded_image_failed_items", 0)
    if type(text_only) is not int or not 0 <= text_only <= value["images_failed"]:
        raise ValueError("invalid text-only result count")
    usage = value["usage"]
    if not isinstance(usage, dict) or set(usage) != {"input_tokens", "output_tokens", "unknown_calls"}:
        raise ValueError("invalid vision processing usage")
    if any(type(count) is not int or count < 0 for count in usage.values()):
        raise ValueError("invalid vision processing usage count")


def _json_size(value: object, *, field_name: str, max_bytes: int | None = None) -> None:
    """Validate that a value is JSON encodable and optionally bounded."""
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} must be JSON serializable") from exc
    if max_bytes is not None and len(encoded) > max_bytes:
        raise ValueError(f"{field_name} exceeds {max_bytes} bytes")


def _copy_mapping(value: object, *, field_name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field_name} must be an object")
    copied = deepcopy(dict(value))
    _json_size(copied, field_name=field_name)
    return copied


class PersonalContextStatus(BaseModel):
    """Bounded, credential-free snapshot of PersonalContext runtime state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    configured: bool
    collection_enabled: bool
    agent_use_enabled: bool
    state: _PersonalContextState
    pipeline_running: bool
    pipeline_queue_size: int = Field(ge=0)
    fetch_service_states: dict[str, _FetchState]
    fetch_service_errors: dict[str, str]
    fetch_run_progress: dict[str, dict[str, object]] = Field(default_factory=dict)
    context_root: str = Field(min_length=1)
    context_ready: bool
    last_error: dict[str, object] | None = None

    @model_validator(mode="before")
    @classmethod
    def copy_nested_state(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        copied = deepcopy(dict(value))
        for field_name in (
            "fetch_service_states",
            "fetch_service_errors",
            "fetch_run_progress",
            "last_error",
        ):
            if copied.get(field_name) is not None:
                copied[field_name] = _copy_mapping(copied[field_name], field_name=field_name)
        for progress in copied.get("fetch_run_progress", {}).values():
            if isinstance(progress, dict):
                progress.setdefault("failed_items", 0)
                progress.setdefault("quarantined_items", 0)
                progress.setdefault("item_errors", [])
                progress.setdefault("omitted_item_errors", 0)
        return copied

    @field_validator("fetch_service_errors")
    @classmethod
    def bound_error_messages(cls, value: dict[str, str]) -> dict[str, str]:
        if any(len(message) > 512 for message in value.values()):
            raise ValueError("fetch service errors must be at most 512 characters")
        return value

    @field_validator("fetch_run_progress")
    @classmethod
    def validate_fetch_run_progress(
        cls,
        value: dict[str, dict[str, object]],
    ) -> dict[str, dict[str, object]]:
        optional_fields = {
            "capacity_maintenance", "token_usage", "vision_processing",
            "collection_coverage", "phase", "collection_audit",
        }
        for service_id, progress in value.items():
            if not service_id or set(progress) - optional_fields not in (
                _FETCH_RUN_PROGRESS_FIELDS,
                _FETCH_RUN_PROGRESS_FIELDS | _FETCH_RUN_RESULT_FIELDS,
            ):
                raise ValueError("fetch run progress has an invalid shape")
            if "phase" in progress and progress["phase"] not in {
                "queued", "processing", "organizing", "validating", "committing", "reviewing",
                "repairing_1", "reviewing_1", "repairing_2", "reviewing_2",
            }:
                raise ValueError("fetch run progress has an invalid phase")
            if "collection_audit" in progress and progress["collection_audit"] not in {"completed", "incomplete"}:
                raise ValueError("fetch run progress has an invalid collection audit status")
            if "capacity_maintenance" in progress:
                _validate_capacity_maintenance(progress["capacity_maintenance"])
            if "collection_coverage" in progress:
                _validate_collection_coverage(progress["collection_coverage"])
            if "vision_processing" in progress:
                _validate_vision_processing(progress["vision_processing"])
            if progress["service_id"] != service_id:
                raise ValueError("fetch run progress service_id does not match its key")
            run_state = progress["run_state"]
            if run_state not in _FETCH_RUN_STATES:
                raise ValueError("fetch run progress has an invalid run_state")
            if "token_usage" in progress and (
                run_state in {"idle", "running", "stopping"} or not valid_usage_summary(progress["token_usage"])
            ):
                raise ValueError("fetch run progress has invalid token usage")
            if "created_node_count" in progress:
                for field in ("created_node_count", "updated_node_count"):
                    count = progress[field]
                    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                        raise ValueError(f"fetch run progress {field} must be a non-negative integer")
                no_new_content = progress["no_new_content"]
                if not isinstance(no_new_content, bool):
                    raise ValueError("fetch run progress no_new_content must be a boolean")
                has_node_changes = bool(progress["created_node_count"] or progress["updated_node_count"])
                if no_new_content and (run_state != "succeeded" or has_node_changes):
                    raise ValueError("no_new_content requires a successful run without node changes")
            numeric: dict[str, int] = {}
            for field_name in (
                "progress_percent",
                "total_items",
                "completed_items",
                "failed_items",
                "quarantined_items",
                "omitted_item_errors",
            ):
                field_value = progress[field_name]
                if isinstance(field_value, bool) or not isinstance(field_value, int):
                    raise ValueError(f"fetch run progress {field_name} must be an integer")
                numeric[field_name] = field_value
            percent = numeric["progress_percent"]
            total = numeric["total_items"]
            completed = numeric["completed_items"]
            failed = numeric["failed_items"]
            quarantined = numeric["quarantined_items"]
            omitted = numeric["omitted_item_errors"]
            has_negative_count = any(value < 0 for value in (total, completed, failed, quarantined, omitted))
            has_overcount = completed + failed > total
            if not 0 <= percent <= 100 or has_negative_count or has_overcount:
                raise ValueError("fetch run progress counts are out of range")
            item_errors = progress["item_errors"]
            if not isinstance(item_errors, (list, tuple)) or len(item_errors) > 20:
                raise ValueError("fetch run progress item_errors must be a bounded list")
            for item_error in item_errors:
                if not isinstance(item_error, Mapping) or set(item_error) - {"detail"} != {
                    "item_ref",
                    "code",
                    "message",
                    "failed_at",
                }:
                    raise ValueError("fetch run progress item_error has an invalid shape")
                if "detail" in item_error and not diagnostic_detail_is_safe(item_error["detail"]):
                    raise ValueError("fetch run progress item_error detail must be a bounded diagnostic")
                code = item_error["code"]
                if isinstance(code, bool) or not isinstance(code, int):
                    raise ValueError("fetch run progress item_error code must be an integer")
                for field_name in ("item_ref", "message"):
                    field_value = item_error[field_name]
                    if not isinstance(field_value, str) or not field_value.strip() or len(field_value) > 256:
                        raise ValueError(
                            f"fetch run progress item_error {field_name} must be a bounded non-empty string"
                        )
                failed_at = item_error["failed_at"]
                if not isinstance(failed_at, str) or len(failed_at) > 64:
                    raise ValueError("fetch run progress item_error failed_at must be RFC 3339")
                try:
                    parsed_failed_at = datetime.fromisoformat(failed_at.replace("Z", "+00:00"))
                except ValueError as exc:
                    raise ValueError("fetch run progress item_error failed_at must be RFC 3339") from exc
                if parsed_failed_at.tzinfo is None:
                    raise ValueError("fetch run progress item_error failed_at must include a timezone")
            diagnostic_count = len(item_errors) + omitted
            if not quarantined <= diagnostic_count <= quarantined + failed:
                raise ValueError("fetch run progress item and quarantined diagnostics are inconsistent")
            if run_state == "succeeded":
                if completed != total or failed != 0:
                    raise ValueError("succeeded fetch run progress requires all items completed")
                if percent != 100:
                    raise ValueError("succeeded fetch run progress must be 100 percent")
            elif run_state == "partial_succeeded":
                coverage = progress.get("collection_coverage", {})
                deferred = coverage.get("pending_items") or coverage.get("incomplete_lanes")
                partial_result = completed > 0 and (failed > 0 or deferred)
                deferred_only = total == 0 and deferred
                if completed + failed != total or not (partial_result or deferred_only):
                    raise ValueError("partial fetch run progress requires mixed outcomes or deferred coverage")
                if percent != 100:
                    raise ValueError("partial fetch run progress must be 100 percent")
            if run_state == "idle":
                has_progress = percent != 0 or total != 0 or completed != 0 or failed != 0
                if has_progress:
                    raise ValueError("idle fetch run progress must be empty")
            last_error = progress["last_error"]
            if run_state == "failed":
                all_items_failed = total > 0 and completed == 0 and failed == total and percent == 100
                if all_items_failed:
                    if last_error is not None:
                        raise ValueError("item failure progress must not contain last_error")
                elif not isinstance(last_error, str) or not last_error.strip() or len(last_error) > 512:
                    raise ValueError("system failure progress requires a bounded last_error")
            elif last_error is not None:
                if run_state not in {"succeeded", "partial_succeeded"}:
                    raise ValueError("only terminal fetch run progress may contain a bounded last_error")
                if not isinstance(last_error, str) or not last_error.strip() or len(last_error) > 512:
                    raise ValueError("only terminal fetch run progress may contain a bounded last_error")
            if percent == 100 and run_state not in {"succeeded", "partial_succeeded", "failed"}:
                raise ValueError("only terminal fetch run progress may be 100 percent")
        return value

    @field_validator("last_error")
    @classmethod
    def validate_last_error(cls, value: dict[str, object] | None) -> dict[str, object] | None:
        if value is None:
            return None
        if set(value) != {"code", "status", "message", "operation"}:
            raise ValueError("last_error must contain only code, status, message, and operation")
        if isinstance(value["code"], bool) or not isinstance(value["code"], int):
            raise ValueError("last_error code must be an integer")
        for field_name in ("status", "operation"):
            field_value = value[field_name]
            if not isinstance(field_value, str) or not field_value.strip():
                raise ValueError(f"last_error {field_name} must be a non-empty string")
        message = value["message"]
        if not isinstance(message, str) or not message.strip():
            raise ValueError("last_error message must be a non-empty string")
        if len(message) > 512:
            raise ValueError("last_error message must be at most 512 characters")
        return value


class RawChangeItem(BaseModel):
    """One provider change handed to the Context pipeline."""

    model_config = ConfigDict(extra="forbid", frozen=True, ser_json_bytes="base64")

    logical_id: str = Field(min_length=1, max_length=512)
    revision_id: str = Field(min_length=1, max_length=256)
    operation: Literal["upsert"]
    title: str | None = None
    content: str | None = None
    original_ref: str = Field(min_length=1)
    metadata: dict[str, object] = Field(default_factory=dict)
    raw_snapshot: str | bytes | None = None
    text_content: str | None = Field(default=None, max_length=2_000_000)
    visual_text: str | None = Field(default=None, max_length=2_000_000)
    images: tuple[dict[str, object], ...] = Field(default=(), max_length=8)

    @field_validator("images")
    @classmethod
    def validate_images(cls, value: tuple[dict[str, object], ...]) -> tuple[dict[str, object], ...]:
        ids: set[str] = set()
        for image in value:
            if set(image) - {"id", "path", "mime_type", "caption", "page", "error"}:
                raise ValueError("image contains unsupported fields")
            image_id = image.get("id")
            if not isinstance(image_id, str):
                raise ValueError("image id must be bounded and unique")
            if not image_id or len(image_id) > 128 or image_id in ids:
                raise ValueError("image id must be bounded and unique")
            ids.add(image_id)
            if not isinstance(image.get("path"), str) or len(image["path"]) > 4096:
                raise ValueError("image path must be a bounded string")
            if image.get("mime_type") not in {"image/png", "image/jpeg"}:
                raise ValueError("image mime_type must be PNG or JPEG")
            if "page" in image and (type(image["page"]) is not int or image["page"] < 1):
                raise ValueError("image page must be positive")
            for field in ("caption", "error"):
                if field in image and (not isinstance(image[field], str) or len(image[field]) > 512):
                    raise ValueError("image description must be a bounded string")
        _json_size(value, field_name="images", max_bytes=64 * 1024)
        return value

    @model_validator(mode="before")
    @classmethod
    def copy_input(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        copied = deepcopy(dict(value))
        if copied.get("metadata") is not None:
            copied["metadata"] = _copy_mapping(copied["metadata"], field_name="metadata")
        return copied

    @field_validator("logical_id", "revision_id", "original_ref")
    @classmethod
    def reject_blank_identifiers(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("identifier must not be blank")
        return value

    @field_validator("content")
    @classmethod
    def bound_content(cls, value: str | None) -> str | None:
        if value is not None and len(value) > 2_000_000:
            raise ValueError("content exceeds 2,000,000 characters")
        return value

    @field_validator("metadata")
    @classmethod
    def bound_metadata(cls, value: dict[str, object]) -> dict[str, object]:
        _json_size(value, field_name="metadata", max_bytes=64 * 1024)
        return value

    @field_validator("raw_snapshot")
    @classmethod
    def bound_snapshot(cls, value: str | bytes | None) -> str | bytes | None:
        if value is None:
            return None
        size = len(value.encode("utf-8")) if isinstance(value, str) else len(value)
        if size > 2 * 1024 * 1024:
            raise ValueError("raw_snapshot exceeds 2 MiB")
        return value

    @model_validator(mode="after")
    def validate_operation_pairing(self) -> "RawChangeItem":
        if self.content is None or not self.content.strip():
            raise ValueError("upsert changes require non-empty content")
        return self


class FetchBatch(BaseModel):
    """One bounded batch emitted by a provider during a fetch run."""

    model_config = ConfigDict(extra="forbid", frozen=True, ser_json_bytes="base64")

    batch_id: str = Field(min_length=1)
    items: tuple[RawChangeItem, ...] = Field(default_factory=tuple, max_length=20)
    attempted_count: int = Field(default=0, ge=0, le=20, strict=True)
    success_offsets: tuple[int, ...] = ()
    skipped_offsets: tuple[int, ...] = ()
    failures: tuple[dict[str, object], ...] = ()
    next_cursor: dict[str, object] | None = None
    materialized_source_path: str | None = None
    materialized_revision: str | None = None

    @model_validator(mode="before")
    @classmethod
    def copy_input(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        copied = deepcopy(dict(value))
        outcome_fields = {"attempted_count", "success_offsets", "skipped_offsets", "failures"}
        if not outcome_fields.intersection(copied):
            item_count = len(copied.get("items") or ())
            copied.update(
                attempted_count=item_count,
                success_offsets=tuple(range(item_count)),
                skipped_offsets=(),
                failures=(),
            )
        if copied.get("next_cursor") is not None:
            copied["next_cursor"] = _copy_mapping(copied["next_cursor"], field_name="next_cursor")
        if copied.get("failures") is not None:
            raw_failures = copied["failures"]
            if isinstance(raw_failures, (str, bytes)) or not isinstance(raw_failures, (list, tuple)):
                raise ValueError("failures must be a list or tuple")
            copied["failures"] = tuple(
                _copy_mapping(failure, field_name="failure") for failure in raw_failures
            )
        return copied

    @field_validator("batch_id")
    @classmethod
    def validate_batch_id(cls, value: str) -> str:
        if value in {".", ".."} or not _SAFE_SEGMENT.fullmatch(value):
            raise ValueError("batch_id must be a safe path segment")
        return value

    @field_validator("next_cursor")
    @classmethod
    def validate_cursor(cls, value: dict[str, object] | None) -> dict[str, object] | None:
        if value is not None:
            _json_size(value, field_name="next_cursor")
        return value

    @field_validator("materialized_source_path")
    @classmethod
    def validate_materialized_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("materialized_source_path must be an absolute candidate path")
        resolved = path.resolve()
        if "candidate" not in {part.casefold() for part in resolved.parts}:
            raise ValueError("materialized_source_path must be an absolute candidate path")
        return str(resolved)

    @field_validator("materialized_revision")
    @classmethod
    def validate_materialized_revision(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("materialized_revision must not be blank")
        return value

    @model_validator(mode="after")
    def validate_materialized_pair(self) -> "FetchBatch":
        if (self.materialized_source_path is None) != (self.materialized_revision is None):
            raise ValueError("materialized source path and revision must be provided together")
        for field_name, offsets in (
            ("success_offsets", self.success_offsets),
            ("skipped_offsets", self.skipped_offsets),
        ):
            if any(isinstance(offset, bool) or not isinstance(offset, int) for offset in offsets):
                raise ValueError(f"{field_name} must contain integers")
            if tuple(sorted(set(offsets))) != offsets:
                raise ValueError(f"{field_name} must be strictly increasing")
        failure_offsets: list[int] = []
        for failure in self.failures:
            if set(failure) != {"offset", "item_ref", "code", "message"}:
                raise ValueError("failure must contain offset, item_ref, code, and message")
            offset = failure["offset"]
            code = failure["code"]
            item_ref = failure["item_ref"]
            message = failure["message"]
            if isinstance(offset, bool) or not isinstance(offset, int):
                raise ValueError("failure offset must be an integer")
            if isinstance(code, bool) or not isinstance(code, int):
                raise ValueError("failure code must be an integer")
            if not isinstance(item_ref, str) or not item_ref.strip() or len(item_ref) > 256:
                raise ValueError("failure item_ref must be a bounded non-empty string")
            if not isinstance(message, str) or not message.strip() or len(message) > 256:
                raise ValueError("failure message must be a bounded non-empty string")
            failure_offsets.append(offset)
        if len(set(failure_offsets)) != len(failure_offsets):
            raise ValueError("failure offsets must be unique")
        if len(self.items) != len(self.success_offsets):
            raise ValueError("items must match success_offsets")
        success = set(self.success_offsets)
        skipped = set(self.skipped_offsets)
        failed = set(failure_offsets)
        if success & skipped or success & failed or skipped & failed:
            raise ValueError("candidate outcome offsets must be disjoint")
        if success | skipped | failed != set(range(self.attempted_count)):
            raise ValueError("candidate outcomes must cover attempted_count")
        return self
