# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from enum import Enum
from typing import Union, List, Optional, Dict, Any

from pydantic import BaseModel

from openjiuwen.core.common.logging import LogEventType, create_log_event
from openjiuwen.core.common.logging.events import EventStatus, SysOperationEvent
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.foundation.tool.utils.callable_schema_extractor import CallableSchemaExtractor
from openjiuwen.core.sys_operation.config import LocalWorkConfig, SandboxGatewayConfig


class OperationMode(str, Enum):
    """Enum for operation mode."""
    LOCAL = "local"
    SANDBOX = "sandbox"


# A sys_operation event records what an operation did, not the payload it moved:
# read_file/write_file results carry whole file bodies, and serializing those into
# every log sink costs far more than the operation itself. Values longer than this
# are recorded as a clipped preview plus the omitted size.
LOG_PAYLOAD_MAX_CHARS = 1024
# Guard against pathological nesting while walking params/results.
_LOG_PAYLOAD_MAX_DEPTH = 6
# A listing result (list_files on a large tree) is a long sequence of short
# entries, which no per-value length limit catches. Recording the head and the
# dropped count keeps both the walk and the serialization bounded.
_LOG_PAYLOAD_MAX_ITEMS = 50
# File bodies moved by fs operations are secrets as often as not (.env files,
# key material, tokens), and a verbatim copy in the log is pure noise anyway.
# Only the payload size is worth recording.
_LOG_REDACTED_PARAM_KEYS = ("content",)
_LOG_REDACTED_RESULT_KEYS = ("content", "chunk_content", "code_content")


def _redact_content_value(value: Any) -> Any:
    """Return *value* with non-empty str/bytes payloads replaced by a size marker.

    Non-string payloads (None, ints, ...) and empty strings carry no file body,
    so they pass through untouched.
    """
    if isinstance(value, (str, bytes)) and len(value) > 0:
        return f"[REDACTED: {len(value)} chars]"
    return value


def _redact_param_content(method_params: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return *method_params* with content-bearing top-level keys redacted.

    Works on a shallow copy so the caller's dict (reused for the end/error
    event) keeps its original values.
    """
    if not isinstance(method_params, dict):
        return method_params
    if not any(key in method_params for key in _LOG_REDACTED_PARAM_KEYS):
        return method_params
    method_params = dict(method_params)
    for key in _LOG_REDACTED_PARAM_KEYS:
        if key in method_params:
            method_params[key] = _redact_content_value(method_params[key])
    return method_params


def _redact_result_content(method_result: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return *method_result* with content keys under the top-level ``data`` redacted.

    Both the outer dict and the nested ``data`` dict are shallow-copied, so
    neither the caller's payload nor the shared result dict is mutated.
    """
    if not isinstance(method_result, dict):
        return method_result
    data = method_result.get("data")
    if not isinstance(data, dict):
        return method_result
    if not any(key in data for key in _LOG_REDACTED_RESULT_KEYS):
        return method_result
    method_result = dict(method_result)
    data = dict(data)
    for key in _LOG_REDACTED_RESULT_KEYS:
        if key in data:
            data[key] = _redact_content_value(data[key])
    method_result["data"] = data
    return method_result


def _clip_log_payload(value: Any, depth: int = 0) -> Any:
    """Return *value* with oversized payloads replaced by clipped previews.

    Sequences are rebuilt as plain lists rather than their original type: this
    output is headed for a log sink, not back into the operation, and
    reconstructing an arbitrary sequence subclass from a list is not something
    the type system promises (``namedtuple`` takes its fields positionally and
    would raise here).

    Args:
        value: Arbitrary params/result payload headed for a log event.
        depth: Current recursion depth; nesting beyond
            ``_LOG_PAYLOAD_MAX_DEPTH`` is summarized instead of walked.

    Returns:
        A structurally similar value whose long strings, long byte strings and
        long sequences are replaced by ``...omitted`` markers.
    """
    if depth > _LOG_PAYLOAD_MAX_DEPTH:
        return f"<{type(value).__name__} omitted at depth {depth}>"

    if isinstance(value, str):
        if len(value) <= LOG_PAYLOAD_MAX_CHARS:
            return value
        return f"{value[:LOG_PAYLOAD_MAX_CHARS]}...(+{len(value) - LOG_PAYLOAD_MAX_CHARS} chars omitted)"

    if isinstance(value, (bytes, bytearray)):
        if len(value) <= LOG_PAYLOAD_MAX_CHARS:
            return value
        return f"<{len(value)} bytes omitted>"

    if isinstance(value, dict):
        return {key: _clip_log_payload(item, depth + 1) for key, item in value.items()}

    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        clipped = [_clip_log_payload(item, depth + 1) for item in items[:_LOG_PAYLOAD_MAX_ITEMS]]
        if len(items) > _LOG_PAYLOAD_MAX_ITEMS:
            clipped.append(f"...(+{len(items) - _LOG_PAYLOAD_MAX_ITEMS} items omitted)")
        return clipped

    return value


class BaseOperation:
    """BaseOperation for file, code, shell and so on."""

    def __init__(
            self,
            name: str,
            mode: OperationMode,
            description: str,
            run_config: Union[LocalWorkConfig, SandboxGatewayConfig]):
        self.name = name
        self.mode = mode
        self.description = description
        self._run_config = run_config

    @staticmethod
    def _safe_model_dump(obj: BaseModel, default=None) -> Dict[str, Any]:
        """Safely call model_dump method of an object, return default value if failed

        Args:
            obj: The target object to call model_dump on
            default: Default return value when model_dump fails (default: {"error": "model_dump failed"})

        Returns:
            dict: Result of model_dump or default value
        """
        if default is None:
            default = {"error": "model_dump failed"}
        try:
            # Check if the object has valid model_dump method before calling
            if hasattr(obj, "model_dump") and callable(obj.model_dump):
                return obj.model_dump()
            return default
        # Catch all possible exceptions (can be refined to specific exceptions like AttributeError/ValueError)
        except Exception:
            return default

    def list_tools(self) -> List[ToolCard]:
        """Retrieves a list of tool cards.

        Returns:
            List of ToolCard objects containing tool information
        """
        pass

    def _create_sys_operation_event(
            self,
            *,
            event_type: LogEventType | str,
            method_name: str,
            method_params: Optional[Dict[str, Any]] = None,
            method_result: Optional[Dict[str, Any]] = None,
            method_exec_time_ms: Optional[float] = None,
            **kwargs) -> SysOperationEvent | None:
        """Creates a system operation log event with contextual information.

        Params and results are clipped to ``LOG_PAYLOAD_MAX_CHARS`` per value, so
        an operation that moves a large file body does not pay to serialize it
        into every log sink.

        A start event is emitted before the operation runs, so it has no outcome
        to report and defaults to ``PENDING`` rather than to ``SUCCESS``. On an
        end event ``status`` describes the operation, which completed, not the
        work it wrapped: the command's exit code goes in ``method_result``, and
        which non-zero codes count as failures is the caller's to decide --
        ``grep`` finding nothing is not an error.

        Args:
            event_type: Type of the system operation event (enum or string)
            method_name: Name of the method/function being logged
            method_params: Optional dictionary of parameters passed to the method
            method_result: Optional dictionary of results returned by the method
            method_exec_time_ms: Optional execution time of the method in milliseconds
            **kwargs: Additional arbitrary parameters to include in the log event

        Returns:
            Created log event object from create_log_event
        """
        if "module_id" not in kwargs:
            kwargs["module_id"] = "sys_operation"
        if "module_name" not in kwargs:
            kwargs["module_name"] = "sys_operation"
        if "status" not in kwargs and event_type == LogEventType.SYS_OP_START:
            kwargs["status"] = EventStatus.PENDING
        if isinstance(method_params, dict) and "environment" in method_params:
            method_params = dict(method_params)
            environment = method_params["environment"]
            method_params["environment"] = (
                {key: "[REDACTED]" for key in environment} if environment else environment
            )
        # Redact before clipping, so the clipped event never carries a file body.
        method_params = _redact_param_content(method_params)
        method_result = _redact_result_content(method_result)
        event = create_log_event(
            event_type=event_type,
            operation_name=self.name,
            operation_mode=self.mode,
            operation_desc=self.description,
            method_name=method_name,
            method_params=_clip_log_payload(method_params),
            method_result=_clip_log_payload(method_result),
            method_exec_time_ms=method_exec_time_ms,
            **kwargs
        )
        return event if isinstance(event, SysOperationEvent) else None

    def _generate_tool_cards(self, method_names: List[str]) -> List[ToolCard]:
        """Generate tool cards based on method names.
        
        Args:
            method_names: List of method names to be exposed as tools.
        
        Returns:
            List of ToolCard objects.
        """
        tool_cards = []
        for method_name in method_names:
            if hasattr(self, method_name):
                method = getattr(self, method_name)
                tool_cards.append(
                    ToolCard(
                        name=method_name,
                        description=CallableSchemaExtractor.extract_function_description(method),
                        input_params=CallableSchemaExtractor.generate_schema(method)
                    )
                )
        return tool_cards
