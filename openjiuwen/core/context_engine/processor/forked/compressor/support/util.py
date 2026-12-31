# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Backward-compatibility shim re-exporting ``processor.compressor.util``."""

from openjiuwen.core.context_engine.processor.compressor import util as _canonical_util
from openjiuwen.core.context_engine.processor.compressor.util import (
    INTERNAL_USER_PREFIXES,
    STATE_REINJECTION_MARKER,
    ReinjectedStateBuilderSpec,
    build_compressor_reinjected_state_message,
    collect_summary_indices,
    count_messages_tokens,
    count_usage_tokens_with_tail,
    estimate_content_tokens,
    extract_argument_value,
    extract_tool_result_hint,
    find_last_completed_api_round_end_idx,
    find_tool_result_text,
    get_session_state_for_reinjection,
    get_workspace_root_for_reinjection,
    group_completed_api_rounds,
    is_skill_file_path,
    is_summary_message,
    iter_summary_merge_ranges,
    message_signature,
    message_to_text,
    parse_tool_arguments,
    resolve_context_max,
    resolve_ratio_token_threshold,
    round_contains_skill_read,
    truncate_state_text,
)

__all__ = [
    "INTERNAL_USER_PREFIXES",
    "STATE_REINJECTION_MARKER",
    "ReinjectedStateBuilderSpec",
    "build_compressor_reinjected_state_message",
    "collect_summary_indices",
    "count_messages_tokens",
    "count_usage_tokens_with_tail",
    "estimate_content_tokens",
    "extract_argument_value",
    "extract_tool_result_hint",
    "find_last_completed_api_round_end_idx",
    "find_tool_result_text",
    "get_session_state_for_reinjection",
    "get_workspace_root_for_reinjection",
    "group_completed_api_rounds",
    "is_skill_file_path",
    "is_summary_message",
    "iter_summary_merge_ranges",
    "message_signature",
    "message_to_text",
    "parse_tool_arguments",
    "resolve_context_max",
    "resolve_ratio_token_threshold",
    "round_contains_skill_read",
    "truncate_state_text",
]


def __getattr__(name: str):
    return getattr(_canonical_util, name)
