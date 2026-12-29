#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Runtime wiring for browser tool registration and service lifecycle."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import time
from collections import deque
from collections.abc import Collection
from contextlib import AbstractContextManager, AsyncExitStack
from contextvars import ContextVar
from typing import Any, Callable, Dict, Iterable, Optional
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urljoin, urlsplit
from weakref import WeakSet

from pydantic import BaseModel

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.logging.browser_context import (
    reset_browser_agent_log_context,
    set_browser_agent_log_context,
)
from openjiuwen.core.common.utils.schema_utils import SchemaUtils
from openjiuwen.core.foundation.llm import SystemMessage, ToolMessage
from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.foundation.tool.base import tool_result_image_items
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.prompts.builder import PromptSection
from openjiuwen.core.single_agent.rail.base import (
    MODEL_VISIBLE_OUTPUT_EMITTED_KEY,
    AgentCallbackContext,
    AgentRail,
)
from openjiuwen.harness.browser_task_deadline import BROWSER_SUMMARY_ONLY_S, browser_task_budget_s, browser_task_type
from openjiuwen.harness.rails._multimodal import (
    should_enable_read_image_multimodal,
)

from ..controllers import ActionController, BaseController, validate_batch_steps
from ..controllers.action import normalize_batch_steps
from ..decision.intent import explicit_urls
from ..utils.parsing import decode_mcp_result, extract_json_object
from . import cart_verification, execution_journal
from .browser_capabilities import (
    CORE_BROWSER_TOOL_NAMES,
)
from .browser_logging import (
    browser_agent_log_info,
    browser_agent_log_warning,
    write_browser_agent_audit_artifact,
)
from .browser_tools import ensure_browser_runtime_client_patch
from .browser_working_context import (
    BROWSER_TASK_STATE_KEY,
    BrowserWorkingContextStore,
    latest_browser_user_request,
)
from .config import BrowserInstanceConfig, BrowserRunGuardrails
from .evidence import (
    PARENT_SOURCE_TEXT_BUDGET,
    SOURCE_TEXT_LIMIT,
    author_is_action_label,
    bounded_source_records,
    evidence_subject,
    merge_evidence_slot,
    observed_sort,
    requires_destination_page,
    retain_acceptance,
    same_page_url,
    source_observations,
    today_temperature_fields,
)
from .page_state import CARD_EVIDENCE_FIELDS, BrowserPageState, BrowserTarget, decode_ax_text, navigation_destination
from .phase_contract import save as save_phase
from .phase_contract import unresolved_writes
from .probe_semantics import normalize_card_probe_payload
from .probes import (
    build_browser_state_metadata_js,
    build_card_probe_js,
    build_interactive_probe_js,
)
from .semantic_state import SemanticStateTracker
from .service import MAX_ITERATION_MESSAGE, BrowserService, BrowserTaskProgressState
from .site_profiles import (
    get_selector_cache,
    normalize_profile_evaluate_fields,
    site_profiles_for_url,
)
from .status_logging import BrowserSubagentStatusLogger, is_browser_subagent_status_log_enabled

_BROWSER_PROGRESS_STATE_KEY = "__browser_subagent_progress_state__"
_BROWSER_PROGRESS_TASK_KEY = "__browser_subagent_last_task__"
_BROWSER_IMAGE_CAPABILITY_SECTION_NAME = "browser_image_input_capability"
_BROWSER_PHASE_STATE_KEY = BROWSER_TASK_STATE_KEY
_BROWSER_SCREENSHOT_TOOL_NAMES = frozenset({"browser_take_screenshot"})
_BROWSER_LOG_CONTEXT_TOKEN_KEY = "__browser_agent_log_context_token__"
_BROWSER_TOOL_RUNTIME_STATE_KEY = "__browser_tool_runtime_state__"
_BROWSER_ACTION_GROUP_BY_CALL_KEY = "__browser_action_group_by_call__"
_BROWSER_ACTION_GROUP_RESULTS_KEY = "__browser_action_group_results__"
_BROWSER_SKIP_TOOL_CALLS_KEY = "_skip_tool_calls"
_BROWSER_TASK_DEADLINE_KEY = "__browser_task_deadline__"
_BROWSER_INVOCATION_DEADLINE_KEY = "__browser_invocation_deadline__"
_BROWSER_MODEL_RETRY_LIMIT = 1
_BROWSER_MODEL_PROTOCOL_RETRY_LIMIT = 1
_BROWSER_TASK_RESUME_LIMIT = 1
_BROWSER_TERMINAL_SYNTHESIS_KEY = "terminal_synthesis_started"
_BROWSER_OBSERVATION_MESSAGE_MAX_CHARS = 12_000
_BROWSER_BOUNDED_OBSERVATION_TOOL_TOKENS = (
    "browser_probe_cards",
    "browser_probe_interactives",
    "browser_snapshot",
    "browser_find",
    "browser_evaluate",
)
_BROWSER_RUNTIME_TOOL_NAMES = frozenset(
    {
        "browser_batch_interact",
        "browser_page_action",
        "browser_phase",
        "browser_probe_interactives",
        "browser_probe_cards",
        "browser_custom_action",
        "browser_list_custom_actions",
        "browser_cancel_run",
        "browser_clear_cancel",
        "browser_runtime_health",
    }
)
_ACTIVE_BROWSER_RUNTIMES: WeakSet[Any] = WeakSet()
# Child stream/finalizer tasks inherit their owner's turn without retaining finished runtimes.
_BROWSER_TASK_TURNS: ContextVar[Collection[AsyncExitStack]] = ContextVar("browser_task_turns", default=())
_BROWSER_PROGRESS_TAG_RE = re.compile(
    r"<browser_progress>\s*(\{.*?\})\s*</browser_progress>",
    re.DOTALL | re.IGNORECASE,
)
_BROWSER_UNFINISHED_TOOL_INTENT_RE = re.compile(
    r"(?:"
    r"<[^>]*(?:dsml|tool[_ ]?calls?)[^>]*>"
    r"|(?:让我|我(?:将|会|需要|要))继续(?:调用|使用|执行).{0,100}"
    r"(?:工具|browser_|evaluate|probe|navigate|snapshot|batch)"
    r"|(?:let me|i(?:'ll| will| need to))\s+(?:continue|now)\s+"
    r"(?:call|calling|use|using|run).{0,100}"
    r"(?:tool|browser_|evaluate|probe|navigate|snapshot|batch)"
    r")",
    re.IGNORECASE | re.DOTALL,
)
_BROWSER_TOOL_ERROR_PREFIX_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:ability execution error|tool execution error|"
    r"workflow execution error|agent execution error|error|failed)\s*(?::|\n|$)",
    re.IGNORECASE,
)
_BROWSER_TIMEOUT_ERROR_RE = re.compile(
    r"\b(?:timed?\s*out|timeout(?:error)?|deadline\s+exceeded)\b",
    re.IGNORECASE,
)
_BROWSER_EXPLICIT_REF_RE = re.compile(
    r"""^\s*\[?\s*ref\s*=\s*["']?([^"'\]\s]+)["']?\s*\]?\s*$""",
    re.IGNORECASE,
)
_BROWSER_PAGE_STATE_TAG = "browser_page_state"
_BROWSER_SNAPSHOT_REF_RE = re.compile(
    r"""\bref\s*=\s*["']?([A-Za-z0-9_.:-]+)""",
    re.IGNORECASE,
)
_BROWSER_REF_TARGET_KEYS = frozenset(
    {
        "target",
        "startTarget",
        "endTarget",
        "ref",
        "startRef",
        "endRef",
    }
)
_BROWSER_REF_ALIAS_KEYS = {
    "ref": "target",
    "startRef": "startTarget",
    "endRef": "endTarget",
}
_BATCH_MODEL_LOCATOR_KEYS = frozenset(
    {"target_id", "ref", "selector", "role", "name", "label", "placeholder", "text", "testid"}
)
_BATCH_REGISTERED_TARGET_OPS = frozenset(
    {
        "click",
        "fill",
        "type",
        "autocomplete",
        "select_option",
        "set_checked",
        "select_visible_text",
    }
)
_BATCH_SAFE_READ_SELECTOR_OPS = frozenset({"extract_text", "extract_value"})
_BATCH_MUTATING_TARGET_OPS = frozenset(
    {"click", "fill", "type", "autocomplete", "select_option", "set_checked", "select_visible_text"}
)
_BATCH_EXPLICIT_SELECTOR_OPS = frozenset(
    {
        "wait_for_selector",
        "wait_for_first_card_title",
        "wait_for_sort_state",
        "wait_for_result_count",
        "wait_for_dom_text_change",
        "wait_for_stable",
    }
)
_BATCH_SAFE_GENERATION_REFRESH_OPS = frozenset(
    {
        "extract_text",
        "extract_value",
        "wait_for_selector",
        "wait_for_text",
        "wait_for_load_state",
        "wait_for_url",
        "wait_for_first_card_title",
        "wait_for_sort_state",
        "wait_for_result_count",
        "wait_for_dom_text_change",
        "wait_for_stable",
        "wait_for_tab",
    }
)
_SINGLE_BATCH_CONDITION_OPS = frozenset({"wait_for_text"})
_BROWSER_TERMINAL_STATUSES = frozenset({"blocked", "partial", "completed"})
_BROWSER_NON_RETRYABLE_BLOCKER_TOKENS = frozenset(
    {
        "captcha",
        "login_required",
        "permission_denied",
        "access_denied",
        "user_intervention_required",
        "payment_required",
        "security_verification",
        "task_deadline_exhausted",
        "browser_subagent_cancelled",
    }
)
_BROWSER_FIELD_ALIASES: Dict[str, tuple[str, ...]] = {
    "title": ("title", "name", "标题", "名称", "电影", "商品"),
    "url": ("url", "link", "href", "primary link", "primary_link", "链接", "网址"),
    "price": ("price", "cost", "价格", "价钱", "费用"),
    "rating": ("rating", "score", "评分"),
    "hotel_stars": ("hotel stars", "star classification", "星级"),
    "product_rating": ("product rating", "item rating", "商品评分", "宝贝评分"),
    "shop_rating": ("shop rating", "seller rating", "store rating", "店铺评分", "卖家评分"),
    "author": ("author", "creator", "writer", "作者", "博主", "发布者", "回答者"),
    "likes": ("likes", "like count", "upvotes", "点赞", "点赞数", "赞同", "赞同数", "获赞", "获赞数"),
    "favorites": ("favorites", "favourites", "bookmarks", "收藏", "收藏数"),
    "comments": ("comments", "comment count", "replies", "评论", "评论数", "回复数"),
    "shop": ("shop", "store", "merchant", "seller", "店铺", "商家", "卖家"),
    "duration": ("duration", "video length", "时长", "视频长度"),
    "views": ("views", "view count", "play count", "播放量", "观看数"),
    "exchange_rate": ("exchange rate", "conversion rate", "汇率", "兑换率"),
    "high_temperature": (
        "high temperature",
        "maximum temperature",
        "highest temperature",
        "最高温",
        "最高气温",
        "高温",
    ),
    "low_temperature": (
        "low temperature",
        "minimum temperature",
        "lowest temperature",
        "最低温",
        "最低气温",
        "低温",
    ),
    "sort_state": ("sort state", "sort order", "ordering", "排序状态", "排序方式", "排序"),
    "date": ("date", "日期", "哪天"),
    "time": ("time", "时间", "几点"),
    "address": ("address", "location", "地址", "地点"),
}
# Inferred display fields are advisory; these distinctions require typed evidence.
_BROWSER_EVALUATE_FIELD_ALIASES = {
    "article_title": "title",
    "page_title": "title",
    "product_title": "title",
    "result_title": "title",
    "author_name": "author",
    "author_raw": "author",
    "creator_name": "author",
    "profile_name": "author",
    "writer_name": "author",
    "like_count": "likes",
    "likes_count": "likes",
    "like_raw": "likes",
    "upvote_count": "likes",
    "favorite_count": "favorites",
    "favorites_count": "favorites",
    "favourite_count": "favorites",
    "bookmark_count": "favorites",
    "fav_raw": "favorites",
    "comment_count": "comments",
    "comments_count": "comments",
    "reply_count": "comments",
    "comment_raw": "comments",
    "com_raw": "comments",
    "active_tab": "sort_state",
    "active_tabs": "sort_state",
    "selected_tab": "sort_state",
    "selected_tabs": "sort_state",
    "sort_selected": "sort_state",
}
_BROWSER_CONTEXTUAL_EVALUATE_FIELD_ALIASES = frozenset(
    {
        "name",
        "profile_name",
        "active_tab",
        "active_tabs",
        "selected_tab",
        "selected_tabs",
    }
)
_BROWSER_SELECTED_SORT_LABELS = {
    "sale": "销量",
    "sales": "销量",
    "volume": "销量",
    "销量": "销量",
    "price": "价格",
    "价格": "价格",
    "latest": "最新",
    "newest": "最新",
    "最新": "最新",
    "comprehensive": "综合",
    "relevance": "综合",
    "default": "综合",
    "综合": "综合",
    "rating": "评分",
    "score": "评分",
    "评分": "评分",
}
_BROWSER_UNKNOWN_VALUE_RE = re.compile(
    r"^(?:unknown|n/?a|not available|not found|未找到|未知|暂无|未显示|不可用)$",
    re.IGNORECASE,
)
_BROWSER_ZERO_COMMENT_RE = re.compile(
    r"^(?:0|no comments?|no replies|还没有评论|暂无评论|没有评论|暂无回复|0\s*条评论)$",
    re.IGNORECASE,
)
_BROWSER_IMAGE_CAPABILITY_GUIDANCE = {
    "screenshot_tool": {
        "en": (
            "The current model can inspect image input. Use browser_take_screenshot only when "
            "pixel-level visual evidence is required and DOM probes, accessibility snapshots, "
            "or targeted evaluation cannot answer the task."
        ),
        "cn": (
            "当前模型可以理解图片输入。仅当任务需要像素级视觉证据，且 DOM 探测、无障碍快照或"
            "定向脚本无法解决时，才使用 browser_take_screenshot。"
        ),
    },
    "no_screenshot_tool": {
        "en": (
            "The current model can inspect image input, but no screenshot tool is offered in this run. "
            "Use DOM probes, accessibility snapshots, and targeted evaluation."
        ),
        "cn": "当前模型可以理解图片输入，但本次运行未提供截图工具。请使用 DOM 探测、无障碍快照和定向脚本。",
    },
    "no_image_input": {
        "en": (
            "Image input is unavailable or unverified for this run. Do not request screenshots. "
            "Use DOM probes, accessibility snapshots, and targeted evaluation instead."
        ),
        "cn": "本次运行的图片输入能力不可用或尚未确认。不要请求截图，请改用 DOM 探测、无障碍快照和定向脚本。",
    },
}
_BROWSER_PHASE_DEFINITIONS = {
    "navigation": {
        "budget": 12,
        "completion_condition": "Target URL or expected page identity is observed.",
    },
    "form": {
        "budget": 24,
        "completion_condition": "All required fields are populated and submission is evidenced.",
    },
    "filtering": {
        "budget": 20,
        "completion_condition": "Requested filter/sort state and changed results are observed.",
    },
    "extraction": {
        "budget": 20,
        "completion_condition": "One structured result contains every requested field.",
    },
}


def canonicalize_playwright_tool_name(tool_name: str) -> str:
    """Normalize the common Playwright MCP server/tool separator spelling."""
    value = str(tool_name or "")
    return re.sub(
        r"(playwright[-_]official)-browser_",
        r"\1_browser_",
        value,
        flags=re.IGNORECASE,
    )


def _contains_any_token(value: str, tokens: Iterable[str]) -> bool:
    for token in tokens:
        if token in value:
            return True
    return False


def _model_failure_diagnostic_text(exception: Exception | None) -> str:
    """Collect diagnostic text that may be hidden behind a localized user message."""
    parts: list[str] = []
    current: BaseException | None = exception
    visited: set[int] = set()
    while isinstance(current, BaseException) and id(current) not in visited:
        visited.add(id(current))
        parts.append(str(current))
        template = getattr(current, "_template_message", None)
        if isinstance(template, str) and template:
            parts.append(template)
        params = getattr(current, "params", None)
        if isinstance(params, dict):
            error_msg = params.get("error_msg")
            if error_msg:
                parts.append(str(error_msg))
        message = getattr(current, "message", None)
        if isinstance(message, str) and message:
            parts.append(message)
        cause = getattr(current, "cause", None)
        if not isinstance(cause, BaseException):
            cause = current.__cause__
        current = cause if isinstance(cause, BaseException) else None
    return "\n".join(parts)


def _has_non_empty_mapping_value(
    value: Dict[str, Any],
    keys: Iterable[str],
) -> bool:
    for key in keys:
        if value.get(key) not in (None, ""):
            return True
    return False


def _copy_non_none_values(
    value: Dict[str, Any],
    keys: Iterable[str],
) -> Dict[str, Any]:
    copied: Dict[str, Any] = {}
    for key in keys:
        item = value.get(key)
        if item is not None:
            copied[key] = item
    return copied


class BrowserAgentRuntime:
    """Runtime kernel for browser lifecycle and deterministic helper actions."""

    task_tool_scope: Callable[[], AbstractContextManager[None]] | None = None

    def __init__(
        self,
        provider: str,
        api_key: str,
        api_base: str,
        model_name: str,
        mcp_cfg: McpServerConfig,
        guardrails: BrowserRunGuardrails,
        instance: Optional[BrowserInstanceConfig] = None,
        allowed_tool_names: Optional[Iterable[str]] = None,
        api_mode: str | None = None,
    ) -> None:
        ensure_browser_runtime_client_patch()
        self._instance = instance
        resolved_allowed_tool_names = (
            CORE_BROWSER_TOOL_NAMES if allowed_tool_names is None else tuple(dict.fromkeys(allowed_tool_names))
        )
        self._service = BrowserService(
            provider=provider,
            api_key=api_key,
            api_base=api_base,
            model_name=model_name,
            mcp_cfg=mcp_cfg,
            guardrails=guardrails,
            instance=instance,
            allowed_tool_names=resolved_allowed_tool_names,
            api_mode=api_mode,
        )
        self._browser_custom_action_tool = None
        self._browser_list_actions_tool = None
        self._controller: BaseController = ActionController()
        self._code_executor = None
        self._browser_probe_interactives_tool = None
        self._browser_probe_cards_tool = None
        self._browser_batch_interact_tool = None
        self._page_state = BrowserPageState()
        self._page_generation = self._page_state.generation
        self._reference_generations = self._page_state.reference_generations
        self._selector_primary_links = self._page_state.selector_primary_links
        self._last_observed_url = ""
        self._semantic_state_tracker = SemanticStateTracker()
        self._task_turn = None
        self._post_observation: Optional[Dict[str, Any]] = None
        _ACTIVE_BROWSER_RUNTIMES.add(self)

    @property
    def service(self) -> BrowserService:
        return self._service

    @property
    def browser_custom_action_tool(self) -> Any:
        return self._browser_custom_action_tool

    @property
    def browser_list_actions_tool(self) -> Any:
        return self._browser_list_actions_tool

    @property
    def browser_probe_interactives_tool(self) -> Any:
        return self._browser_probe_interactives_tool

    @property
    def browser_probe_cards_tool(self) -> Any:
        return self._browser_probe_cards_tool

    @property
    def browser_batch_interact_tool(self) -> Any:
        return self._browser_batch_interact_tool

    @property
    def controller(self) -> BaseController:
        return self._controller

    @property
    def code_executor(self) -> Any:
        return self._code_executor

    def ensure_page_state(self) -> BrowserPageState:
        """Create PageState lazily for compatibility with lightweight test runtimes."""
        page_state = getattr(self, "_page_state", None)
        if isinstance(page_state, BrowserPageState):
            return page_state
        page_state = BrowserPageState(
            generation=int(getattr(self, "_page_generation", 0) or 0),
        )
        page_state.reference_generations.update(getattr(self, "_reference_generations", {}) or {})
        page_state.selector_primary_links.update(getattr(self, "_selector_primary_links", {}) or {})
        self._page_state = page_state
        self._reference_generations = page_state.reference_generations
        self._selector_primary_links = page_state.selector_primary_links
        return page_state

    @property
    def page_id(self) -> str:
        return self.ensure_page_state().page_id

    @property
    def generation_id(self) -> str:
        return self.ensure_page_state().generation_id

    def export_page_state(self) -> Dict[str, Any]:
        return self.ensure_page_state().export()

    def set_task_requested_fields(self, fields: Iterable[str]) -> None:
        """Keep PageState projection scoped to fields requested by this task."""

        self.ensure_page_state().set_requested_fields(fields)

    def resolve_model_target_id(self, target_id: str) -> BrowserTarget:
        """Resolve or safely refresh a runtime-owned model target."""

        page_state = self.ensure_page_state()
        normalized = str(target_id or "").strip()
        target = page_state.get_target(normalized)
        if target is None:
            raise ValueError(
                f"Unknown PageState target_id {normalized}; current generation is "
                f"{page_state.generation_id}."
            )
        if target.generation != page_state.generation:
            target = page_state.get_target(page_state.refresh_target_id(normalized))
        if target is None:
            raise ValueError(
                f"PageState target_id {normalized} could not be refreshed in "
                f"{page_state.generation_id}."
            )
        return target

    def target_recovery_state(self, target_id: str) -> Dict[str, Any]:
        """Return bounded current-generation recovery details for one target."""

        page_state = self.ensure_page_state()
        return {
            "current_generation": page_state.generation_id,
            "candidate_fresh_targets": page_state.recovery_candidates(target_id, limit=5),
        }

    def _advance_page_generation(self) -> None:
        page_state = self.ensure_page_state()
        page_state.advance()
        self._page_generation = page_state.generation

    def observe_page_url(self, url: Any, *, force_navigation: bool = False) -> None:
        normalized = str(url or "").strip()
        changed = bool(
            normalized
            and (
                (self._last_observed_url and not same_page_url(normalized, self._last_observed_url))
                or (not self._last_observed_url and bool(self._reference_generations))
            )
        )
        if force_navigation or changed:
            self._advance_page_generation()
        self.ensure_page_state().observe(url=normalized)
        if normalized:
            self._last_observed_url = normalized

    @classmethod
    def extract_result_url(cls, value: Any) -> str:
        return cls.extract_result_page(value).get("url", "")

    @classmethod
    def extract_result_page(cls, value: Any) -> Dict[str, str]:
        """Decode one current-page record; never pair metadata from different tabs."""
        if isinstance(value, dict):
            if value.get("url"):
                return {"url": str(value.get("url")), "title": str(value.get("title") or "")}
            for key in ("result", "content", "text", "page", "page_state"):
                resolved = cls.extract_result_page(value.get(key))
                if resolved:
                    return resolved
        elif isinstance(value, (list, tuple)):
            for nested in value:
                resolved = cls.extract_result_page(nested)
                if resolved:
                    return resolved
        elif isinstance(value, str):
            current_tab = re.search(
                r"^\s*-\s*\d+:\s*\(current\)\s*\[(.*?)\]\((https?://[^\r\n]+)\)\s*$",
                value, re.MULTILINE,
            )
            if current_tab:
                return {"url": current_tab.group(2), "title": current_tab.group(1)}
            match = re.search(
                r"^\s*(?:-\s+)?Page\s+URL\s*:\s*(https?://[^\s<>\"]+)",
                value,
                re.IGNORECASE | re.MULTILINE,
            )
            if match is not None:
                title = re.search(r"^\s*(?:-\s+)?Page\s+Title\s*:\s*([^\r\n]+)",
                                  value, re.IGNORECASE | re.MULTILINE)
                return {"url": match.group(1).rstrip(".,;)"), "title": title.group(1).strip() if title else ""}
        return {}

    @classmethod
    def extract_result_title(cls, value: Any) -> str:
        """Extract the current page title from structured or native MCP results."""
        return cls.extract_result_page(value).get("title", "")

    @classmethod
    def classify_tool_result(cls, value: Any) -> Dict[str, Any]:
        """Return one normalized success/error view for every tool transport."""

        nested = value
        explicit_failure = bool(
            getattr(value, "success", None) is False
            or getattr(value, "isError", getattr(value, "is_error", None)) is True
        )
        denied = False
        error_text = str(getattr(value, "error", "") or "").strip() if explicit_failure else ""
        data = getattr(value, "data", None)
        if data is not None:
            nested = data

        if isinstance(nested, dict):
            mapping_failure, denied, mapping_error = cls._classify_mapping_tool_result(nested)
            explicit_failure = explicit_failure or mapping_failure
            error_text = mapping_error or error_text
        elif isinstance(nested, str):
            stripped = nested.strip()
            try:
                parsed = json.loads(stripped)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                parsed_outcome = cls.classify_tool_result(parsed)
                explicit_failure = explicit_failure or not parsed_outcome["success"]
                denied = denied or parsed_outcome["denied"]
                error_text = error_text or str(parsed_outcome["error"] or "")
            elif _BROWSER_TOOL_ERROR_PREFIX_RE.match(stripped):
                explicit_failure = True
                error_text = stripped

        timed_out = bool(error_text and _BROWSER_TIMEOUT_ERROR_RE.search(error_text))
        return {
            "success": not explicit_failure,
            "error": error_text[:2_000],
            "denied": denied,
            "timed_out": timed_out,
        }

    @staticmethod
    def _classify_mapping_tool_result(value: Dict[str, Any]) -> tuple[bool, bool, str]:
        status = str(value.get("status") or "").strip().lower()
        denied = value.get("denied") is True or status == "denied"
        nested_error = value.get("error")
        if isinstance(nested_error, dict):
            nested_error = nested_error.get("message") or nested_error.get("code")
        error_text = str(nested_error or "").strip()
        failure = bool(
            value.get("ok") is False
            or value.get("success") is False
            or value.get("isError") is True
            or value.get("is_error") is True
            or error_text
            or status in {"error", "failed", "failure", "partial", "denied", "timeout", "timed_out"}
        )
        for step in value.get("steps") or []:
            if not isinstance(step, dict):
                continue
            step_status = str(step.get("status") or "").strip().lower()
            if step.get("ok") is not False and step_status not in {
                "error",
                "failed",
                "failure",
                "timeout",
                "timed_out",
            }:
                continue
            failure = True
            error_text = error_text or str(step.get("error") or f"batch step {step.get('index')} failed").strip()
            break
        if not failure and isinstance(value.get("content"), list):
            for item in value["content"]:
                if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                    continue
                if _BROWSER_TOOL_ERROR_PREFIX_RE.match(item["text"]):
                    return True, denied, item["text"].strip()
        for key in ("result", "data"):
            if isinstance(value.get(key), (dict, str)):
                nested = BrowserAgentRuntime.classify_tool_result(value[key])
                if not nested["success"]:
                    return True, denied or nested["denied"], error_text or nested["error"]
        return failure, denied, error_text

    @classmethod
    def tool_result_succeeded(cls, value: Any) -> bool:
        return bool(cls.classify_tool_result(value)["success"])

    def _register_snapshot_refs(self, value: Any, *, replace: bool = False) -> None:
        page_state = self.ensure_page_state()
        registered = page_state.replace_ax_snapshot(value) if replace else page_state.register_ax_snapshot(value)
        if registered:
            return
        # Preserve ref-only snapshots that do not follow the normal AX line shape.
        text = value if isinstance(value, str) else str(value)
        for ref_value in _BROWSER_SNAPSHOT_REF_RE.findall(text):
            page_state.reference_generations[str(ref_value)] = page_state.generation

    def validate_reference_values(self, values: Iterable[str]) -> None:
        page_state = self.ensure_page_state()
        stale_values: set[str] = set()
        for ref_value in values:
            ref_generation = page_state.reference_generations.get(ref_value)
            if ref_generation is not None and ref_generation != page_state.generation:
                stale_values.add(ref_value)
        stale = sorted(stale_values)
        if stale:
            raise ValueError(
                "browser_observation_stale: reference; "
                "Stale browser snapshot reference(s) "
                f"{', '.join(stale)} belong to an older page generation. "
                "Call browser_snapshot again and use refs from "
                f"generation {self.generation_id}."
            )

    def record_tool_reference_state(
        self,
        *,
        tool_name: str,
        tool_args: Any,
        tool_result: Any,
    ) -> None:
        normalized_name = str(tool_name or "").strip().lower()
        if normalized_name.endswith(("browser_recall_offload", "browser_runtime_health",
                                     "browser_list_custom_actions")):
            return  # Saved text may contain an old URL/AX tree; it is never a live page capture.
        if not self.tool_result_succeeded(tool_result):
            return
        metadata = tool_result
        if "browser_evaluate" in normalized_name and isinstance(tool_result, dict):
            # Evaluated business data can contain url/title without navigating.
            metadata = {
                key: tool_result[key] for key in ("page", "page_state", "content", "text") if key in tool_result
            }
            if isinstance(tool_result.get("result"), str):
                metadata["result"] = tool_result["result"]
        page_metadata = self.extract_result_page(metadata)
        result_url = page_metadata.get("url", "")
        result_title = page_metadata.get("title", "")
        navigation_like = _contains_any_token(
            normalized_name,
            ("browser_navigate", "browser_navigate_back", "browser_tabs"),
        )
        if "browser_tabs" in normalized_name and isinstance(tool_args, dict):
            navigation_like = str(tool_args.get("action") or "").lower() in {
                "new",
                "select",
                "close",
            }
        self.observe_page_url(result_url, force_navigation=navigation_like)
        self.ensure_page_state().observe(url=result_url, title=result_title)
        if "browser_snapshot" in normalized_name or "browser_find" in normalized_name:
            self._register_snapshot_refs(tool_result)

    def _annotate_probe_generation(self, value: Any) -> None:
        if isinstance(value, dict):
            if "selector_hint" in value or "generation_id" in value:
                value["generation_id"] = self.generation_id
            for nested in value.values():
                self._annotate_probe_generation(nested)
        elif isinstance(value, list):
            for nested in value:
                self._annotate_probe_generation(nested)

    def register_card_primary_links(self, result: Dict[str, Any]) -> None:
        page_state = self.ensure_page_state()
        cards = result.get("cards")
        if not isinstance(cards, list):
            return
        for card in cards:
            if not isinstance(card, dict):
                continue
            href = navigation_destination(
                card.get("primary_link") or card.get("href"), page_state.url,
                role=str(card.get("role") or ""), kind=str(card.get("kind") or ""),
            )
            if card.get("recommended_action") == "click":
                href = ""
            if not href:
                continue
            for key in ("selector_hint", "primary_link_selector_hint"):
                selector = str(card.get(key) or "").strip()
                if selector:
                    page_state.selector_primary_links[selector] = (
                        page_state.generation,
                        href,
                    )

    def resolve_primary_link(self, tool_args: Any) -> str:
        if isinstance(tool_args, str):
            try:
                parsed = json.loads(tool_args)
            except ValueError:
                return ""
        else:
            parsed = tool_args
        if not isinstance(parsed, dict):
            return ""
        target_id = str(parsed.get("target_id") or parsed.get("target") or "").strip()
        if target_id.startswith("t_g"):
            try:
                target = self.resolve_model_target_id(target_id)
            except ValueError:
                target = None
            if target is not None:
                return target.navigation_url
        explicit = str(parsed.get("primary_link") or parsed.get("href") or parsed.get("url") or "").strip()
        if explicit:
            return navigation_destination(explicit, self.ensure_page_state().url)
        for key in ("selector", "target"):
            selector = str(parsed.get(key) or "").strip()
            generation_and_href = self._selector_primary_links.get(selector)
            if generation_and_href and generation_and_href[0] == self.ensure_page_state().generation:
                return generation_and_href[1]
        return ""

    @staticmethod
    def _register_runtime_tool(tool_obj: Any, *, tool_name: str) -> None:
        add_result = Runner.resource_mgr.add_tool(tool_obj, tag="agent.playwright.runtime")
        if add_result is None or getattr(add_result, "is_ok", lambda: False)():
            return
        error_value = getattr(add_result, "value", add_result)
        if "already exist" in str(error_value):
            return
        raise RuntimeError(f"Failed to register {tool_name} tool: {error_value}")

    async def cancel_run(self, session_id: str, request_id: Optional[str] = None) -> Dict[str, Any]:
        await self._service.request_cancel(session_id=session_id, request_id=request_id)
        return {
            "ok": True,
            "session_id": session_id,
            "request_id": request_id,
            "error": None,
        }

    async def clear_cancel(self, session_id: str, request_id: Optional[str] = None) -> Dict[str, Any]:
        await self._service.clear_cancel(session_id=session_id, request_id=request_id)
        return {
            "ok": True,
            "session_id": session_id,
            "request_id": request_id,
            "error": None,
        }

    def _playwright_client_lookup_keys(self) -> list[str]:
        """Return likely registry keys for the active Playwright MCP client."""
        server_id = str(getattr(self._service.mcp_cfg, "server_id", "") or "").strip()
        server_name = str(getattr(self._service.mcp_cfg, "server_name", "") or "").strip()

        candidates = [
            server_id,
            server_name,
            server_id.replace("-", "_"),
            server_id.replace("_", "-"),
            server_name.replace("-", "_"),
            server_name.replace("_", "-"),
        ]

        # Common IDs seen in the direct Playwright runtime path. Skipped for a
        # keyed instance so its lookup never resolves the legacy/unkeyed client.
        if not (self._instance and self._instance.key):
            candidates.extend(
                [
                    "playwright_official_stdio",
                    "playwright-official",
                    "playwright",
                ]
            )

        result: list[str] = []
        seen: set[str] = set()
        for item in candidates:
            if item and item not in seen:
                seen.add(item)
                result.append(item)
        return result

    @staticmethod
    def unwrap_mcp_text_result(raw: Any) -> Any:
        """Extract text payload from common MCP tool-result shapes."""
        if isinstance(raw, dict):
            if raw.get("__browser_compact_rpc__") is True:
                return BrowserAgentRuntime.unwrap_mcp_text_result(raw.get("payload"))

            content = raw.get("content")
            if isinstance(content, list):
                texts: list[str] = []
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        texts.append(str(item.get("text") or ""))
                if texts:
                    return "\n".join(texts)

            if "result" in raw:
                return raw.get("result")

            if "text" in raw:
                return raw.get("text")

            if "data" in raw:
                return raw.get("data")

        return raw

    @classmethod
    def _compact_run_code_payload(cls, payload: Any) -> Any:
        """Keep the JSON result and discard generic run-code page-state text."""
        parsed = decode_mcp_result(payload)
        if isinstance(parsed, (dict, list)):
            return json.dumps(
                parsed,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        return payload

    async def resolve_playwright_tool(self, tool_name: str) -> Any:
        """Resolve a registered Playwright MCP tool through Runner.resource_mgr."""
        server_id = str(getattr(self._service.mcp_cfg, "server_id", "") or "").strip()
        server_name = str(getattr(self._service.mcp_cfg, "server_name", "") or "").strip()

        # When this runtime is bound to a specific browser identity, the cfg
        # server_id is already unique; the generic fallbacks below could resolve
        # the legacy/unkeyed server, so they are skipped to keep isolation.
        keyed = bool(self._instance and self._instance.key)

        server_id_candidates = [
            server_id,
            server_id.replace("-", "_"),
            server_id.replace("_", "-"),
        ]
        if not keyed:
            server_id_candidates += [
                "playwright_official_stdio",
                "playwright-official-stdio",
                "playwright",
            ]

        server_name_candidates = [
            server_name,
            server_name.replace("-", "_"),
            server_name.replace("_", "-"),
        ]
        if not keyed:
            server_name_candidates += [
                "playwright-official",
                "playwright_official",
                "playwright",
            ]

        def _first_tool(value: Any) -> Any:
            if isinstance(value, list):
                return next((item for item in value if item is not None), None)
            return value

        tried: list[str] = []

        for candidate in server_id_candidates:
            if not candidate:
                continue

            tried.append(f"server_id={candidate}")

            tool = None
            try:
                tool = await Runner.resource_mgr.get_mcp_tool(
                    name=tool_name,
                    server_id=candidate,
                    skip_if_tag_not_exists=True,
                    ignore_exception=True,
                )
                tool = _first_tool(tool)
            except Exception:
                logger.debug(
                    "Failed to resolve MCP tool %s using server_id=%s",
                    tool_name,
                    candidate,
                    exc_info=True,
                )

            if tool is not None:
                return tool

        for candidate in server_name_candidates:
            if not candidate:
                continue

            tried.append(f"server_name={candidate}")

            tool = None
            try:
                tool = await Runner.resource_mgr.get_mcp_tool(
                    name=tool_name,
                    server_name=candidate,
                    skip_if_tag_not_exists=True,
                    ignore_exception=True,
                )
                tool = _first_tool(tool)
            except Exception:
                logger.debug(
                    "Failed to resolve MCP tool %s using server_name=%s",
                    tool_name,
                    candidate,
                    exc_info=True,
                )

            if tool is not None:
                return tool

        raise RuntimeError(f"Registered Playwright MCP tool not found: {tool_name}. Tried {', '.join(tried)}")

    async def resolve_playwright_run_code_tool(self) -> tuple[Any, str]:
        """Resolve browser_run_code_unsafe, with browser_run_code as compatibility fallback."""
        try:
            return await self.resolve_playwright_tool("browser_run_code_unsafe"), "browser_run_code_unsafe"
        except RuntimeError:
            logger.debug(
                "browser_run_code_unsafe is unavailable; falling back to browser_run_code",
                exc_info=True,
            )

        return await self.resolve_playwright_tool("browser_run_code"), "browser_run_code"

    async def call_playwright_run_code_unsafe(self, js_code: str) -> Any:
        """Execute a compact runtime RPC over the registered Playwright transport."""
        total_started_at = time.perf_counter()
        resolution_started_at = time.perf_counter()
        tool, tool_name = await self.resolve_playwright_run_code_tool()
        resolution_elapsed_ms = int(max(0.0, (time.perf_counter() - resolution_started_at) * 1000))

        invoke_started_at = time.perf_counter()
        result = await tool.invoke({"code": js_code})
        invoke_elapsed_ms = int(max(0.0, (time.perf_counter() - invoke_started_at) * 1000))

        success = getattr(result, "success", None)
        if success is False:
            error = str(getattr(result, "error", "") or "").strip()
            raise RuntimeError(error or f"{tool_name} failed")

        data = getattr(result, "data", None)
        if data is not None:
            payload = data
        else:
            payload = result
        transport_response_size_bytes = len(str(payload).encode("utf-8", "ignore"))
        compact_payload = self._compact_run_code_payload(payload)
        return {
            "__browser_compact_rpc__": True,
            "payload": compact_payload,
            "rpc_metrics": {
                "tool_name": tool_name,
                "tool_resolution_elapsed_ms": resolution_elapsed_ms,
                "transport_invoke_elapsed_ms": invoke_elapsed_ms,
                "rpc_total_elapsed_ms": int(max(0.0, (time.perf_counter() - total_started_at) * 1000)),
                "script_size_bytes": len(js_code.encode("utf-8", "ignore")),
                "transport_response_size_bytes": transport_response_size_bytes,
                "response_size_bytes": len(str(compact_payload).encode("utf-8", "ignore")),
            },
        }

    def registered_playwright_tool_names(self) -> set[str]:
        """Read the existing registry for this browser identity, without another RPC/cache."""
        server_id = str(self._service.mcp_cfg.server_id or "").strip()
        if not server_id:
            return set()
        names = set()
        for tool_id in Runner.resource_mgr.get_mcp_tool_ids(server_id):
            tool = Runner.resource_mgr.get_tool(tool_id)
            if tool is not None:
                names.add(tool.card.name)
        return names

    async def call_playwright_tool(
        self, tool_name: str, inputs: Dict[str, Any], *, resolved_tool: Any = None,
    ) -> Any:
        """Invoke a registered tool; callers may resolve it before marking dispatch."""
        tool = resolved_tool if resolved_tool is not None else await self.resolve_playwright_tool(tool_name)
        result = await tool.invoke(inputs)

        success = getattr(result, "success", None)
        if success is False:
            error = str(getattr(result, "error", "") or "").strip()
            raise RuntimeError(error or f"{tool_name} failed")

        data = getattr(result, "data", None)
        if data is not None:
            return data
        return result

    async def ensure_runtime_ready(self) -> None:
        _ACTIVE_BROWSER_RUNTIMES.add(self)
        await self._service.ensure_runtime_ready()
        if self._code_executor is not None:
            return

        async def _direct_code_executor(js_code: str):
            if execution_journal.active_policy_call("browser_batch_interact"):
                return await self.call_fixed_with_observation(js_code)
            return await self.call_playwright_run_code_unsafe(js_code)

        self._code_executor = _direct_code_executor
        self._controller.bind_code_executor(_direct_code_executor)
        self._controller.register_builtin_actions()

    async def capture_browser_state(
        self, *, action_group_id: str = "", include_decision: bool = False
    ) -> Dict[str, Any]:
        """Capture a fresh, non-cached browser observation for the next model call."""
        await self.ensure_runtime_ready()
        if include_decision and self._has_post_observation():
            return await self.capture_reconciliation_browser_state(
                action_group_id=action_group_id, include_decision=True,
            )

        dom = ""
        dom_error = None
        snapshot_captured = False
        snapshot_audit: Dict[str, Any] = {}
        try:
            raw_snapshot = await self.call_playwright_tool("browser_snapshot", {})
            raw_snapshot = self.unwrap_mcp_text_result(raw_snapshot)
            snapshot_audit = write_browser_agent_audit_artifact("ax_snapshot", raw_snapshot)
            snapshot_captured = True
            dom = decode_ax_text(raw_snapshot)
        except Exception as exc:
            dom_error = f"browser_snapshot failed: {exc}"
            logger.warning(
                "[BrowserAgentRuntime] current DOM snapshot capture failed: %s",
                exc,
                exc_info=True,
            )

        if include_decision:
            metadata, metadata_error = await self.capture_browser_metadata(include_decision=True)
        else:
            metadata, metadata_error = await self.capture_browser_metadata()

        self.observe_page_url(metadata.get("url"))
        self.ensure_page_state().observe(title=metadata.get("title"))
        self._invalidate_changed_listing(metadata)
        if snapshot_captured:
            self._register_snapshot_refs(dom, replace=True)
        decision_probe = metadata.pop("decision_probe", None)
        if include_decision:
            self.ensure_page_state().decision_snapshot = {}
            if (isinstance(decision_probe, dict) and decision_probe.get("ok") is True
                    and decision_probe.get("url") == metadata.get("url")):
                self.ensure_page_state().register_interactives(decision_probe)
        page_state = self.export_page_state()

        errors = [error for error in (dom_error, metadata_error) if error]
        semantic_state = metadata.get("semantic_state")
        if not isinstance(semantic_state, dict):
            semantic_state = {}
        semantic_state.update(
            {
                "url": metadata.get("url") or "",
                "field_coverage": sorted(self.ensure_page_state().field_coverage),
            }
        )
        semantic_tracker = self._ensure_semantic_state_tracker()
        if metadata_error:
            semantic_progress = semantic_tracker.latest
            semantic_progress.update(
                {
                    "progress": "unknown",
                    "observable_progress": False,
                    "capture_error": metadata_error,
                }
            )
        else:
            semantic_progress = semantic_tracker.observe(
                semantic_state,
                action_group_id=action_group_id,
            )
        semantic_state = self._with_semantic_provenance(
            semantic_progress,
            fallback_state=semantic_state,
        )
        return {
            "ok": not errors,
            "error": "; ".join(errors) or None,
            "url": metadata.get("url") or "",
            "title": metadata.get("title") or "",
            "tabs": metadata.get("tabs") or [],
            "page_position": metadata.get("page_position") or {},
            "semantic_state": semantic_state,
            "semantic_progress": semantic_progress,
            "field_coverage": semantic_state.get("field_coverage") or [],
            "page_state": page_state,
            "dom": await self.project_native_observation(dom, "browser_snapshot"),
            "dom_error": dom_error,
            "audit": {"ax_snapshot": snapshot_audit} if snapshot_audit else {},
            "decision_observation": self.ensure_page_state().export_decision_observation() if include_decision else {},
        }

    def _invalidate_changed_listing(self, metadata: Dict[str, Any]) -> None:
        current = metadata.get("semantic_state") or {}
        page = self.ensure_page_state()
        # Reuse only while the already acquired live view agrees; no extra probe RPC.
        read_view = {k: metadata.get(k) for k in ("url", "page_position")}
        read_fields = ("form_values", "selected_filters", "first_card_title", "result_count")
        read_view["semantic"] = {key: current.get(key) for key in read_fields}
        cached = page.card_probe_cache
        if cached and cached.get("view") != read_view:
            page.card_probe_cache = {}
        elif cached:
            cached["view"] = copy.deepcopy(read_view)
        before = page.observed_selected_filters
        if before is None:
            before = self._ensure_semantic_state_tracker().current_state.get("selected_filters")
        after = current.get("selected_filters")
        if before is not None and after is not None and before != after:
            page.invalidate_listing(advance_revision=not page.pending_interaction)
        # This is the first observed state after admission. A later independent
        # change gets a new revision even if its URL does not change.
        if after is not None:
            page.observed_selected_filters = copy.deepcopy(after)
        page.pending_interaction = False
        page.observation_metadata = {k: metadata.get(k) for k in ("url", "title", "tabs", "page_position")}
        page.observation_metadata["read_view"] = read_view

    async def project_native_observation(self, text: str, tool_name: str) -> str:
        """Keep native AX useful; persist the original before selecting an excerpt."""
        if len(text) <= 6000:
            return text
        persist = getattr(self, "persist_observation", None)
        if not callable(persist):
            return text
        try:
            handle = await persist(text, tool_name)
        except (OSError, ValueError) as exc:
            logger.warning("Browser native observation recall unavailable: %s", exc)
            return text
        lines = text.splitlines()
        controls = []
        for index, line in enumerate(lines):
            if re.search(r"- (?:textbox|searchbox|combobox|button|tab|radio|checkbox)\b", line):
                controls.append(index)
        headings = [index for index, line in enumerate(lines) if re.search(r"- heading\b", line)]
        priority = controls + list(range(min(8, len(lines)))) + headings
        for index in controls + headings:
            priority.extend(range(max(0, index - 1), min(len(lines), index + 2)))
        priority.extend(range(len(lines)))
        indices: set[int] = set()
        size = 0
        for index in priority:
            if index not in indices and size + len(lines[index]) + 1 <= 6000:
                indices.add(index)
                size += len(lines[index]) + 1
        excerpt = "\n".join(lines[index] for index in sorted(indices))
        return f'{excerpt}\n<persisted-output handle="{handle}">Native AX; recall for omitted text.</persisted-output>'

    async def capture_reconciliation_browser_state(self, *, action_group_id: str,
                                                   include_decision: bool = False) -> Dict[str, Any]:
        """Reconcile an ambiguous mutation without capturing a full AX snapshot."""

        await self.ensure_runtime_ready()
        decision_kwargs = {"include_decision": True} if include_decision else {}
        metadata, metadata_error = await self.capture_browser_metadata(**decision_kwargs)
        self.observe_page_url(metadata.get("url"))
        self.ensure_page_state().observe(title=metadata.get("title"))
        self._invalidate_changed_listing(metadata)
        decision_probe = metadata.pop("decision_probe", None)
        if include_decision:
            self.ensure_page_state().decision_snapshot = {}
            if (isinstance(decision_probe, dict) and decision_probe.get("ok") is True
                    and decision_probe.get("url") == metadata.get("url")):
                self.ensure_page_state().register_interactives(decision_probe)
        page_state = self.export_page_state()
        semantic_state = metadata.get("semantic_state")
        if not isinstance(semantic_state, dict):
            semantic_state = {}
        semantic_state.update(
            {
                "url": metadata.get("url") or page_state.get("url") or "",
                "field_coverage": page_state.get("field_coverage") or [],
            }
        )
        tracker = self._ensure_semantic_state_tracker()
        if metadata_error:
            semantic_progress = tracker.latest
            semantic_progress.update(
                {
                    "progress": "unknown",
                    "observable_progress": False,
                    "capture_error": metadata_error,
                }
            )
        else:
            semantic_progress = tracker.observe(semantic_state, action_group_id=action_group_id)
        semantic_state = self._with_semantic_provenance(
            semantic_progress,
            fallback_state=semantic_state,
        )
        return {
            "ok": not metadata_error,
            "error": metadata_error,
            "url": metadata.get("url") or page_state.get("url") or "",
            "title": metadata.get("title") or page_state.get("title") or "",
            "tabs": metadata.get("tabs") or [],
            "page_position": metadata.get("page_position") or {},
            "semantic_state": semantic_state,
            "semantic_progress": semantic_progress,
            "field_coverage": semantic_state.get("field_coverage") or [],
            "page_state": page_state,
            "dom": "",
            "dom_error": None,
            "reconciliation_only": True,
            "capture_source": metadata.get("capture_source", "reconciliation_rpc"),
            "decision_observation": self.ensure_page_state().export_decision_observation() if include_decision else {},
        }

    async def capture_compact_browser_state(self, *, action_group_id: str) -> Dict[str, Any]:
        """Merge completed read-only observations without another browser round trip."""
        if self._has_post_observation():
            return await self.capture_reconciliation_browser_state(
                action_group_id=action_group_id, include_decision=True,
            )
        observation_error = ""
        policy_config = getattr(getattr(self, "decision_policy", None), "decision_config", None)
        snapshot = self.ensure_page_state().decision_snapshot
        needs_decision = getattr(policy_config, "mode", "llm") in {"hybrid", "shadow"} or snapshot.get("invalidated")
        needs_repair = needs_decision and (
            not snapshot.get("capture_id") or snapshot.get("url") != self.ensure_page_state().url
        )
        if needs_repair:
            # Repair missing or explicitly invalidated data once, using the existing metadata path.
            # The primary tool receipt is already committed; never replay it or fetch full AX.
            try:
                async with asyncio.timeout(2):
                    repaired = await self.capture_reconciliation_browser_state(
                        action_group_id=action_group_id, include_decision=True,
                    )
                repaired["capture_source"] = "decision_repair_rpc"
                if not repaired.get("decision_observation", {}).get("capture_id"):
                    repaired["decision_observation_error"] = "decision_repair_missing_snapshot"
                return repaired
            except Exception as exc:
                observation_error = f"decision_repair_{type(exc).__name__}"
                self.ensure_page_state().decision_snapshot = {"invalidated": observation_error}
                browser_agent_log_info("[BROWSER_TIMING] %s", json.dumps({
                    "component": "observation", "capture_mode": "decision_repair_rpc",
                    "action_group_id": action_group_id, "success": False, "error": observation_error,
                }))
        page_state = self.export_page_state()
        semantic_tracker = self._ensure_semantic_state_tracker()
        semantic_state = semantic_tracker.current_state
        semantic_state.update(
            {
                "url": page_state.get("url") or semantic_state.get("url") or "",
                "field_coverage": page_state.get("field_coverage") or semantic_state.get("field_coverage") or [],
            }
        )
        semantic_progress = semantic_tracker.observe(
            semantic_state,
            action_group_id=action_group_id,
        )
        semantic_state = self._with_semantic_provenance(
            semantic_progress,
            fallback_state=semantic_state,
        )
        return {
            "ok": True,
            "error": None,
            "url": page_state.get("url") or "",
            "title": page_state.get("title") or "",
            "tabs": self.ensure_page_state().observation_metadata.get("tabs") or [],
            "page_position": self.ensure_page_state().observation_metadata.get("page_position") or {},
            "semantic_state": semantic_state,
            "semantic_progress": semantic_progress,
            "field_coverage": semantic_state["field_coverage"],
            "page_state": page_state,
            "dom": "",
            "dom_error": None,
            "decision_observation": self.ensure_page_state().export_decision_observation(),
            "decision_observation_error": observation_error,
        }

    def _with_semantic_provenance(
        self,
        semantic_progress: Dict[str, Any],
        *,
        fallback_state: Dict[str, Any],
    ) -> Dict[str, Any]:
        tracked_state = semantic_progress.get("semantic_state")
        semantic_state = dict(tracked_state) if isinstance(tracked_state, dict) else dict(fallback_state)
        semantic_state["generation_id"] = self.generation_id
        semantic_progress["semantic_state"] = semantic_state
        return semantic_state

    async def capture_browser_metadata(
        self, *, include_decision: bool = False
    ) -> tuple[Dict[str, Any], Optional[str]]:
        """Capture the bounded metadata used for semantic reconciliation."""
        if include_decision and self._has_post_observation():
            metadata = self._post_observation["metadata"]
            self._post_observation = None
            return {**copy.deepcopy(metadata), "capture_source": "post_action_rpc"}, None
        try:
            decision_probe = ""
            if include_decision:
                decision_probe = build_interactive_probe_js(
                    max_items=100,
                    generation_id=self.generation_id, decision_mode=True,
                    intent=getattr(getattr(self, "decision_policy", None), "current_intent", ""),
                    site_profiles=site_profiles_for_url(self.ensure_page_state().url),
                )
            raw_metadata = await self.call_playwright_run_code_unsafe(
                build_browser_state_metadata_js(decision_probe=decision_probe)
            )
            raw_metadata = self.unwrap_mcp_text_result(raw_metadata)
            metadata = extract_json_object(raw_metadata)
            if not metadata:
                return {}, "Could not parse browser state metadata result JSON"
            if metadata.get("ok") is False:
                return metadata, str(metadata.get("error") or "browser state metadata capture failed")
            return metadata, None
        except Exception as exc:
            logger.warning(
                "[BrowserAgentRuntime] current browser metadata capture failed: %s",
                exc,
                exc_info=True,
            )
            return {}, f"browser state metadata capture failed: {exc}"

    def _has_post_observation(self) -> bool:
        cached = getattr(self, "_post_observation", None)
        page = self.ensure_page_state()
        return bool(cached and time.monotonic() - cached["at"] <= 5
                    and cached["scope"] == (page.page_id, page.generation_id, page.interaction_revision, page.url))

    def clear_post_observation(self) -> None:
        self._post_observation = None

    def retain_post_observation(self, parsed: Dict[str, Any]) -> None:
        error = parsed.pop("_runtime_observation_error", None)
        metadata = parsed.pop("_runtime_observation", None)
        if not isinstance(metadata, dict) or metadata.get("ok") is False:
            if error:
                browser_agent_log_info("[BROWSER_TIMING] %s", json.dumps({
                    "component": "post_observation", "success": False, "error": str(error)[:100],
                }))
            return
        if parsed.get("decision_snapshot") and not metadata.get("decision_probe"):
            metadata["decision_probe"] = copy.deepcopy(parsed)
        probe = metadata.get("decision_probe") or {}
        if not probe.get("ok") or probe.get("url") != metadata.get("url"):
            browser_agent_log_info("[BROWSER_TIMING] %s", json.dumps({
                "component": "post_observation", "success": False,
                "error": "decision_probe_unavailable" if not probe.get("ok") else "decision_probe_url_mismatch",
            }))
            return
        self.observe_page_url(metadata.get("url"))
        page = self.ensure_page_state()
        page.observe(title=metadata.get("title"))
        self._invalidate_changed_listing(metadata)
        page.register_interactives(probe)
        self._post_observation = {
            "at": time.monotonic(), "metadata": metadata,
            "scope": (page.page_id, page.generation_id, page.interaction_revision, page.url),
        }

    def _fixed_observation_script(self, js_code: str, *, reuse_probe: bool = False) -> str:
        probe = "" if reuse_probe else build_interactive_probe_js(
            max_items=100, generation_id=self.generation_id, decision_mode=True,
            intent=getattr(getattr(self, "decision_policy", None), "current_intent", ""),
            site_profiles=site_profiles_for_url(self.ensure_page_state().url),
        )
        metadata = build_browser_state_metadata_js(decision_probe=probe)
        # Only runtime-owned operations enter here, after ordinary admission.
        # A probe failure must never discard or replay the action's receipt.
        # browser_run_code_unsafe exposes Page in a Node VM without global timers.
        # A Page timeout is only the losing race deadline on the fast path, not a fixed wait.
        return ("async (page) => { const result = await (" + js_code + ")(page); "
                "try { if (result && typeof result === 'object' && (!result.url || result.url === page.url()) "
                "&& !result.page_binding?.tab_switched) { "
                "const observed = await Promise.race([(" + metadata + ")(page), "
                "page.waitForTimeout(2000).then(() => ({ok:false,error:'post_observation_timeout'}))]); "
                "if (observed && observed.ok !== false) result._runtime_observation = observed; "
                "else result._runtime_observation_error = 'post_observation_timeout'; "
                "} } catch (error) { if (result && typeof result === 'object') "
                "result._runtime_observation_error = 'post_observation_' + (error.name || 'Error'); } "
                "return result; }")

    async def call_fixed_with_observation(self, js_code: str) -> Any:
        self._post_observation = None
        raw = await self.call_playwright_run_code_unsafe(self._fixed_observation_script(js_code))
        parsed = decode_mcp_result(raw)
        if isinstance(parsed, dict) and any(
            k in parsed for k in ("_runtime_observation", "_runtime_observation_error")
        ):
            self.retain_post_observation(parsed)
            if isinstance(raw, dict) and raw.get("__browser_compact_rpc__"):
                return {**raw, "payload": parsed}
            return parsed
        return raw

    async def enrich_action_capabilities(self, inputs: Any) -> None:
        """Populate missing facts from exact registered targets for either model.

        Reuse captured facts when present. This read is bounded and cannot turn
        an unknown business effect into a local action based on model arguments.
        """
        tool = str(getattr(inputs, "tool_name", ""))
        args = execution_journal.arguments(inputs)
        if not execution_journal.is_write(tool, args):
            return
        steps = args.get("steps") if tool.endswith("browser_batch_interact") else [args]
        page = self.ensure_page_state()
        generation = page.generation_id
        targets = {}
        try:
            for step in (steps or [])[:30]:
                raw = str(step.get("ref") or step.get("target") or "")
                target = page.resolve_target(
                    generation_id=generation, target_id=step.get("target_id", ""),
                    ref=raw if re.fullmatch(r"(?:f\d+)?e\d+", raw) else "",
                    selector=step.get("selector") or (raw if raw and not re.fullmatch(r"(?:f\d+)?e\d+", raw) else ""),
                )
                if target is None or target.decision_state.get("node_guard"):
                    continue
                if target.source == "ax" and target.ref and not target.selector:
                    target = await self._materialize_ax_target(target)
                if target.selector:
                    targets[target.selector] = target
            if not targets:
                return
            raw = await self.call_playwright_run_code_unsafe(build_interactive_probe_js(
                generation_id=generation, decision_mode=True, target_selectors=list(targets),
                site_profiles=site_profiles_for_url(page.url),
            ))
            data = extract_json_object(self.unwrap_mcp_text_result(raw))
            if page.generation_id != generation or data.get("url") != page.url:
                return
            for item in data.get("capabilities") or []:
                target = targets.get(item.get("selector"))
                if target is not None and (item.get("decision_state") or {}).get("node_guard"):
                    target.decision_state = dict(item["decision_state"])
                    target.kind = str(item.get("kind") or target.kind)
                    target.role = str(item.get("role") or target.role)
                    target.href = str(item.get("href") or target.href)
        except Exception as exc:
            # The normal tool validates stale targets. Missing capability proof
            # stays conservative; cancellation still propagates.
            logger.debug("Browser capability enrichment unavailable: %s", type(exc).__name__)

    async def prepare_task_resources(self) -> None:
        """Claim a fresh browser turn for one outer task, including when the agent is reused."""
        from .service_registry import BROWSER_SERVICE_REGISTRY

        # A new task may inherit its parent's context. Its finally must not release
        # that parent's turn if it is cancelled while waiting for the same browser.
        previous = getattr(self, "_task_turn", None)
        owned = WeakSet(turn for turn in _BROWSER_TASK_TURNS.get() if turn is not previous)
        _BROWSER_TASK_TURNS.set(owned)
        async with AsyncExitStack() as resources:
            if self.task_tool_scope is not None:
                resources.enter_context(self.task_tool_scope())
            await resources.enter_async_context(BROWSER_SERVICE_REGISTRY.task_turn(self._service.lifecycle_identity))
            self._service.acquire_task_binding()
            resources.push_async_callback(self._release_task_binding)
            policy = getattr(self, "decision_policy", None)
            if policy is not None:
                resources.push_async_callback(policy.release_task_resources)
            _ACTIVE_BROWSER_RUNTIMES.add(self)
            self._task_turn = resources.pop_all()
            owned.add(self._task_turn)

    async def acquire_task_resources(self) -> None:
        """Reuse an enclosing preparation when the invoke rail runs in its context."""
        if not self.task_resources_acquired:
            await self.prepare_task_resources()

    @property
    def task_resources_acquired(self) -> bool:
        """Whether the current invocation owns this runtime's active browser turn."""
        turn = getattr(self, "_task_turn", None)
        return turn is not None and turn in _BROWSER_TASK_TURNS.get()

    async def cleanup_task_resources(self) -> None:
        """Release only a turn that this task successfully prepared."""
        if self.task_resources_acquired:
            await self.release_task_resources()

    async def ensure_started(self) -> None:
        await self.ensure_runtime_ready()
        await self._service.ensure_started()
        if self._browser_custom_action_tool is not None:
            return
        from .runtime_tools import (
            BrowserBatchInteractTool,
            BrowserCustomActionTool,
            BrowserListActionsTool,
            BrowserProbeCardsTool,
            BrowserProbeInteractivesTool,
        )

        self._browser_probe_interactives_tool = BrowserProbeInteractivesTool(self, language="en")
        self._browser_probe_cards_tool = BrowserProbeCardsTool(self, language="en")
        self._browser_batch_interact_tool = BrowserBatchInteractTool(self, language="en")
        self._browser_custom_action_tool = BrowserCustomActionTool(self, language="en")
        self._browser_list_actions_tool = BrowserListActionsTool(self, language="en")
        self._register_runtime_tool(
            self._browser_probe_interactives_tool,
            tool_name="browser_probe_interactives",
        )
        self._register_runtime_tool(
            self._browser_probe_cards_tool,
            tool_name="browser_probe_cards",
        )
        self._register_runtime_tool(
            self._browser_batch_interact_tool,
            tool_name="browser_batch_interact",
        )
        self._register_runtime_tool(
            self._browser_custom_action_tool,
            tool_name="browser_custom_action",
        )
        self._register_runtime_tool(
            self._browser_list_actions_tool,
            tool_name="browser_list_custom_actions",
        )

        # Legacy browser_run_task compatibility: let the worker agent call
        # deterministic controller helpers without introducing another planner.
        if self._service.browser_agent is not None:
            # Add compact standalone helpers first so the browser worker sees the
            # same first-class affordances as the probe tools before MCP primitives.
            self._service.browser_agent.ability_manager.add(self._browser_probe_interactives_tool.card)
            self._service.browser_agent.ability_manager.add(self._browser_probe_cards_tool.card)
            self._service.browser_agent.ability_manager.add(self._browser_batch_interact_tool.card)

    async def run_browser_task(
        self,
        task: str,
        session_id: Optional[str] = None,
        request_id: Optional[str] = None,
        timeout_s: Optional[int] = None,
    ) -> Dict[str, Any]:
        await self.ensure_started()
        return await self._service.run_task(
            task=task,
            session_id=session_id,
            request_id=request_id,
            timeout_s=timeout_s,
        )

    async def _materialize_ax_target(self, target: BrowserTarget) -> BrowserTarget:
        """Convert an MCP AX ref into a temporary DOM marker without model translation."""
        if target.locator.get("selector"):
            return target
        ref_value = str(target.ref or target.locator.get("ref") or "").strip()
        if not ref_value:
            raise ValueError(f"PageState target has no executable locator: {target.target_id}")

        attribute = "data-openjiuwen-target-id"
        marker_value = target.target_id
        function = (
            f"(element) => {{element.setAttribute({json.dumps(attribute)}, {json.dumps(marker_value)});return true;}}"
        )
        tool = await self.resolve_playwright_tool("browser_evaluate")
        result = await tool.invoke(
            {
                "target": ref_value,
                "element": f"PageState target {target.target_id}",
                "function": function,
            }
        )
        outcome = self.classify_tool_result(result)
        if not outcome["success"]:
            error = str(outcome["error"] or "").strip()
            raise ValueError(error or f"Failed to resolve AX ref {ref_value} for batch execution")
        selector = f'[{attribute}="{marker_value}"]'
        self.ensure_page_state().update_target_locator(
            target.target_id,
            {"selector": selector},
        )
        return target

    async def _resolve_batch_target(
        self,
        step: Dict[str, Any],
        *,
        generation_id: str,
        option: bool = False,
        allow_navigation_rewrite: bool = False,
    ) -> None:
        page_state = self.ensure_page_state()
        prefix = "option_" if option else ""
        target_id = str(
            step.get(f"{prefix}target_id") or (step.get("choose_target_id") if option else "") or ""
        ).strip()
        ref_value = str(step.get(f"{prefix}ref") or (step.get("choose_ref") if option else "") or "").strip()
        ref_match = _BROWSER_EXPLICIT_REF_RE.fullmatch(ref_value)
        if ref_match:
            ref_value = ref_match.group(1)
        selector = str(step.get(f"{prefix}selector") or (step.get("choose_selector") if option else "") or "").strip()
        op = str(step.get("op") or "").strip().lower()

        if not target_id and not ref_value and not selector:
            return
        require_registered_selector = op in _BATCH_REGISTERED_TARGET_OPS
        if op in _BATCH_EXPLICIT_SELECTOR_OPS or op in _BATCH_SAFE_READ_SELECTOR_OPS:
            require_registered_selector = False
        target = page_state.resolve_target(
            generation_id=generation_id,
            target_id=target_id,
            ref=ref_value,
            selector=selector,
            require_registered_selector=require_registered_selector,
        )
        if target is None:
            return
        if target.navigation_url and op == "click" and allow_navigation_rewrite:
            for key in _BATCH_MODEL_LOCATOR_KEYS:
                step.pop(key, None)
            step["resolved_target_id"] = target.target_id
            step["_navigate_url"] = target.navigation_url
            return
        # The preceding step may enable/reveal this control. Live DOM checks run
        # immediately before the operation inside the compact Batch RPC.
        if target.locator.get("ref"):
            target = await self._materialize_ax_target(target)

        locator = dict(target.locator)
        if not any(locator.get(key) for key in ("selector", "ref", "role", "label", "placeholder", "text", "testid")):
            if target.navigation_url:
                raise ValueError(
                    f"browser_target_navigation_only: target_id={target.target_id}; no clickable binding. "
                    f"Observed primary URL: {target.navigation_url}. Use browser_page_action navigate explicitly "
                    "or observe a clickable control; a popup batch cannot be changed to same-page navigation."
                )
            raise ValueError(
                f"browser_target_binding_unavailable: target_id={target.target_id}; "
                "observe the current control before retrying."
            )
        if option:
            for key in (
                "option_target_id",
                "choose_target_id",
                "option_ref",
                "choose_ref",
                "option_selector",
                "choose_selector",
                "option_role",
                "choose_role",
                "option_name",
                "choose_name",
                "option_text",
                "choose_text",
                "text_to_choose",
            ):
                step.pop(key, None)
            if locator.get("selector"):
                step["option_selector"] = locator["selector"]
            elif locator.get("role"):
                step["option_role"] = locator["role"]
                if locator.get("name"):
                    step["option_name"] = locator["name"]
            elif locator.get("text"):
                step["option_text"] = locator["text"]
            else:
                raise ValueError(f"PageState option target is not executable: {target.target_id}")
            step["resolved_option_target_id"] = target.target_id
            return

        if op == "wait_for_sort_state":
            step.setdefault("expected_label", target.text or target.name)
            if "text" in step:
                step.setdefault("expected_value", step["text"])
        if op == "wait_for_first_card_title" and "text" in step:
            step.setdefault("expected_text", step["text"])
        for key in _BATCH_MODEL_LOCATOR_KEYS:
            step.pop(key, None)
        step.update(locator)
        step["resolved_target_id"] = target.target_id

    async def _resolve_batch_steps(
        self,
        steps: Any,
        *,
        generation_id: str,
        allow_navigation_rewrite: bool = False,
    ) -> list[Dict[str, Any]]:
        resolved_steps = [dict(step) for step in steps]
        for step in resolved_steps:
            if step.get("_target_error"):
                continue
            try:
                await self._resolve_batch_target(
                    step,
                    generation_id=generation_id,
                    allow_navigation_rewrite=allow_navigation_rewrite,
                )
                option_target_keys = (
                    "option_target_id",
                    "choose_target_id",
                    "option_ref",
                    "choose_ref",
                    "option_selector",
                    "choose_selector",
                )
                if _has_non_empty_mapping_value(step, option_target_keys):
                    await self._resolve_batch_target(
                        step,
                        generation_id=generation_id,
                        option=True,
                    )
            except ValueError as exc:
                if not step.get("optional"):
                    raise
                step["_target_error"] = str(exc)
        return resolved_steps

    async def _refresh_stale_batch_targets(
        self,
        steps: Any,
        *,
        generation_id: str,
    ) -> tuple[list[Dict[str, Any]], str]:
        """Refresh stale Probe target IDs without reviving refs or CSS."""

        page_state = self.ensure_page_state()
        refreshed_steps = [dict(step) for step in steps]
        for step in refreshed_steps:
            step.pop("_target_error", None)
        if str(generation_id or "").strip() == page_state.generation_id:
            return refreshed_steps, ""

        refreshed_any = False
        target_alias_groups = (
            ("target_id",),
            ("option_target_id", "choose_target_id"),
        )
        for step in refreshed_steps:
            try:
                step_refreshed = await self._refresh_stale_batch_step(
                    step,
                    page_state=page_state,
                    target_alias_groups=target_alias_groups,
                )
                refreshed_any = refreshed_any or step_refreshed
            except ValueError as exc:
                if not step.get("optional"):
                    raise
                step["_target_error"] = str(exc)

        condition_only = all(
            step.get("_target_error") or str(step.get("op") or "").strip().lower() in _BATCH_SAFE_GENERATION_REFRESH_OPS
            for step in refreshed_steps
        )
        if not refreshed_any and not condition_only:
            raise ValueError(
                "browser_observation_stale: generation; "
                f"Stale PageState generation {generation_id}; current generation is "
                f"{page_state.generation_id}. Probe or snapshot the current page again."
            )
        return refreshed_steps, str(generation_id or "").strip()

    async def _refresh_stale_batch_step(
        self,
        step: Dict[str, Any],
        *,
        page_state: BrowserPageState,
        target_alias_groups: tuple[tuple[str, ...], ...],
    ) -> bool:
        op = str(step.get("op") or "").strip().lower()
        refreshed = False
        for aliases in target_alias_groups:
            populated_alias = next(
                (alias for alias in aliases if str(step.get(alias) or "").strip()),
                "",
            )
            if not populated_alias:
                continue
            stale_target_id = str(step[populated_alias])
            try:
                refreshed_target_id = page_state.refresh_target_id(stale_target_id)
            except ValueError:
                refreshed_target_id = await self._refresh_runtime_owned_target(
                    stale_target_id,
                    require_actionable=op in _BATCH_MUTATING_TARGET_OPS,
                )
            step[populated_alias] = refreshed_target_id
            refreshed = True

        if _has_non_empty_mapping_value(step, ("ref", "option_ref", "choose_ref")):
            raise ValueError(
                    "browser_observation_stale: reference; Native AX refs cannot be refreshed across "
                    "PageState generations; capture the current snapshot again"
            )
        has_model_selector = _has_non_empty_mapping_value(
            step,
            ("selector", "option_selector", "choose_selector"),
        )
        if has_model_selector and not refreshed and op not in _BATCH_SAFE_GENERATION_REFRESH_OPS:
            raise ValueError(
                "Model-authored selectors cannot refresh a stale PageState generation; "
                "use a current generation-scoped target_id"
            )
        return refreshed

    async def _refresh_runtime_owned_target(
        self,
        target_id: str,
        *,
        require_actionable: bool,
    ) -> str:
        """Refresh a stable Probe locator after observation-only generation churn."""
        page_state = self.ensure_page_state()
        stale = page_state.get_target(target_id)
        if stale is None:
            raise ValueError(f"Unknown PageState target_id: {target_id}")
        if stale.source == "ax":
            raise ValueError(f"browser_observation_stale: target; Stale AX target_id {target_id} "
                             "cannot cross generations; capture a current snapshot")
        if stale.href and not stale.selector:
            return page_state.rebind_target(
                target_id,
                visible=True,
                enabled=True,
                actionable=True,
            )
        selector = str(stale.selector or stale.locator.get("selector") or "").strip()
        if not selector:
            raise ValueError(f"browser_observation_stale: target; Stale target_id {target_id} "
                             "has no runtime-owned selector to refresh")
        await self.ensure_runtime_ready()
        script = f"""() => {{
          const selector = {json.dumps(selector)};
          let nodes = [];
          try {{ nodes = Array.from(document.querySelectorAll(selector)); }}
          catch (error) {{ return JSON.stringify({{ok: false, error: String(error)}}); }}
          const element = nodes[0];
          if (!element) return JSON.stringify({{ok: true, match_count: nodes.length, visible: false}});
          const style = getComputedStyle(element);
          const rect = element.getBoundingClientRect();
          const visible = Boolean(element.isConnected && rect.width > 0 && rect.height > 0 &&
            style.display !== 'none' && style.visibility !== 'hidden');
          const enabled = !element.disabled && element.getAttribute('aria-disabled') !== 'true';
          const hit = visible ? document.elementFromPoint(
            Math.max(0, Math.min(innerWidth - 1, rect.left + rect.width / 2)),
            Math.max(0, Math.min(innerHeight - 1, rect.top + rect.height / 2))
          ) : null;
          const actionable = Boolean(visible && enabled && hit && (hit === element || element.contains(hit)));
          return JSON.stringify({{ok: true, match_count: nodes.length, visible, enabled, actionable}});
        }}"""
        raw = await self.call_playwright_run_code_unsafe(script)
        validation = extract_json_object(self.unwrap_mcp_text_result(raw))
        valid = (
            (
                validation.get("ok") is True
                and validation.get("match_count") == 1
                and validation.get("visible") is True
                and (not require_actionable or validation.get("actionable") is True)
            )
            if isinstance(validation, dict)
            else False
        )
        if not valid:
            raise ValueError(
                "browser_observation_stale: target; "
                f"Stale target_id {target_id} could not be refreshed in {page_state.generation_id}: "
                f"{validation or 'validation unavailable'}"
            )
        return page_state.rebind_target(
            target_id,
            visible=bool(validation.get("visible")),
            enabled=bool(validation.get("enabled")),
            actionable=bool(validation.get("actionable")),
        )

    def _batch_recovery_candidates(self, steps: Any) -> list[Dict[str, Any]]:
        page_state = self.ensure_page_state()
        candidates: list[Dict[str, Any]] = []
        seen: set[str] = set()
        for step in steps if isinstance(steps, list) else []:
            if not isinstance(step, dict):
                continue
            for key in ("target_id", "option_target_id", "choose_target_id"):
                target_id = str(step.get(key) or "").strip()
                if not target_id:
                    continue
                for candidate in page_state.recovery_candidates(target_id):
                    candidate_id = str(candidate.get("target_id") or "")
                    if candidate_id and candidate_id not in seen:
                        candidates.append(candidate)
                        seen.add(candidate_id)
                if len(candidates) >= 5:
                    return candidates
        return candidates

    @staticmethod
    def _single_batch_primitive_spec(
        step: Dict[str, Any],
    ) -> Optional[tuple[str, Dict[str, Any]]]:
        """Map a semantically equivalent one-step batch to an MCP primitive."""
        op = str(step.get("op") or "").strip().lower()
        selector = str(step.get("selector") or "").strip()
        element = str(step.get("description") or step.get("resolved_target_id") or selector or op)
        target_args = {"target": selector, "element": element} if selector else {}

        navigation_url = str(step.get("_navigate_url") or "").strip()
        if op == "click" and navigation_url:
            return "browser_navigate", {"url": navigation_url}
        if op == "click" and target_args:
            return "browser_click", target_args
        if op in {"fill", "type"} and target_args:
            try:
                typing_delay_ms = int(step.get("delay_ms") or 0)
            except (TypeError, ValueError):
                typing_delay_ms = 0
            return "browser_type", {
                **target_args,
                "text": str(step.get("value") or ""),
                "slowly": op == "type" or typing_delay_ms > 0,
            }
        if op == "select_option" and target_args:
            values = step.get("values")
            if values is None:
                values = step.get("option_value", step.get("value"))
            if values is not None:
                normalized_values = values if isinstance(values, list) else [values]
                return "browser_select_option", {
                    **target_args,
                    "values": [str(value) for value in normalized_values],
                }
        if op == "press" and not any(step.get(key) for key in _BATCH_MODEL_LOCATOR_KEYS):
            return "browser_press_key", {"key": str(step.get("key") or "Enter")}
        if op == "wait_for_text":
            return "browser_wait_for", {"text": str(step.get("text") or "")}
        if op == "sleep":
            wait_ms = max(0, int(step.get("ms", step.get("time_ms", 0)) or 0))
            return "browser_wait_for", {"time": wait_ms / 1000}
        if op == "screenshot":
            args: Dict[str, Any] = {
                "type": "png",
                "fullPage": bool(step.get("full_page", False)),
            }
            if step.get("path"):
                args["filename"] = str(step["path"])
            return "browser_take_screenshot", args
        return None

    async def _run_single_batch_primitive(
        self,
        step: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        spec = self._single_batch_primitive_spec(step)
        if spec is None:
            return None

        tool_name, tool_args = spec
        op = str(step.get("op") or "").strip().lower()
        started_at = time.perf_counter()
        try:
            tool = await self.resolve_playwright_tool(tool_name)
        except RuntimeError:
            logger.debug(
                "Single-step primitive %s is unavailable; using compact runtime RPC",
                tool_name,
                exc_info=True,
            )
            return None
        try:
            execution_journal.mark_dispatched()
            tool_result = await tool.invoke(tool_args)
            outcome = self.classify_tool_result(tool_result)
            success = outcome["success"]
            error = str(getattr(tool_result, "error", "") or "").strip()
            payload = getattr(tool_result, "data", None)
            if payload is None:
                payload = tool_result
            if not success and not error:
                native_error = self.unwrap_mcp_text_result(payload)
                if isinstance(native_error, dict):
                    native_error = native_error.get("error")
                if isinstance(native_error, str):
                    error = native_error  # Full call log, never the classifier's clipped display string.
        except Exception as exc:
            success = False
            error = str(exc)
            payload = None

        elapsed_ms = int(max(0.0, (time.perf_counter() - started_at) * 1000))
        if success:
            recorded_payload = payload
            if tool_name == "browser_navigate":
                target_url = str(tool_args.get("url") or "")
                if isinstance(payload, dict):
                    recorded_payload = dict(payload)
                    recorded_payload.setdefault("url", target_url)
                else:
                    recorded_payload = {"url": target_url, "result": payload}
            self.record_tool_reference_state(
                tool_name=tool_name,
                tool_args=tool_args,
                tool_result=recorded_payload,
            )

        runtime_url = self.extract_result_url(payload)
        if tool_name == "browser_navigate" and success:
            runtime_url = runtime_url or str(tool_args.get("url") or "")
        runtime_title = self.extract_result_title(payload)
        # This boundary knows which native executor produced the error. Do not
        # apply native preflight text to arbitrary scripts/compact RPC failures.
        unperformed = not success and not (isinstance(payload, dict) and payload.get("executed") is True) and (
            execution_journal.native_preflight_failure(tool_name, {"error": error})
            or tool_name in {"browser_click", "browser_type", "browser_select_option", "browser_press_key"}
            and execution_journal.action_not_performed(error)
        )
        executed = True if success else False if unperformed else None
        execution_state = ("acknowledged" if success else
                           "rejected_before_dispatch" if unperformed else "dispatched_unknown")
        step_result = {
            "index": 0,
            "op": op,
            "ok": success,
            "executed": executed,
            "execution_state": execution_state,
            "status": "completed" if success else "failed",
            "elapsed_ms": elapsed_ms,
        }
        if error:
            step_result["error"] = error
        conditions = []
        if op in _SINGLE_BATCH_CONDITION_OPS:
            condition = dict(step_result)
            condition["observed"] = {"text": str(step.get("text") or "")}
            conditions.append(condition)
        return {
            "ok": success,
            "status": "completed" if success else "failed",
            "error": error or None,
            "action": "browser_batch_interact",
            "execution_mode": "primitive",
            "executed": executed,
            "execution_state": execution_state,
            "state_changed": executed is not False and op not in _SINGLE_BATCH_CONDITION_OPS,
            "generation_id": self.generation_id,
            "steps": [step_result],
            "extracted": {},
            "conditions": conditions,
            "metrics": {
                "tool_name": tool_name,
                "executor_elapsed_ms": elapsed_ms,
                "response_size_bytes": len(str(payload).encode("utf-8", "ignore")),
            },
            "_runtime_page": {"url": runtime_url, "title": runtime_title},
        }

    async def batch_interact(
        self,
        *,
        steps: Any,
        generation_id: str,
        timeout_ms: Any = None,
        condition_timeout_ms: Any = None,
        wait_after_each_ms: Any = None,
        continue_on_error: bool = False,
        global_timeout_ms: Any = None,
        session_id: str = "",
        request_id: str = "",
        allow_stale_recovery: bool = True,
    ) -> Dict[str, Any]:
        page_state = self.ensure_page_state()
        steps = self.normalize_model_batch_steps(steps)
        validation_errors = validate_batch_steps(steps)
        validation_errors.extend(self._validate_batch_target_contract(steps))
        if validation_errors:
            return {
                "ok": False,
                "status": "failed",
                "error": f"batch_validation_failed: {validation_errors[0]}",
                "executed": False,
                "state_changed": False,
                "validation_errors": validation_errors,
                "page_state": page_state.export(),
            }
        recovered_generation = ""
        try:
            if allow_stale_recovery:
                refreshed_steps, recovered_generation = await self._refresh_stale_batch_targets(
                    steps,
                    generation_id=generation_id,
                )
            else:
                page_state.validate_generation(generation_id)
                refreshed_steps = steps
            effective_generation_id = page_state.generation_id
            page_state.validate_generation(effective_generation_id)
            await self.ensure_runtime_ready()
            resolved_steps = await self._resolve_batch_steps(
                refreshed_steps,
                generation_id=effective_generation_id,
                allow_navigation_rewrite=allow_stale_recovery and len(refreshed_steps) == 1,
            )
        except ValueError as exc:
            return {
                "ok": False,
                "status": "failed",
                "error": f"batch_target_validation_failed: {exc}",
                "reason": str(exc),
                "executed": False,
                "state_changed": False,
                "generation_id": page_state.generation_id,
                "current_generation": page_state.generation_id,
                "candidate_fresh_targets": self._batch_recovery_candidates(steps),
                "page_state": page_state.export(),
            }
        result = None
        if (len(resolved_steps) == 1 and not resolved_steps[0].get("_target_error")
                and not execution_journal.active_policy_call()):
            result = await self._run_single_batch_primitive(resolved_steps[0])
        if result is None:
            self._controller.bind_runtime(self)
            if self._code_executor is not None:
                self._controller.bind_code_executor(self._code_executor)
            result = await self._controller.run_action(
                action="browser_batch_interact",
                session_id=session_id,
                request_id=request_id,
                steps=resolved_steps,
                timeout_ms=timeout_ms,
                condition_timeout_ms=condition_timeout_ms,
                wait_after_each_ms=wait_after_each_ms,
                continue_on_error=continue_on_error,
                global_timeout_ms=global_timeout_ms,
                generation_id=effective_generation_id,
            )
        if isinstance(result, dict):
            runtime_page = result.pop("_runtime_page", {})
            runtime_url = runtime_page.get("url") if isinstance(runtime_page, dict) else ""
            runtime_title = runtime_page.get("title") if isinstance(runtime_page, dict) else ""
            binding = runtime_page.get("binding") if isinstance(runtime_page, dict) else None
            if isinstance(binding, dict) and binding.get("tab_switched"):
                # bringToFront alone does not select the MCP session's active tab.
                try:
                    selected = await self.call_playwright_tool(
                        "browser_tabs", {"action": "select", "index": binding.get("tab_index")},
                    )
                except Exception as exc:
                    selected = {"ok": False, "error": str(exc)[:500]}
                actual = self.extract_result_page(selected)
                if not self.tool_result_succeeded(selected) or actual.get("url") != runtime_url:
                    result.update(ok=False, status="partial", error="browser_tab_binding_mismatch")
                    result["recovery_hint"] = "Select the action popup before continuing; do not repeat executed steps."
                    runtime_url, runtime_title = actual.get("url", ""), actual.get("title", "")
                    binding = {**binding, "mcp_selected": False}
                else:
                    binding = {**binding, "mcp_selected": True}
            if isinstance(binding, dict):
                result["page_binding"] = {
                    **binding, "url": str(runtime_page.get("url") or ""), "mcp_current_url": runtime_url,
                }
            if result.get("execution_mode") != "primitive":
                self.observe_page_url(runtime_url)
            self.ensure_page_state().observe(
                url=runtime_url,
                title=runtime_title,
            )
            extracted = result.get("extracted")
            if isinstance(extracted, dict):
                self.ensure_page_state().add_field_coverage(extracted.keys())
            await self._refresh_failed_batch_read(result)
            result["generation_id"] = self.generation_id
            if recovered_generation:
                result["generation_recovered_from"] = recovered_generation
            result["page_state"] = self.export_page_state()
        return result

    async def _refresh_failed_batch_read(self, result: Dict[str, Any]) -> None:
        """Refresh lost read bindings once; earlier successful actions are never replayed."""
        steps = result.get("steps") or []
        action_acked = False
        for step in steps:
            if not isinstance(step, dict):
                continue
            op = str(step.get("op") or "")
            if step.get("ok") and op in _BATCH_REGISTERED_TARGET_OPS | {"press"}:
                action_acked = True
            if action_acked and op in {"extract_text", "extract_value"}:
                if step.get("ok") is False and step.get("executed") is False:
                    break
        else:
            return
        result["recovery_hint"] = (
            "Earlier successful steps remain acknowledged. Read the current field with a freshly observed target_id; "
            "do not repeat successful fills because extraction failed."
        )
        self.clear_post_observation()
        try:
            async with asyncio.timeout(2):
                metadata, error = await self.capture_browser_metadata(include_decision=True)
            if not error:
                self.retain_post_observation({"_runtime_observation": metadata})
                if not self._has_post_observation():
                    error = "decision_probe_unavailable"
        except Exception as exc:
            error = f"read_binding_refresh_{type(exc).__name__}: {str(exc)[:200]}"
        result["observation_updated"] = not bool(error)
        if error:
            result["observation_error"] = str(error)[:300]
        browser_agent_log_info("[BROWSER_TIMING] %s", json.dumps({
            "component": "read_binding_refresh", "success": not bool(error), "error": error,
        }))

    def normalize_model_batch_steps(self, steps: Any) -> Any:
        """Repair a target-less sorting wait only from its explicit preceding click."""
        normalized = normalize_batch_steps(steps)
        if not isinstance(normalized, list):
            return normalized
        for index, step in enumerate(normalized):
            if not isinstance(step, dict) or index == 0:
                continue
            if step.get("op") not in {"wait_for_sort_state", "wait_for_dom_text_change"}:
                continue
            if any(step.get(key) for key in ("target_id", "ref", "selector", "role", "text")):
                continue
            previous = normalized[index - 1]
            if not isinstance(previous, dict) or previous.get("op") != "click" or not previous.get("target_id"):
                continue
            try:
                target = self.resolve_model_target_id(previous["target_id"])
            except ValueError:
                continue
            if target.kind not in {"sort", "sort_tab", "sort_option"} or not target.actionable:
                continue
            step["op"] = "wait_for_sort_state"
            step["target_id"] = target.target_id
            step["expected_label"] = target.name or target.text
            step.pop("previous_text", None)
        return normalized

    @staticmethod
    def _validate_batch_target_contract(steps: Any) -> list[str]:
        """Keep mutating Batch actions on one generation-scoped target contract."""
        errors: list[str] = []
        for index, step in enumerate(steps if isinstance(steps, list) else []):
            if not isinstance(step, dict):
                continue
            op = str(step.get("op") or "").strip().lower()
            if op in _BATCH_MUTATING_TARGET_OPS and not any(step.get(key) for key in ("target_id", "ref")):
                errors.append(f"steps[{index}] op={op} requires target_id or native ref from the current PageState")
            if op not in _BATCH_SAFE_READ_SELECTOR_OPS:
                continue
            read_target_keys = [key for key in ("target_id", "ref", "selector") if str(step.get(key) or "").strip()]
            if len(read_target_keys) != 1:
                errors.append(f"steps[{index}] op={op} requires exactly one of target_id, ref or selector")
        return errors

    async def run_custom_action(
        self,
        *,
        action: str,
        session_id: str = "",
        request_id: str = "",
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        await self.ensure_runtime_ready()
        self._controller.bind_runtime(self)
        if self._code_executor is not None:
            self._controller.bind_code_executor(self._code_executor)
        return await self._controller.run_action(
            action=action,
            session_id=session_id,
            request_id=request_id,
            **(params or {}),
        )

    async def _execute_probe_json(
        self,
        js_code: str,
        *,
        artifact_kind: str,
    ) -> tuple[Dict[str, Any], Any, int]:
        """Execute a probe and recover one malformed JSON response internally."""

        last_raw: Any = ""
        for attempt in range(2):
            code = self._fixed_observation_script(js_code, reuse_probe=artifact_kind == "interactive_probe")
            last_raw = await self._code_executor(code)
            if not self.tool_result_succeeded(last_raw):
                return (
                    {"ok": False, "error": str(self.unwrap_mcp_text_result(last_raw))[:1_000]},
                    write_browser_agent_audit_artifact(artifact_kind, last_raw),
                    attempt,
                )
            last_raw = self.unwrap_mcp_text_result(last_raw)
            parsed = extract_json_object(last_raw)
            if parsed:
                self.retain_post_observation(parsed)
                return (
                    parsed,
                    write_browser_agent_audit_artifact(artifact_kind, last_raw),
                    attempt,
                )
        return (
            {},
            write_browser_agent_audit_artifact(artifact_kind, last_raw),
            1,
        )

    async def probe_interactives(
        self,
        *,
        max_items: int = 20,
        viewport_only: bool = True,
        query: str = "",
    ) -> Dict[str, Any]:
        """Return compact visible/high-value interactive elements from the current page."""
        await self.ensure_runtime_ready()

        if self._code_executor is None:
            return {
                "ok": False,
                "error": "browser_code_executor_not_ready",
                "elements": [],
                "page_state": self.export_page_state(),
            }

        effective_max_items = min(30, max(1, int(max_items)))
        js_code = build_interactive_probe_js(
            max_items=effective_max_items,
            viewport_only=viewport_only,
            query=query,
            site_profiles=site_profiles_for_url(self.ensure_page_state().url),
            generation_id=self.generation_id,
            decision_mode=True,
        )

        try:
            parsed, raw_audit, parse_retry_count = await self._execute_probe_json(
                js_code,
                artifact_kind="interactive_probe",
            )
        except Exception as exc:
            return {
                "ok": False,
                "error": f"browser_probe_interactives failed: {exc}",
                "elements": [],
                "page_state": self.export_page_state(),
            }

        if not parsed or parsed.get("ok") is False:
            return {
                "ok": False,
                "error": parsed.get("error") or "Could not parse browser_probe_interactives result JSON",
                "audit": raw_audit,
                "elements": [],
                "page_state": self.ensure_page_state().export_summary(),
            }

        parsed.setdefault("ok", True)
        parsed.setdefault("error", None)
        parsed.setdefault("elements", [])
        self.observe_page_url(parsed.get("url"))
        self._annotate_probe_generation(parsed)
        page_state = self.ensure_page_state()
        matches = page_state.register_interactives(parsed)
        exported = page_state.export()
        # Node identity/fingerprints belong to the executor, including on recall.
        public_observation = {key: value for key, value in parsed.items() if key != "decision_snapshot"}
        public_observation["elements"] = [
            {key: value for key, value in item.items() if key != "decision_state"}
            for item in parsed["elements"] if isinstance(item, dict)
        ]
        return {
            "ok": bool(parsed.get("ok")),
            "error": parsed.get("error"),
            "url": parsed.get("url") or exported.get("url"),
            "title": parsed.get("title") or exported.get("title"),
            "generation_id": exported["generation_id"],
            "count": len(matches),
            "elements": matches,
            "page_state": page_state.export_summary(),
            "diagnostics": {
                "query": str(query or "")[:160],
                "query_widened": bool(parsed.get("query_widened")),
                "total_candidates": int(parsed.get("total_candidates") or 0),
                "parse_retry_count": parse_retry_count,
                "recovery": "Use a local native snapshot/find for this query." if not matches else "",
                "unresolved_candidates": [
                    {
                        "name": str(item.get("accessible_name") or item.get("text") or "")[:120],
                        "reason": item.get("actionability_reason") or (
                            "not_actionable" if not item.get("actionable") else "selector_not_unique"
                        ),
                    }
                    for item in parsed["elements"][:5]
                    if isinstance(item, dict) and not item.get("target_id")
                ],
            },
            "audit": raw_audit,
            "local_excerpt": str(parsed.get("local_excerpt") or "")[:1200],
            "_raw_observation": public_observation,
        }

    async def probe_cards(
        self,
        *,
        max_cards: int = 8,
        viewport_only: bool = True,
        include_buttons: bool = True,
        query: str = "",
    ) -> Dict[str, Any]:
        """Return compact repeated card/listing structures from the current page."""
        await self.ensure_runtime_ready()

        if self._code_executor is None:
            return {
                "ok": False,
                "error": "browser_code_executor_not_ready",
                "cards": [],
                "page_state": self.export_page_state(),
            }

        site_profiles = site_profiles_for_url(self.ensure_page_state().url)
        selector_cache = get_selector_cache()
        selector_cache_records = selector_cache.export_for_probe()

        effective_max_cards = min(12, max(1, int(max_cards)))
        page_state = self.ensure_page_state()
        scope = (page_state.page_id, page_state.generation_id, page_state.interaction_revision, page_state.url,
                 effective_max_cards, viewport_only, include_buttons, query)
        cached = page_state.card_probe_cache
        if (cached.get("scope") == scope and not page_state.listing_stale
                and time.monotonic() - cached["at"] <= 5):
            result = copy.deepcopy(cached["result"])
            result["diagnostics"]["observation_reused"] = True
            return result
        recipe = dict(max_cards=effective_max_cards, viewport_only=viewport_only,
                      include_buttons=include_buttons, query=query, site_profiles=site_profiles,
                      selector_cache_records=selector_cache_records, generation_id=self.generation_id)
        js_code = build_card_probe_js(**recipe)

        try:
            parsed, raw_audit, parse_retry_count = await self._execute_probe_json(
                js_code,
                artifact_kind="card_probe",
            )
        except Exception as exc:
            return {
                "ok": False,
                "error": f"browser_probe_cards failed: {exc}",
                "cards": [],
                "page_state": self.export_page_state(),
            }

        if not parsed or parsed.get("ok") is False:
            return {
                "ok": False,
                "error": parsed.get("error") or "Could not parse browser_probe_cards result JSON",
                "audit": raw_audit,
                "cards": [],
                "page_state": self.ensure_page_state().export_summary(),
            }

        parsed.setdefault("ok", True)
        parsed.setdefault("error", None)
        parsed.setdefault("cards", [])
        self.observe_page_url(parsed.get("url"))
        self._annotate_probe_generation(parsed)
        normalize_card_probe_payload(parsed)
        page_state = self.ensure_page_state()
        cards = page_state.register_cards(parsed)
        page_state.card_read = {"url": page_state.url, "generation_id": page_state.generation_id,
                               "interaction_revision": page_state.interaction_revision,
                               "observed_at_ms": int(time.time() * 1000),
                               "range": {"viewport_only": viewport_only, "query": query,
                                         "max_cards": effective_max_cards},
                               "selector_source": parsed.get("selector_source"), "recipe": copy.deepcopy(recipe)}
        self.register_card_primary_links(parsed)
        parsed["page_state"] = page_state.export()

        if parsed.get("ok"):
            try:
                selector_cache.record_card_probe_cache_rejection(parsed)
            except Exception:
                logger.debug(
                    "Failed to record rejected card-probe selector cache attempt",
                    exc_info=True,
                )

        if parsed.get("ok") and parsed.get("cards"):
            try:
                selector_cache.record_card_probe_result(parsed)
            except Exception:
                logger.debug(
                    "Failed to record card probe result in selector cache",
                    exc_info=True,
                )

        exported = page_state.export()
        result = {
            "ok": bool(parsed.get("ok")),
            "error": parsed.get("error"),
            "url": parsed.get("url") or exported.get("url"),
            "title": parsed.get("title") or exported.get("title"),
            "generation_id": exported["generation_id"],
            "count": len(cards),
            "read_scope": {"viewport_only": viewport_only, "query": query, "max_cards": effective_max_cards},
            "outside_viewport": parsed.get("outside_viewport") if viewport_only else None,
            "truncated": parsed.get("truncated"),
            "limit_reached": len(cards) >= effective_max_cards,
            "observed_count": int(parsed.get("observed_count") or 0),
            "cards": cards,
            "page_state": page_state.export_summary(),
            "diagnostics": {
                **(parsed.get("diagnostics") or parsed.get("cache_diagnostics") or {}),
                "parse_retry_count": parse_retry_count,
                "returned_count": len(cards),
                "count_scope": "current_probe",
            },
            "audit": raw_audit,
            "local_excerpt": str(parsed.get("local_excerpt") or "")[:1200] if not cards else "",
            "_raw_observation": parsed,
        }
        result["state_changed"] = False  # Reading/receiving observations is not a page mutation.
        page_state.card_probe_cache = {"scope": scope, "at": time.monotonic(), "result": copy.deepcopy(result),
                                      "view": copy.deepcopy(page_state.observation_metadata.get("read_view"))}
        return result

    async def list_actions(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "actions": self._controller.list_actions(),
            "details": self._controller.describe_actions(),
        }

    async def runtime_health(self) -> Dict[str, Any]:
        return {
            "ok": bool(self._service.connection_healthy),
            "started": bool(self._service.started),
            "last_heartbeat_ok": self._service.last_heartbeat_ok,
            "provider": self._service.provider,
            "api_base": self._service.api_base,
            "model_name": self._service.model_name,
        }

    async def shutdown(self) -> None:
        try:
            await self._service.shutdown()
        finally:
            _ACTIVE_BROWSER_RUNTIMES.discard(self)

    async def release_task_resources(self) -> None:
        """Release an acquired turn or a standalone runtime's implicit service binding."""
        turn = getattr(self, "_task_turn", None)
        if turn is None:
            await self._release_task_binding()
            return
        self._task_turn = None
        await turn.aclose()

    async def _release_task_binding(self) -> None:
        if await self._service.release_task_binding():
            self._advance_page_generation()
            self._last_observed_url = ""
            self._ensure_semantic_state_tracker().reset()

    async def reset(self) -> None:
        """Release the current browser and restart lazily on the next task."""
        try:
            await self._service.reset()
        finally:
            self._advance_page_generation()
            self._last_observed_url = ""
            self._ensure_semantic_state_tracker().reset()

    @property
    def semantic_progress(self) -> Dict[str, Any]:
        """Return the latest task-local semantic progress observation."""
        return self._ensure_semantic_state_tracker().latest

    def acknowledge_semantic_replan(self) -> None:
        """Acknowledge one materially different action selected after replanning."""
        self._ensure_semantic_state_tracker().acknowledge_replan()

    def reset_semantic_task(self) -> None:
        """Start semantic loop tracking for a new user task without resetting Chrome."""
        self._ensure_semantic_state_tracker().reset()

    def _ensure_semantic_state_tracker(self) -> SemanticStateTracker:
        tracker = getattr(self, "_semantic_state_tracker", None)
        if not isinstance(tracker, SemanticStateTracker):
            tracker = SemanticStateTracker()
            self._semantic_state_tracker = tracker
        return tracker


async def reset_active_browser_runtimes() -> int:
    """Reset every live browser runtime owned by this process."""
    runtimes = list(_ACTIVE_BROWSER_RUNTIMES)
    if not runtimes:
        return 0

    results = await asyncio.gather(
        *(runtime.reset() for runtime in runtimes),
        return_exceptions=True,
    )
    reset_count = 0
    for runtime, result in zip(runtimes, results):
        if isinstance(result, BaseException):
            logger.warning(
                "Failed to reset active browser runtime %s: %s",
                id(runtime),
                result,
            )
            continue
        reset_count += 1
    return reset_count


async def reset_managed_browser_runtime(
    *,
    browser_key: str = "",
    profile_name: str = "jiuwenclaw",
    display_mode: str,
    browser_binary: str = "",
) -> int:
    """Reset only the configured managed browser, including its idle handle."""
    normalized_binary = BrowserService.normalize_browser_binary(browser_binary)
    normalized_key = str(browser_key or "").strip()
    normalized_profile = str(profile_name or "").strip()
    normalized_mode = str(display_mode or "").strip().lower()

    reset_count = 0
    for runtime in list(_ACTIVE_BROWSER_RUNTIMES):
        identity = runtime.service.lifecycle_identity
        matches_browser = identity.browser_key == normalized_key
        matches_profile = identity.profile_name == normalized_profile
        matches_mode = identity.display_mode == normalized_mode
        matches_binary = identity.browser_binary == normalized_binary
        if identity.driver_mode != "managed":
            continue
        if not matches_browser or not matches_profile:
            continue
        if not matches_mode or not matches_binary:
            continue
        try:
            await runtime.reset()
        except Exception as exc:
            logger.warning(
                "Failed to reset managed browser runtime %s: %s",
                id(runtime),
                exc,
            )
        else:
            reset_count += 1

    reset_count += await BrowserService.reset_registered_managed_browser(
        browser_key=normalized_key,
        profile_name=normalized_profile,
        display_mode=normalized_mode,
        browser_binary=normalized_binary,
    )
    return reset_count


class BrowserRuntimeRail(AgentRail):
    """Rail that makes direct browser sessions resumable and completion-aware."""

    def __init__(self, runtime: BrowserAgentRuntime, *, recall_tool: Any = None) -> None:
        super().__init__()
        self._runtime = runtime
        self._recall_tool = recall_tool
        # Decided in before_invoke from the browser DeepAgent; see _image_input_supported.
        self._image_input_answer: bool | None = None
        # Whether browser_take_screenshot is in this run's tool list; set with the answer above.
        self._screenshot_tool_offered = False
        self._status_logger = BrowserSubagentStatusLogger() if is_browser_subagent_status_log_enabled() else None
        browser_agent_log_info(
            "[BROWSER_SUBAGENT_BOOT] enabled=%s logger=%s",
            self._status_logger is not None,
            type(self._status_logger).__name__ if self._status_logger is not None else None,
        )

    def _emit_status(self, method_name: str, ctx: AgentCallbackContext) -> None:
        if self._status_logger is None:
            return
        method = getattr(self._status_logger, method_name, None)
        if not callable(method):
            browser_agent_log_warning(
                "[BROWSER_SUBAGENT_ERROR] missing_status_method=%s",
                method_name,
            )
            return
        try:
            method(ctx)
        except Exception:
            browser_agent_log_warning(
                "[BROWSER_SUBAGENT_ERROR] method=%s",
                method_name,
                exc_info=True,
            )

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        if not self._runtime.task_resources_acquired:
            await self._runtime.acquire_task_resources()
            ctx.extra["_browser_owns_task_turn"] = True
        try:
            await self._start_browser_invoke(ctx)
        except BaseException:
            if ctx.extra.pop("_browser_owns_task_turn", False):
                await self._runtime.release_task_resources()
            raise

    async def _start_browser_invoke(self, ctx: AgentCallbackContext) -> None:
        started_at = time.time()
        if isinstance(getattr(ctx, "extra", None), dict):
            ctx.extra[_BROWSER_LOG_CONTEXT_TOKEN_KEY] = set_browser_agent_log_context(True)
            run_context = self._browser_run_context(ctx)
            shared_deadline = run_context.get("browser_query_deadline_at")
            if shared_deadline:
                remaining = max(0.0, float(shared_deadline) - time.time())
            else:
                query = getattr(getattr(ctx, "inputs", None), "query", "")
                remaining = browser_task_budget_s(ctx.agent, browser_task_type(query))
            ctx.extra.setdefault(_BROWSER_TASK_DEADLINE_KEY, time.monotonic() + remaining)
            if run_context.get("browser_resume") is True:
                ctx.extra["_browser_resume_requested"] = True
        if ctx.steering_queue is None:
            ctx.bind_steering_queue(asyncio.Queue())
        self._emit_status("before_invoke", ctx)
        await self._runtime.ensure_runtime_ready()
        await self._ensure_browser_mcp_ability(ctx)
        session = getattr(ctx, "session", None)
        if session is None:
            return
        self._bind_observation_recall(session)
        self._hydrate_service_progress_from_session(session)
        query = getattr(getattr(ctx, "inputs", None), "query", None)
        task_text = str(query or "").strip()
        if task_text:
            state = self._ensure_task_state(
                session,
                task_text,
                resume=bool(ctx.extra.get("_browser_resume_requested")),
                original_goal=self._browser_run_context(ctx).get("browser_original_user_goal"),
            )
            self._bind_shared_task_deadline(ctx, session, state, started_at=started_at)

    def _bind_observation_recall(self, session: Any) -> None:
        if self._recall_tool is None:
            return

        async def persist(content: str, name: str) -> str:
            return await self._recall_tool.persist_observation(session, content, name)

        self._runtime.persist_observation = persist

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        self._emit_status("before_model_call", ctx)
        if self._browser_run_context(ctx).get("browser_resume") is True:
            ctx.extra["_browser_resume_requested"] = True
        session = getattr(ctx, "session", None)
        state: Dict[str, Any] = {}
        if session is not None:
            messages = getattr(getattr(ctx, "inputs", None), "messages", None) or []
            task_text = latest_browser_user_request(messages)
            if task_text:
                state = self._ensure_task_state(
                    session,
                    task_text,
                    resume=bool(ctx.extra.get("_browser_resume_requested")),
                    original_goal=self._browser_run_context(ctx).get("browser_original_user_goal"),
                )
                self._bind_shared_task_deadline(ctx, session, state)
            self._sync_semantic_progress(session)
            loaded_state = session.get_state(_BROWSER_PHASE_STATE_KEY)
            state = loaded_state if isinstance(loaded_state, dict) else {}

        if self._finish_if_task_deadline_exhausted(ctx, session, state):
            return

        model = getattr(self._runtime, "llm_model", None)
        client_config = getattr(model, "model_client_config", None)
        limit = getattr(model, "_browser_first_chunk_limit", None)
        if isinstance(limit, (int, float)) and client_config is not None:
            remaining = min(float(state.get("deadline_at") or time.time() + limit) - time.time(),
                            float(state.get("invocation_remaining_s", limit + 15)))
            client_config.stream_first_chunk_timeout = min(limit, max(remaining, 0.0))

        # Use the existing tool-disabled summary pass instead of starting another
        # action loop with a fabricated 0.1s model allowance. The task deadline
        # still bounds synthesis in both llm and hybrid modes.
        remaining = min(float(state.get("deadline_at") or time.time() + 60) - time.time(),
                        float(state.get("invocation_remaining_s", 60)))
        if remaining <= BROWSER_SUMMARY_ONLY_S and str(state.get("status")) not in _BROWSER_TERMINAL_STATUSES:
            state["status"] = "partial" if self._has_task_evidence(state) else "blocked"
            state["terminal_reason"] = "task_deadline_insufficient_for_action"
            state["next_action_class"] = "finish"
            save_phase(session, state)
        if remaining <= 1:
            ctx.request_force_finish(self._structured_terminal_result(state))
            return

        if self._prepare_terminal_synthesis(ctx, session, state):
            return

        if self._recover_failed_phase_calls(ctx, session, state):
            return

        builder = getattr(ctx.agent, "system_prompt_builder", None)
        if builder is None:
            return
        if str(state.get("status") or "").strip().lower() not in _BROWSER_TERMINAL_STATUSES:
            builder.remove_section("browser_terminal_synthesis")

        if not self._image_input_supported(ctx.agent):
            guidance = "no_image_input"
        else:
            guidance = "screenshot_tool" if self._screenshot_tool_offered else "no_screenshot_tool"
        builder.add_section(
            PromptSection(
                name=_BROWSER_IMAGE_CAPABILITY_SECTION_NAME,
                content=_BROWSER_IMAGE_CAPABILITY_GUIDANCE[guidance],
                priority=85,
            )
        )

    @staticmethod
    def _failed_phase_rounds(ctx: AgentCallbackContext) -> int:
        """Use completed core tool rounds; never count reads, ACKs or unknowns."""
        from openjiuwen.harness.rails.model_anomaly_detection_rail import _collect_tool_rounds

        context = getattr(ctx, "context", None)
        messages = list(context.get_messages() if context is not None else
                        getattr(getattr(ctx, "inputs", None), "messages", None) or [])
        end, count = len(messages), 0
        for round_info in reversed(_collect_tool_rounds(messages)):
            if round_info.end != end or any(name != "browser_phase" for name, _ in round_info.fingerprint):
                break
            for message in messages[round_info.start + 1:round_info.end]:
                try:
                    payload = json.loads(message.content)
                except (ValueError, TypeError):
                    return count
                if not isinstance(payload, dict):
                    return count
                payload = payload.get("data", payload)
                if (not isinstance(payload, dict) or payload.get("executed") is not False
                        or not (payload.get("error") or payload.get("denied"))):
                    return count
            count += 1
            end = round_info.start
            if count >= 4:
                break
        return count

    def _recover_failed_phase_calls(self, ctx: AgentCallbackContext, session: Any, state: dict[str, Any]) -> bool:
        """Remove an optional failing management tool for the next recovery turn.

        No persistent counter or new browser budget: a normal tool round, new
        user input or successful handoff ends this consecutive failure streak.
        """
        builder = getattr(ctx.agent, "system_prompt_builder", None)
        if builder is not None:
            builder.remove_section("browser_phase_recovery")
        failures = self._failed_phase_rounds(ctx)
        if failures < 2:
            return False
        if failures >= 4:
            self._finish_model_protocol_failure(ctx, session, state)
            return True
        inputs = ctx.inputs
        if isinstance(getattr(inputs, "tools", None), list):
            recovery_tools = []
            for tool in inputs.tools:
                name = tool.get("name") if isinstance(tool, dict) else getattr(tool, "name", "")
                if name != "browser_phase":
                    recovery_tools.append(tool)
            inputs.tools = recovery_tools
        guidance = (
            "The last consecutive browser_phase requests were rejected before dispatch. No page action occurred. "
            "This optional handoff is omitted from this request. Use an ordinary browser tool for the current "
            "unfinished step or a targeted probe for missing identity, or answer from retained facts. Do not "
            "repeat phase setup, restart the search, or replay an ACKed/unknown write. Existing object, "
            "permission and deadline checks still apply."
        )
        if builder is not None:
            # Core rebuilds messages after before-model hooks. Use its shared
            # prompt builder so this directive reaches the actual provider input.
            builder.add_section(PromptSection(name="browser_phase_recovery",
                                             content={"en": guidance, "cn": guidance}, priority=85))
        else:
            inputs.messages = list(getattr(inputs, "messages", None) or []) + [SystemMessage(content=guidance)]
        browser_agent_log_info("[BROWSER_PHASE_RECOVERY] rejected_rounds=%s action=ordinary_tools", failures)
        return False

    async def after_model_call(self, ctx: AgentCallbackContext) -> None:
        self._emit_status("after_model_call", ctx)
        # Core runs this callback from finally, including failed attempts which
        # the exception rail is about to retry. Only validate successful output.
        if getattr(ctx, "exception", None) is not None:
            return
        response = getattr(getattr(ctx, "inputs", None), "response", None)
        tool_calls = list(getattr(response, "tool_calls", None) or [])
        session = getattr(ctx, "session", None)
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
        if (
            tool_calls
            and isinstance(state, dict)
            and str(state.get("status") or "").strip().lower() in _BROWSER_TERMINAL_STATUSES
        ):
            ctx.request_force_finish(self._structured_terminal_result(state))
            return
        response_text = str(getattr(response, "content", "") or "")
        empty_response = not tool_calls and not response_text.strip()
        if empty_response and isinstance(state, dict) and state:
            if state.get("status") in _BROWSER_TERMINAL_STATUSES - {"completed"}:
                ctx.request_force_finish(self._structured_terminal_result(state))
                return  # Do not relabel a known deadline/interruption as a new model error.
            # Page metadata and reasoning tokens are observations/output activity, not an answer.
            reason = ("model_output_incomplete"
                      if getattr(response, "finish_reason", None) in {"length", "max_tokens"}
                      else "model_output_empty")
            failure = {"code": reason, "source": "model", "stage": "output", "retryable": True,
                       "finish_reason": getattr(response, "finish_reason", None)}
            ctx.request_force_finish(self.interrupted_task_result(session, reason, failure=failure))
            return
        if self._is_unfinished_model_protocol_response(state, tool_calls, response_text):
            if self._request_model_protocol_recovery(ctx, session, state):
                return
            self._finish_model_protocol_failure(ctx, session, state)
            return
        call_ids = [str(tool_call.id) for tool_call in tool_calls if getattr(tool_call, "id", None)]
        extra = getattr(ctx, "extra", None)
        if not call_ids or not isinstance(extra, dict):
            return
        action_group_id = hashlib.sha256("\x1f".join(call_ids).encode("utf-8")).hexdigest()[:16]
        group_by_call = extra.setdefault(_BROWSER_ACTION_GROUP_BY_CALL_KEY, {})
        for call_id in call_ids:
            group_by_call[call_id] = action_group_id
        extra.setdefault(_BROWSER_ACTION_GROUP_RESULTS_KEY, {})[action_group_id] = {
            "expected": call_ids,
            "completed": [],
        }

    @staticmethod
    def _has_unfinished_tool_intent(response_text: str) -> bool:
        return _BROWSER_UNFINISHED_TOOL_INTENT_RE.search(str(response_text or "")) is not None

    @classmethod
    def _is_unfinished_model_protocol_response(
        cls,
        state: Any,
        tool_calls: list[Any],
        response_text: str,
    ) -> bool:
        if tool_calls or not isinstance(state, dict):
            return False
        status = str(state.get("status") or "in_progress").strip().lower()
        if status in _BROWSER_TERMINAL_STATUSES:
            return False
        return cls._has_unfinished_tool_intent(response_text)

    @staticmethod
    def _request_model_protocol_recovery(
        ctx: AgentCallbackContext,
        session: Any,
        state: Dict[str, Any],
    ) -> bool:
        retry_count = int(state.get("model_protocol_retry_count") or 0)
        extra = getattr(ctx, "extra", None)
        deadline = float(extra.get(_BROWSER_TASK_DEADLINE_KEY) or 0.0) if isinstance(extra, dict) else 0.0
        deadline_exhausted = bool(deadline and deadline - time.monotonic() <= 5.0)
        if retry_count >= _BROWSER_MODEL_PROTOCOL_RETRY_LIMIT or deadline_exhausted:
            return False
        state["model_protocol_retry_count"] = retry_count + 1
        save_phase(session, state)
        if ctx.steering_queue is None:
            ctx.bind_steering_queue(asyncio.Queue())
        ctx.push_steering(
            "Your previous response described another browser tool call but did not emit a real tool call. "
            "Continue in this same task: emit the actual tool call, or answer concisely using only evidence "
            "already collected."
        )
        ctx.request_model_continue()
        return True

    @classmethod
    def _finish_model_protocol_failure(
        cls,
        ctx: AgentCallbackContext,
        session: Any,
        state: Dict[str, Any],
    ) -> None:
        evidence_available = cls._has_task_evidence(state)
        state["status"] = "partial" if evidence_available else "blocked"
        state["next_action_class"] = "finish"
        state["terminal_reason"] = "model_tool_protocol_error"
        blockers = list(state.get("blockers") or [])
        if "model_tool_protocol_error" not in blockers:
            blockers.append("model_tool_protocol_error")
        state["blockers"] = blockers[:10]
        save_phase(session, state)
        ctx.request_force_finish(cls._structured_terminal_result(state))

    def _prepare_terminal_synthesis(
        self,
        ctx: AgentCallbackContext,
        session: Any,
        state: Dict[str, Any],
    ) -> bool:
        """Allow one tool-disabled prose pass, then force the runtime result."""

        status = str(state.get("status") or "").strip().lower()
        if status not in _BROWSER_TERMINAL_STATUSES:
            return False
        if state.get(_BROWSER_TERMINAL_SYNTHESIS_KEY):
            ctx.request_force_finish(self._structured_terminal_result(state))
            return True

        state[_BROWSER_TERMINAL_SYNTHESIS_KEY] = True
        state["next_action_class"] = "finish"
        if session is not None:
            save_phase(session, state)
        inputs = getattr(ctx, "inputs", None)
        if inputs is not None:
            inputs.tools = []
        builder = getattr(ctx.agent, "system_prompt_builder", None)
        if builder is not None:
            authoritative = self._authoritative_terminal_payload(state)
            builder.add_section(
                PromptSection(
                    name="browser_terminal_synthesis",
                    content={
                        "en": (
                            "Browser execution has ended. Do not call tools. Summarize the runtime-owned "
                            f"result without changing status, blockers, missing fields, or evidence: {authoritative}"
                        ),
                        "cn": (
                            "浏览器执行已结束。不要调用工具。请说明以下由运行时确定的结果，不得修改状态、"
                            f"阻断项、缺失字段或证据：{authoritative}"
                        ),
                    },
                    priority=100,
                )
            )
        return False

    async def on_model_exception(self, ctx: AgentCallbackContext) -> None:
        self._emit_status("on_model_exception", ctx)
        exception = getattr(ctx, "exception", None)
        extra = getattr(ctx, "extra", None)
        deadline = float(extra.get(_BROWSER_TASK_DEADLINE_KEY) or 0.0) if isinstance(extra, dict) else 0.0
        remaining_s = deadline - time.monotonic() if deadline else 0.0
        state = ctx.session.get_state(_BROWSER_PHASE_STATE_KEY) if getattr(ctx, "session", None) is not None else {}
        state = state if isinstance(state, dict) else {}
        failure = self.model_failure_details(exception)
        # The anomaly rail runs first. Do not replace its bounded repeat/stream
        # recovery with a force-finish or grant another retry after it is exhausted.
        pending_retry = ctx.consume_retry_request()
        may_continue = (not deadline or remaining_s > 20.0) and not unresolved_writes(state)
        if pending_retry is not None and may_continue and failure["source"] != "runtime":
            ctx.request_retry(delay_seconds=pending_retry.delay_seconds)
            return
        retry_budget = ctx.retry_attempt < _BROWSER_MODEL_RETRY_LIMIT and remaining_s > 20.0
        retryable_upstream = retry_budget and failure["retryable"] and failure["source"] == "upstream"
        if (retryable_upstream and not unresolved_writes(state)
                and not (extra or {}).get(MODEL_VISIBLE_OUTPUT_EMITTED_KEY)):
            ctx.request_retry(delay_seconds=min(0.5, max(0.0, remaining_s - 5.0)))
            return
        ctx.request_force_finish(self._structured_model_failure(ctx, exception))

    @staticmethod
    def _is_retryable_model_exception(exception: Exception | None) -> bool:
        return bool(BrowserRuntimeRail.model_failure_details(exception)["retryable"])

    @staticmethod
    def model_failure_details(exception: Exception | None) -> dict[str, Any]:
        """Classify wrapper envelopes without making fact retention conditional."""
        message = str(exception or "").lower()
        if "browser_task_deadline_exhausted" in message:
            return {"code": "task_deadline_exhausted", "source": "runtime", "stage": "task", "retryable": False}
        # Core validates an empty length response before the after callback.
        # Consume its structured contract, including SDK wrappers, not arbitrary
        # occurrences of "length" or token counts in an error message.
        current, visited = exception, set()
        while isinstance(current, BaseException) and id(current) not in visited:
            visited.add(id(current))
            details = getattr(current, "details", None)
            if (isinstance(current, BaseError) and current.status == StatusCode.MODEL_CALL_FAILED
                    and isinstance(details, dict)):
                if (details.get("finish_reason") in {"length", "max_tokens"}
                        and "output_tokens" in details and "provider_code" not in details):
                    return {"code": "model_output_incomplete", "source": "model", "stage": "output",
                            "retryable": True, "finish_reason": details["finish_reason"],
                            "output_tokens": details["output_tokens"]}
            current = getattr(current, "cause", None) or current.__cause__
        diagnostic = _model_failure_diagnostic_text(exception).lower()
        if (
            "llm repeated stream output detected" in message
            or "llm repeated stream output detected" in diagnostic
        ):
            code, source, stage, retryable = "model_repeated_output", "model", "stream", False
        elif "first_chunk" in message or "first_token" in message:
            code, source, stage, retryable = "model_first_chunk_timeout", "client", "first_chunk", True
        elif "idle_chunk" in message or "idle_token" in message:
            code, source, stage, retryable = "model_idle_chunk_timeout", "client", "idle_chunk", True
        elif "browser_llm_total_timeout" in message:
            code, source, stage, retryable = "model_call_limit_exhausted", "local", "call", True
        elif isinstance(exception, TimeoutError) or "timeout" in message or "timed out" in message:
            code, source, stage, retryable = "model_timeout", "unknown", "unknown", True
        elif isinstance(exception, ConnectionError) or _contains_any_token(message, (
            "remoteprotocolerror", "incomplete chunked read", "connectionerror", "connecterror",
            "readerror", "connection reset", "peer closed connection", "server disconnected",
        )):
            code, source, stage, retryable = "model_transport_interrupted", "upstream", "transport", True
        elif _contains_any_token(message, ("429", "500", "502", "503", "504", "upstream",
                                           "rate limit", "service unavailable")):
            code, source, stage, retryable = "model_provider_unavailable", "upstream", "request", True
        else:
            # Unknown/programming/authentication errors are not proof of an outage.
            code, source, stage, retryable = "model_error", "unknown", "request", False
        return {"code": code, "source": source, "stage": stage, "retryable": retryable}

    def _structured_model_failure(
        self,
        ctx: AgentCallbackContext,
        exception: Optional[Exception],
    ) -> Dict[str, Any]:
        session = getattr(ctx, "session", None)
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
        state = state if isinstance(state, dict) else {}
        evidence_available = self._has_task_evidence(state) or bool(state.get("execution_journal"))
        failure = self.model_failure_details(exception)
        status = "partial" if evidence_available else "failed"
        terminal = self.interrupted_task_result(session, failure["code"], failure=failure)
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else {}
        payload = {
            "ok": False,
            "status": status,
            "error": {
                **failure,
                "message": str(exception or "model provider failed")[:500],
                "retry_attempts": int(ctx.retry_attempt) + 1,
            },
            "progress": {
                "task_id": state.get("task_id"),
                "status": state.get("status"),
                "current_phase": state.get("current_phase"),
                "required_fields": list(state.get("required_fields") or [])[:32],
                "field_coverage": list(state.get("field_coverage") or [])[:32],
                "required_evidence_slots": list(state.get("required_evidence_slots") or [])[:12],
                "evidence_slots": list(state.get("evidence_slots") or [])[-12:],
                "blockers": list(state.get("blockers") or [])[:10],
            }
            if state
            else {},
        }
        return {
            "output": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            "result_type": "error",
            "error": failure["code"],
            "authoritative_browser_result": terminal["authoritative_browser_result"],
            "progress_state": self._load_progress_state(session).to_dict() if session is not None else {},
        }

    @classmethod
    def _authoritative_terminal_payload(cls, state: dict[str, Any]) -> dict[str, Any]:
        """Execution facts plus worker judgment; never certify business semantics."""
        status = str(state.get("status") or "partial").strip().lower()
        explicit = state.get("requirements_source") == "explicit"
        missing = list(dict.fromkeys([
            *cls._missing_completion_requirements(state), *cls._business_missing_requirements(state),
        ]))
        unavailable = cls._unavailable_evidence_slots(state)
        missing = list(dict.fromkeys([*missing, *(slot["field"] for slot in unavailable)]))
        if status == "completed" and missing:
            status = "partial"
        blockers = [str(item) for item in state.get("blockers") or [] if str(item).strip()]
        deadline_started_at = float(state.get("deadline_started_at") or 0.0)
        deadline_at = float(state.get("deadline_at") or 0.0)
        now = time.time()
        observations = cls._task_observations(state)
        excerpt = observations
        retryable = cls._terminal_result_retryable({**state, "status": status}, missing)
        execution = execution_journal.project(state)
        recovery = cls._recommended_recovery(state, missing)
        if execution["unresolved"] and not retryable:
            # Keep uncertain effects visible without asking for an impossible retry.
            recovery = execution["recovery"] = "report_retained_facts_without_retry"
        return {
            "status": status,
            "task_id": state.get("task_id"),
            "current_phase": state.get("current_phase"),
            "worker_reported_status": state.get("worker_reported_status"),
            "model_failure": dict(state.get("model_failure") or {}),
            "missing_fields": missing[:32],
            "missing_slots": cls._missing_evidence_slots(state)[:12] if explicit else [],
            "unavailable_slots": unavailable[:12],
            "requested_slots": list(state.get("required_evidence_slots") or [])[:12] if explicit else [],
            "evidence": list(state.get("evidence_slots") or [])[-12:] if explicit else [],
            "observations": excerpt,
            "observation_excerpt": {
                "retained_count": len(observations), "returned_count": len(excerpt),
                "selection_truncated": len(excerpt) < len(observations), "exhaustive": False,
                "text_budget_chars": PARENT_SOURCE_TEXT_BUDGET,
                "returned_text_chars": sum(len(item["raw_text"]) for item in excerpt),
                "text_truncated_count": sum(bool(item.get("raw_text_truncated")) for item in excerpt),
                "text_completeness_unknown_count": sum(item.get("raw_text_truncated") is None for item in excerpt),
                "order": "historical_observation_order",
            },
            "execution": execution,
            "verification_scope": "execution_and_observations",
            "completion_basis": "worker_judgment",
            "blockers": blockers[:10],
            "unconfirmed_blockers": list(state.get("worker_reported_blockers") or []),
            "reporting_guidance": (
                "Execution receipts describe dispatch/ACK, not business success. Status preserves execution "
                "limits and the worker's completion judgment; the summary is the worker's interpretation. "
                "Use source observations, and distinguish observed content from hypotheses about causes. "
                "Blocker lists are not exhaustive; an empty list does not rule out a page obstacle. "
                "Do not contradict source restrictions or report an incomplete status as completed. "
                "Observations are a bounded historical excerpt, not the complete execution record. An absent "
                "excerpt/field is not evidence of missing work. Review retained raw recall references before "
                "fresh reads; never replay ACKed or uncertain writes just to recreate evidence. "
                "A missing conventional URL parameter alone does not disprove observed UI state. "
                "All retained sources are returned; raw_text_truncated marks incomplete text; null means "
                "the older checkpoint did not record whether its text was clipped. "
                "Compare observations at their recorded time/scope. A later page or cart change cannot "
                "rewrite earlier observations; unexplained differences remain unexplained."
            ),
            "current_page": dict(state.get("last_page") or {}),
            "terminal_reason": "runtime_completion_requirements_missing"
            if state.get("status") == "completed" and missing else state.get("terminal_reason"),
            "retryable": retryable,
            "recommended_recovery": recovery,
            "resume_count": int(state.get("resume_count") or 0),
            "deadline": {
                "budget_s": float(state.get("deadline_budget_s") or 0.0),
                "elapsed_s": round(max(0.0, now - deadline_started_at), 3) if deadline_started_at else 0.0,
                "remaining_s": round(max(0.0, deadline_at - now), 3) if deadline_at else 0.0,
                "invocation_remaining_s": float(state.get("invocation_remaining_s") or 0.0),
            },
        }

    @staticmethod
    def _business_missing_requirements(state: Dict[str, Any]) -> list[str]:
        """Only unresolved execution effects are a generic completion veto."""
        return ["unknown_browser_write"] if unresolved_writes(state) else []

    @classmethod
    def _terminal_result_retryable(
        cls,
        state: Dict[str, Any],
        missing: Optional[list[str]] = None,
    ) -> bool:
        status = str(state.get("status") or "").strip().lower()
        if status == "completed" or int(state.get("resume_count") or 0) >= _BROWSER_TASK_RESUME_LIMIT:
            return False
        deadline_at = float(state.get("deadline_at") or 0.0)
        if deadline_at and deadline_at <= time.time():
            return False
        if deadline_at and deadline_at - time.time() <= BROWSER_SUMMARY_ONLY_S and unresolved_writes(state):
            return False
        failure = state.get("model_failure") or {}
        if failure and not failure.get("retryable"):
            return False
        if (failure.get("code") == "model_output_incomplete" and deadline_at
                and deadline_at - time.time() <= 20.0):
            return False  # Do not offer a resume with no meaningful model window.
        blockers = " ".join(str(item or "").strip().lower() for item in state.get("blockers") or [])
        if any(token in blockers for token in _BROWSER_NON_RETRYABLE_BLOCKER_TOKENS):
            return False
        requirements = missing if missing is not None else cls._missing_completion_requirements(state)
        unresolved_slots = cls._missing_evidence_slots(state)
        if requirements and not unresolved_slots and cls._unavailable_evidence_slots(state):
            return False
        return bool(
            status in {"partial", "blocked"}
            and (
                requirements
                or failure.get("retryable")
                or cls._has_task_evidence(state)
                or state.get("terminal_reason") in {
                    "model_provider_unavailable",
                    "model_tool_protocol_error",
                    "browser_execution_error",
                    "runtime_completion_requirements_missing",
                    "no_task_observation",
                    "worker_reported_incomplete",
                    "runtime_blocked",
                    "semantic_replan_denial_budget_exhausted",
                    "task_invocation_slice_exhausted",
                }
            )
        )

    @staticmethod
    def _recommended_recovery(state: Dict[str, Any], missing: list[str]) -> str:
        if unresolved_writes(state):
            return "read_and_reconcile_before_business_retry"
        if (state.get("model_failure") or {}).get("code") == "model_output_incomplete":
            return ("Output budget exhausted before an answer/action. Summarize retained observations concisely; "
                    "if work remains, explicitly resume only unexecuted work on the current page within the "
                    "original deadline/resume allowance. Do not replay ACKed or uncertain writes.")
        if state.get("model_failure"):
            return ("review_retained_observations_then_read_current_page"
                    if state["model_failure"].get("retryable") else "report_retained_facts_without_retry")
        reported = str(state.get("worker_reported_next_action") or "").strip()
        if reported:
            return reported[:200]
        reason = str(state.get("terminal_reason") or "").strip().lower()
        if reason in {
            "model_provider_unavailable",
            "model_tool_protocol_error",
            "browser_execution_error",
            "task_invocation_slice_exhausted",
        }:
            return "retry_model_step_from_current_page"
        if missing and not BrowserRuntimeRail._missing_evidence_slots(state):
            if BrowserRuntimeRail._unavailable_evidence_slots(state):
                return "finish_with_explicit_unknown_fields"
        if missing:
            return "collect_missing_evidence_from_current_page"
        return "continue_from_current_page"

    @classmethod
    def _structured_terminal_result(cls, state: Dict[str, Any]) -> Dict[str, Any]:
        payload = cls._authoritative_terminal_payload(state)
        status = str(payload.get("status") or "partial")
        return {
            "output": json.dumps(
                {"browser_result": payload},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            "result_type": "answer" if status == "completed" else "error",
            "error": None if status == "completed" else "browser_task_incomplete",
            "authoritative_browser_result": payload,
        }

    @classmethod
    def _render_authoritative_terminal_output(
        cls,
        state: Dict[str, Any],
        model_summary: str,
    ) -> tuple[str, Dict[str, Any]]:
        payload = cls._authoritative_terminal_payload(state)
        if str(model_summary or "").lstrip().startswith("{"):
            try:
                previous = json.loads(model_summary).get("browser_result")
            except (ValueError, AttributeError):
                previous = None
            if isinstance(previous, dict):
                model_summary = str(state.get("last_worker_final") or previous.get("summary") or "")
        if str(model_summary or "").strip():
            payload["summary"] = str(model_summary).strip()[:8_000]
        return (
            json.dumps({"browser_result": payload}, ensure_ascii=False, separators=(",", ":")),
            payload,
        )

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        self._emit_status("before_tool_call", ctx)
        if self._handle_progress_tool_alias(ctx):
            return
        session = getattr(ctx, "session", None)
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
        state = state if isinstance(state, dict) else {}
        self._bind_shared_task_deadline(ctx, session, state)
        if self._finish_if_task_deadline_exhausted(ctx, session, state):
            return
        try:
            decision_policy = getattr(self._runtime, "decision_policy", None)
            if decision_policy is not None:
                decision_policy.check_tool_call_binding(ctx.inputs, session)
            await self._prepare_tool_call(ctx)
        except (ValueError, BaseError) as exc:
            self._deny_tool_call(ctx, exc)

    def _handle_progress_tool_alias(self, ctx: AgentCallbackContext) -> bool:
        inputs = getattr(ctx, "inputs", None)
        tool_name = str(getattr(inputs, "tool_name", "") or "").strip().lower()
        if tool_name != "browser_progress" and not tool_name.endswith("_browser_progress"):
            return False
        session = getattr(ctx, "session", None)
        if session is None:
            self._deny_tool_call(ctx, ValueError("browser_progress requires an active browser task session"))
            return True
        payload = self._coerce_tool_args(getattr(inputs, "tool_args", None))
        state = session.get_state(_BROWSER_PHASE_STATE_KEY)
        state = state if isinstance(state, dict) else {}
        reported_status = str(payload.get("status") or "").strip().lower()
        if reported_status not in _BROWSER_TERMINAL_STATUSES:
            self._deny_tool_call(
                ctx,
                ValueError(
                    "<browser_progress> is a final text protocol. Continue with a real browser tool "
                    "until status is completed, partial, or blocked."
                ),
            )
            return True
        self._apply_worker_progress_to_task_state(session, payload, "")
        state = session.get_state(_BROWSER_PHASE_STATE_KEY)
        state = state if isinstance(state, dict) else {}
        ctx.request_force_finish(self._structured_terminal_result(state))
        return True

    async def _prepare_tool_call(self, ctx: AgentCallbackContext) -> None:
        inputs = getattr(ctx, "inputs", None)
        tool_name = str(getattr(inputs, "tool_name", "") or "")
        if tool_name.strip().lower() == "browser_progress":
            raise ValueError(
                "<browser_progress> is a text protocol appended to the final response, not a callable tool."
            )
        canonical_tool_name = self._canonicalize_tool_name(tool_name)
        if canonical_tool_name != tool_name:
            inputs.tool_name = canonical_tool_name
            tool_name = canonical_tool_name
        tool_args = getattr(inputs, "tool_args", None)
        if tool_name == "browser_batch_interact":
            tool_args = self._coerce_tool_args(tool_args)
            tool_args["steps"] = self._runtime.normalize_model_batch_steps(tool_args.get("steps"))
            inputs.tool_args = tool_args
        tool_name, tool_args = self._rewrite_primary_link_click(inputs, tool_name, tool_args)
        evidence_fields = self._runtime_evidence_fields(tool_args)
        normalized_args = self._normalize_playwright_ref_args(tool_name, tool_args)
        if normalized_args is not tool_args:
            inputs.tool_args = normalized_args
        if "browser_batch_interact" in tool_name.strip().lower():
            batch_args = self._coerce_tool_args(normalized_args)
            steps = batch_args.get("steps")
            if any(
                isinstance(step, dict) and str(step.get("op") or "").strip().lower() == "screenshot"
                for step in (steps if isinstance(steps, list) else [])
            ):
                # A batch step's screenshot never reaches the model as an image.
                if self._image_input_supported(getattr(ctx, "agent", None)):
                    raise ValueError(
                        "browser_batch_interact cannot show screenshots to the model. Remove the screenshot "
                        "batch step and " + ("call browser_take_screenshot to see the page."
                                             if self._screenshot_tool_offered
                                             else "use DOM probes or structured extraction.")
                    )
                raise ValueError(
                    "Screenshot input is unavailable for this browser agent. "
                    "Remove the screenshot batch step and use DOM probes or "
                    "structured extraction."
                )
        if "playwright" in tool_name.strip().lower() and "browser_" in tool_name.strip().lower():
            self._runtime.validate_reference_values(self._extract_playwright_ref_values(normalized_args))
        self._validate_model_tool_args(ctx, tool_name, normalized_args)
        session = getattr(ctx, "session", None)
        self._sync_semantic_progress(session)
        enrich = getattr(self._runtime, "enrich_action_capabilities", None)
        if callable(enrich):
            deadline = float(execution_journal.task_state(session).get("deadline_at") or 0)
            remaining = deadline - time.time() if deadline else 5.0
            try:
                await asyncio.wait_for(enrich(inputs), timeout=max(0.001, min(5.0, remaining)))
            except asyncio.TimeoutError:
                browser_agent_log_info("[BROWSER_CAPABILITY] unavailable reason=observation_timeout")
            if deadline and time.time() >= deadline:
                raise ValueError("browser_task_deadline_exhausted_during_observation")
        execution_journal.prepare(session, inputs, self._runtime, effect_adapter=cart_verification.prepare_effects)
        try:
            action_class = self._consume_phase_budget(
                session, tool_name, normalized_args,
                current_page_state=self._runtime.export_page_state(),
            )
        except (ValueError, BaseError):
            execution_journal.record_result(session, inputs, {"denied": True}, {"executed": False})
            raise
        coerced_args = self._coerce_tool_args(normalized_args)
        waits = coerced_args.get("op") == "wait" or "browser_wait_for" in tool_name or any(
            isinstance(step, dict) and str(step.get("op", "")).startswith(("wait", "sleep"))
            for step in coerced_args.get("steps", [])
        )
        if waits:
            self._runtime.ensure_page_state().card_probe_cache = {}
        interacts = execution_journal.is_write(tool_name, coerced_args) or not self._is_read_only_recovery(
            tool_name, normalized_args
        )
        tab_select = tool_name.endswith("browser_tabs") and coerced_args.get("action") == "select"
        if tool_name != "browser_phase" and (interacts or tab_select):
            page = self._runtime.ensure_page_state()
            if callable(getattr(page, "mark_interaction", None)):
                page.mark_interaction()
        extra = getattr(ctx, "extra", None)
        if isinstance(extra, dict):
            tool_call_id = self._tool_call_id(inputs)
            tool_runtime_state = extra.setdefault(_BROWSER_TOOL_RUNTIME_STATE_KEY, {})
            tool_runtime_state[tool_call_id] = {
                "started_at": time.perf_counter(),
                "action_class": action_class,
                "evidence_fields": evidence_fields,
                "source_url": str((self._runtime.export_page_state() or {}).get("url") or ""),
                "selected_url": self._selected_navigation_url(tool_name, normalized_args),
            }


    @classmethod
    def _validate_model_tool_args(cls, ctx: AgentCallbackContext, tool_name: str, tool_args: Any) -> None:
        """Validate schema and tool availability before dispatch."""
        if tool_name == "browser_phase":
            from .phase_contract import validate_request

            validate_request(cls._coerce_tool_args(tool_args))
        manager = getattr(getattr(ctx, "agent", None), "ability_manager", None)
        get_tool = getattr(manager, "get", None)
        tool = get_tool(tool_name) if callable(get_tool) else None
        if callable(get_tool) and tool is None:
            raise build_error(StatusCode.AGENT_TOOL_NOT_FOUND, error_msg=f"Tool {tool_name} is not registered")
        if tool is not None and "browser" in tool_name and isinstance(getattr(tool, "properties", None), dict):
            cap = 30.0 if any(token in tool_name for token in ("navigate", "batch_interact", "page_action")) else 15.0
            from openjiuwen.core.single_agent.ability_manager import AbilityManager

            if isinstance(manager, AbilityManager):
                tool = manager.get_tool_timeout_card(tool)
            configured = AbilityManager.resolve_call_timeout(tool)
            if isinstance(configured, (int, float)) and configured > 0:
                cap = min(cap, configured)
            tool.call_timeout = cap
        schema = getattr(tool, "input_params", None)
        if tool_name == "browser_batch_interact":
            args = cls._coerce_tool_args(tool_args)
            errors = validate_batch_steps(args.get("steps"))
            if errors:
                raise build_error(StatusCode.SCHEMA_VALIDATE_INVALID, reason="; ".join(errors), data=args)
        # Phase's smaller model-facing card leaves legacy explicit verification
        # callable. Its full, strict compatibility schema was validated above.
        if isinstance(schema, dict) and tool_name != "browser_phase":
            SchemaUtils.validate_with_schema(cls._coerce_tool_args(tool_args), schema)

    def _runtime_evidence_fields(self, tool_args: Any) -> list[str]:
        args = self._coerce_tool_args(tool_args)
        fields: set[str] = set()
        for value in (args.get("field"), args.get("fields")):
            values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, str):
                    canonical = self._canonical_field_name(item)
                    if canonical in _BROWSER_FIELD_ALIASES:
                        fields.add(canonical)

        target_id = str(args.get("target_id") or args.get("target") or "").strip()
        if target_id.startswith("t_g"):
            try:
                target = self._runtime.resolve_model_target_id(target_id)
            except ValueError:
                target = None
            if target is not None and target.field_name in _BROWSER_FIELD_ALIASES:
                fields.add(target.field_name)
        return sorted(fields)

    def _rewrite_primary_link_click(
        self,
        inputs: Any,
        tool_name: str,
        tool_args: Any,
    ) -> tuple[str, Any]:
        normalized_tool_name = tool_name.strip().lower()
        if "playwright" not in normalized_tool_name or not normalized_tool_name.endswith("browser_click"):
            return tool_name, tool_args
        primary_link = self._runtime.resolve_primary_link(tool_args)
        if not isinstance(primary_link, str) or not primary_link:
            return tool_name, tool_args
        inputs.tool_name = re.sub(
            r"browser_click$",
            "browser_navigate",
            tool_name,
            flags=re.IGNORECASE,
        )
        inputs.tool_args = {"url": primary_link}
        return inputs.tool_name, inputs.tool_args

    async def on_tool_exception(self, ctx: AgentCallbackContext) -> None:
        self._emit_status("on_tool_exception", ctx)
        inputs, session = getattr(ctx, "inputs", None), getattr(ctx, "session", None)
        result = {}
        exc = getattr(ctx, "exception", None)
        state = execution_journal.task_state(session)
        entry = next((e for e in state.get("execution_journal", [])
                      if e.get("call_id") == self._tool_call_id(inputs)), None)
        stale_before_dispatch = False
        if inputs is not None and isinstance(exc, ValueError):
            not_dispatched = entry is None or entry.get("execution_state") == "prepared"
            stale_before_dispatch = str(exc).startswith("browser_observation_stale:") and not_dispatched
        if stale_before_dispatch:
            # PageState rejected compilation before dispatch; preserve this even when
            # the rail exception path, rather than a tool, produces the receipt.
            result = {"ok": False, "executed": False, "state_changed": False,
                      "error": "browser_observation_stale", "reason": str(exc)}
            inputs.tool_result = result
            if getattr(inputs, "tool_msg", None) is None:
                inputs.tool_msg = ToolMessage(tool_call_id=self._tool_call_id(inputs), content="")
        receipt = execution_journal.record_result(session, inputs, {"success": False}, result)
        if result:
            result.update(receipt)
        invalidated = self._invalidate_rejected_observation(result)
        state = execution_journal.task_state(session)
        cart_verification.record_effects(state, self._tool_call_id(inputs))
        execution_journal.save(session, state)
        policy = getattr(self._runtime, "decision_policy", None)
        if policy is not None:
            policy.record_execution(inputs, session, {"success": False, **receipt,
                "observation_invalidated": invalidated, "observation_error": result.get("observation_error")})

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        # The rail copies the result into the tool message text, receipts and
        # evidence. Keep screenshot images out of all of those, and hand them
        # back afterwards so the agent still sends them to the model.
        inputs = getattr(ctx, "inputs", None)
        images = self._take_tool_result_images(inputs)
        try:
            await self._after_browser_tool_call(ctx)
        finally:
            if images:
                self._put_back_tool_result_images(inputs, images)
        if images:
            await self._record_screenshot_observation(ctx)

    async def _record_screenshot_observation(self, ctx: AgentCallbackContext) -> None:
        """Count a page screenshot the model is shown as an observation of the page.

        Every image still goes to the model, diagnostic ones included. Only a
        successful capture by this browser's own screenshot tool, whose receipt
        says it ran, with at least one image the model receives, counts. A
        screenshot that Playwright only saved to a file (``filename`` given)
        returns no image and records nothing.

        The screenshot result names no page, so the source is the tab that is
        current right after the capture, asked once. When that lookup fails,
        nothing is recorded: the last page seen before may not be the one shown.
        """
        session = getattr(ctx, "session", None)
        if self._open_phase_state(session) is None:
            return
        inputs = getattr(ctx, "inputs", None)
        if not self._is_browser_capture_tool(getattr(inputs, "tool_name", "")):
            return
        result = getattr(inputs, "tool_result", None)
        result = result if isinstance(result, dict) else {}
        images = tool_result_image_items(result)
        if not images or result.get("executed") is not True:
            return
        if not BrowserAgentRuntime.classify_tool_result(result)["success"]:
            return
        page = await self._current_tab_page()
        if not page.get("url"):
            return
        # Read the state again: a parallel tool call may have saved it during the lookup.
        state = self._open_phase_state(session)
        if state is None:
            return
        variant, source = self._evidence_variant_and_url(state, {"page_state": page}, {})
        image_data = "".join(str(item["data_url"]) for item in images)
        record = {
            "kind": "screenshot_observation",
            "source": source,
            "variant": variant,
            "preview": f"{len(images)} screenshot image(s) shown to the model",
            "content_hash": hashlib.sha256(image_data.encode("utf-8")).hexdigest()[:20],
            "provenance": {"tool": str(getattr(inputs, "tool_name", "") or "")},
            "query_id": str(state.get("query_id") or state.get("task_id") or ""),
            "observed_at_ms": int(time.time() * 1000),
        }
        stored = state.setdefault("structured_evidence", [])
        signature = self._evidence_signature(record)
        stored[:] = [
            item for item in stored if not isinstance(item, dict) or self._evidence_signature(item) != signature
        ]
        stored.append(record)
        stored[:] = bounded_source_records(stored, 20)
        save_phase(session, state)

    @staticmethod
    def _open_phase_state(session: Any) -> Optional[Dict[str, Any]]:
        """The browser phase state while its task is still open; None otherwise."""
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
        if not isinstance(state, dict):
            return None
        if str(state.get("status") or "").strip().lower() in _BROWSER_TERMINAL_STATUSES:
            return None
        return state

    async def _current_tab_page(self) -> Dict[str, str]:
        """The tab Playwright reports as current, from one ``browser_tabs`` list call; empty when unknown."""
        try:
            tabs = await self._runtime.call_playwright_tool("browser_tabs", {"action": "list"})
        except Exception as exc:
            # The screenshot already reached the model; only its evidence is skipped.
            logger.warning("Browser screenshot page lookup failed: %s", exc)
            return {}
        return BrowserAgentRuntime.extract_result_page(tabs)

    def _is_browser_capture_tool(self, tool_name: Any) -> bool:
        """Whether the call is a screenshot tool of this browser's own Playwright MCP server."""
        server_name = str(getattr(self._runtime.service.mcp_cfg, "server_name", "") or "").strip().lower()
        prefix = f"mcp_{server_name}_"
        name = str(tool_name or "").strip().lower()
        return bool(server_name) and name.startswith(prefix) and name[len(prefix):] in _BROWSER_SCREENSHOT_TOOL_NAMES

    @staticmethod
    def _take_tool_result_images(inputs: Any) -> list[Any]:
        """Remove the ``multimodal`` items from the tool result and return them."""
        result = getattr(inputs, "tool_result", None)
        data = result if isinstance(result, dict) else getattr(result, "data", None)
        if not isinstance(data, dict) or not isinstance(data.get("multimodal"), list):
            return []
        text_only = {key: value for key, value in data.items() if key != "multimodal"}
        if isinstance(result, BaseModel):
            inputs.tool_result = result.model_copy(update={"data": text_only})
        else:
            inputs.tool_result = text_only
        return data["multimodal"]

    @staticmethod
    def _put_back_tool_result_images(inputs: Any, images: list[Any]) -> None:
        result = getattr(inputs, "tool_result", None)
        if isinstance(result, dict):
            inputs.tool_result = {**result, "multimodal": images}
        elif isinstance(result, BaseModel) and isinstance(getattr(result, "data", None), dict):
            inputs.tool_result = result.model_copy(update={"data": {**result.data, "multimodal": images}})

    async def _after_browser_tool_call(self, ctx: AgentCallbackContext) -> None:
        self._emit_status("after_tool_call", ctx)
        inputs = getattr(ctx, "inputs", None)
        tool_name = str(getattr(inputs, "tool_name", "") or "").strip()
        tool_result = self._normalize_tool_result(getattr(inputs, "tool_result", None))
        inputs.tool_result = tool_result
        outcome = BrowserAgentRuntime.classify_tool_result(tool_result)
        session = getattr(ctx, "session", None)
        state = execution_journal.task_state(session)
        current_page = self._runtime.export_page_state()
        if outcome["success"] and self._probe_source_mismatch(state, tool_result, tool_name, current_page):
            # Validate before the policy or evidence store consumes the probe. Keep its raw
            # receipt recoverable, but do not present it as an accepted current-page read.
            expected_page = current_page if isinstance(current_page, dict) and current_page.get("url") else (
                state.get("last_page") or {}
            )
            tool_result = {
                "ok": False, "error": "browser_observation_source_mismatch",
                "executed": True, "state_changed": False,
                "expected_url": expected_page.get("url"), "observed_url": tool_result.get("url"),
                "recovery_hint": "Refresh the current page observation before using this foreign Probe result.",
                "_raw_observation": tool_result,
            }
            inputs.tool_result = tool_result
            outcome = BrowserAgentRuntime.classify_tool_result(tool_result)
        receipt = execution_journal.record_result(getattr(ctx, "session", None), inputs, outcome, tool_result)
        session = getattr(ctx, "session", None)
        state = execution_journal.task_state(session)
        cart_verification.record_effects(state, self._tool_call_id(inputs))
        execution_journal.save(session, state)
        if isinstance(tool_result, dict):
            tool_result.update(receipt)
        invalidated = self._invalidate_rejected_observation(tool_result)
        policy = getattr(self._runtime, "decision_policy", None)
        if policy is not None:
            policy.record_execution(inputs, getattr(ctx, "session", None), {
                **outcome, **receipt, "observation_invalidated": invalidated,
                "observation_error": tool_result.get("observation_error") if isinstance(tool_result, dict) else None,
            })
        if tool_name == "browser_phase":
            self._set_tool_message_outcome(inputs, success=bool(outcome["success"]),
                                          executed=receipt["executed"], state_changed=False,
                                          denied=bool(outcome["denied"]))
            self._consume_tool_call_timing(ctx, inputs)
            self._mark_action_group_call_completed(ctx, {"executed": receipt["executed"], "state_changed": False})
            return
        if outcome["denied"] or (isinstance(tool_result, dict) and tool_result.get("executed") is False):
            self._set_tool_message_outcome(
                inputs,
                success=False,
                executed=False,
                state_changed=False,
                denied=True,
            )
            self._consume_tool_call_timing(ctx, inputs)
            return

        session = getattr(ctx, "session", None)
        tool_msg = getattr(inputs, "tool_msg", None)
        content = getattr(tool_msg, "content", None)
        raw_observation = tool_result.pop("_raw_observation", None) if isinstance(tool_result, dict) else None
        if raw_observation is not None and tool_msg is not None:
            content = json.dumps(raw_observation, ensure_ascii=False, default=str)
            tool_msg.content = json.dumps(tool_result, ensure_ascii=False, default=str)
        if self._recall_tool is not None and session is not None and isinstance(content, str):
            needs_recall = len(content) > _BROWSER_OBSERVATION_MESSAGE_MAX_CHARS or "probe_" in tool_name
            if needs_recall and _contains_any_token(tool_name, _BROWSER_BOUNDED_OBSERVATION_TOOL_TOKENS):
                try:
                    handle = await self._recall_tool.persist_observation(session, content, tool_name)
                    tool_msg.metadata = {**(tool_msg.metadata or {}), "browser_raw_handle": handle}
                except (OSError, ValueError) as exc:
                    logger.warning("Browser observation recall unavailable: %s", exc)
        if raw_observation is not None:
            handle = (getattr(tool_msg, "metadata", None) or {}).get("browser_raw_handle")
            if not handle:
                # Preserve recoverability if task-scoped storage is unavailable.
                tool_result["raw_observation"] = raw_observation
                if tool_msg is not None:
                    tool_msg.content = json.dumps(tool_result, ensure_ascii=False, default=str)
        if session is not None and self._recall_tool is not None:
            self._bind_observation_recall(session)
        if outcome["success"] and isinstance(tool_result, dict):
            self._enrich_probe_result_contract(session, inputs, tool_name, tool_result)
        state_changed = self._result_may_have_changed_browser_state(
            tool_name, tool_result, outcome, getattr(inputs, "tool_args", None)
        )
        self._set_tool_message_outcome(
            inputs,
            success=bool(outcome["success"]),
            executed=receipt["executed"],
            state_changed=state_changed,
            denied=False,
        )
        if outcome["success"]:
            self._runtime.record_tool_reference_state(
                tool_name=tool_name,
                tool_args=getattr(inputs, "tool_args", None),
                tool_result=tool_result,
            )
        if outcome["success"] or state_changed:
            self._attach_page_state(inputs, tool_name, tool_result)
        if session is None:
            self._compact_large_observation_message(inputs, tool_name, tool_result)
            self._mark_action_group_call_completed(ctx, {})
            return
        evidence_args = self._tool_evidence_args(ctx, inputs)
        evidence_result = tool_result
        if isinstance(tool_result, str):
            evidence_result = {
                "ok": bool(outcome["success"]),
                "error": outcome["error"] or None,
                "result": tool_result,
                "page_state": self._runtime.export_page_state(),
            }
        recall_handle = (getattr(tool_msg, "metadata", None) or {}).get("browser_raw_handle")
        if recall_handle and isinstance(evidence_result, dict):
            evidence_result = {**evidence_result, "recall_handle": recall_handle}
        progress_delta = self._record_phase_result(
            session,
            tool_name,
            evidence_args,
            evidence_result,
        )
        progress_delta.update(
            {
                "executed": receipt["executed"],
                "execution_state": receipt["execution_state"],
                "denied": False,
                "state_changed": state_changed,
                "ambiguous": bool(not outcome["success"] and state_changed),
                "call_id": self._tool_call_id(inputs),
            }
        )
        action_class, elapsed_ms = self._consume_tool_call_timing(ctx, inputs)
        recovered = self._record_recent_action(
            session,
            tool_name=tool_name,
            tool_args=getattr(inputs, "tool_args", None),
            tool_result=evidence_result,
            action_class=str(action_class or ""),
            elapsed_ms=elapsed_ms,
            progress_delta=progress_delta,
        )
        if recovered:
            self._runtime.acknowledge_semantic_replan()
        self._compact_large_observation_message(inputs, tool_name, tool_result)
        if not self._is_browser_progress_tool(tool_name):
            self._mark_action_group_call_completed(ctx, progress_delta)
            return
        self._persist_service_progress_to_session(session)
        self._mark_action_group_call_completed(ctx, progress_delta)

    def _selected_navigation_url(self, tool_name: str, args: Any) -> str:
        """Capture the observed link before navigation replaces its registry."""
        args = self._coerce_tool_args(args)
        if "browser_navigate" in tool_name or (tool_name == "browser_page_action" and args.get("op") == "navigate"):
            return str(args.get("url") or "")
        steps = args.get("steps", []) if tool_name == "browser_batch_interact" else [{**args, "op": "click"}]
        links = []
        for step in steps:
            if step.get("op") != "click":
                continue
            control = execution_journal.step_control(self._runtime, step)
            if control.get("href"):
                links.append(str(control["href"]))
        return links[0] if len(links) == 1 else ""

    def _tool_evidence_args(self, ctx: AgentCallbackContext, inputs: Any) -> Dict[str, Any]:
        args = dict(self._coerce_tool_args(getattr(inputs, "tool_args", None)))
        extra = getattr(ctx, "extra", None)
        runtime_states = extra.get(_BROWSER_TOOL_RUNTIME_STATE_KEY) if isinstance(extra, dict) else None
        call_state = runtime_states.get(self._tool_call_id(inputs)) if isinstance(runtime_states, dict) else None
        if isinstance(call_state, dict) and call_state.get("evidence_fields"):
            args["_runtime_evidence_fields"] = list(call_state["evidence_fields"])
        if isinstance(call_state, dict) and call_state.get("source_url"):
            args["_runtime_source_url"] = call_state["source_url"]
        if isinstance(call_state, dict) and call_state.get("selected_url"):
            args["_runtime_selected_url"] = call_state["selected_url"]
        return args

    @classmethod
    def _enrich_probe_result_contract(
        cls,
        session: Any,
        inputs: Any,
        tool_name: str,
        tool_result: Dict[str, Any],
    ) -> None:
        if "probe_cards" not in str(tool_name or "").strip().lower():
            return
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
        state = state if isinstance(state, dict) else {}
        requested_count = int(state.get("requested_result_count") or 0)
        observed_count = int(tool_result.get("observed_count") or 0)
        diagnostics = tool_result.get("diagnostics")
        diagnostics = dict(diagnostics) if isinstance(diagnostics, dict) else {}
        diagnostics.update(
            {
                "requested_count": requested_count,
                "observed_count": observed_count,
            }
        )

        current_classes = cls._probe_card_classifications(tool_result.get("cards"))
        conflicts = cls._probe_classification_conflicts(state, current_classes)
        has_conflict = bool(conflicts or diagnostics.get("classification_conflict"))
        if has_conflict:
            diagnostics["classification_conflict"] = True
            if conflicts:
                diagnostics["classification_conflicts"] = conflicts
            fallback_count = int(state.get("probe_classification_fallback_count") or 0)
            if fallback_count < 1:
                diagnostics["recommended_fallback"] = "one_precise_probe"
                state["probe_classification_fallback_count"] = fallback_count + 1
            else:
                diagnostics["recommended_fallback"] = "retain_unknown_classification"
            diagnostics["precise_fallback_remaining"] = max(
                0,
                1 - int(state.get("probe_classification_fallback_count") or 0),
            )
        tool_result["requested_count"] = requested_count
        tool_result["observed_count"] = observed_count
        tool_result["diagnostics"] = diagnostics
        page_state = tool_result.get("page_state")
        if isinstance(page_state, dict):
            page_state["requested_count"] = requested_count
            page_state["observed_count"] = observed_count
            if has_conflict:
                page_state["classification_conflict"] = True
        state["last_card_probe"] = {
            "url": str(tool_result.get("url") or ""),
            "generation_id": str(tool_result.get("generation_id") or ""),
            "classifications": current_classes,
        }
        if session is not None:
            save_phase(session, state)
        cls._rewrite_tool_message_contract(inputs, tool_result)

    @staticmethod
    def _probe_classification_conflicts(
        state: Dict[str, Any],
        current_classes: Dict[str, str],
    ) -> list[str]:
        previous_probe = state.get("last_card_probe")
        previous_probe = previous_probe if isinstance(previous_probe, dict) else {}
        previous_classes = previous_probe.get("classifications")
        previous_classes = previous_classes if isinstance(previous_classes, dict) else {}
        return [
            identity
            for identity, classification in current_classes.items()
            if identity in previous_classes and previous_classes[identity] != classification
        ][:5]

    @staticmethod
    def _probe_card_classifications(cards: Any) -> Dict[str, str]:
        classifications: Dict[str, str] = {}
        for card in cards if isinstance(cards, list) else []:
            if not isinstance(card, dict):
                continue
            identity = " ".join(
                str(card.get("primary_link") or card.get("href") or card.get("title") or "").split()
            ).lower()[:300]
            if not identity:
                continue
            classifications[identity] = ":".join(
                (
                    str(card.get("region") or ""),
                    str(card.get("kind") or ""),
                    str(bool(card.get("is_ad"))).lower(),
                )
            )
        return classifications

    @staticmethod
    def _rewrite_tool_message_contract(inputs: Any, tool_result: Dict[str, Any]) -> None:
        tool_msg = getattr(inputs, "tool_msg", None)
        content = getattr(tool_msg, "content", None)
        if tool_msg is None or not isinstance(content, str):
            return
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError):
            return
        if not isinstance(parsed, dict):
            return
        for key in ("requested_count", "observed_count", "diagnostics"):
            parsed[key] = tool_result.get(key)
        tool_msg.content = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))

    def _consume_tool_call_timing(self, ctx: AgentCallbackContext, inputs: Any) -> tuple[str, int]:
        extra = getattr(ctx, "extra", None)
        tool_runtime_state = extra.get(_BROWSER_TOOL_RUNTIME_STATE_KEY, {}) if isinstance(extra, dict) else {}
        call_state = (
            tool_runtime_state.pop(self._tool_call_id(inputs), {})
            if isinstance(tool_runtime_state, dict)
            else {}
        )
        if isinstance(extra, dict) and not tool_runtime_state:
            extra.pop(_BROWSER_TOOL_RUNTIME_STATE_KEY, None)
        started_at = call_state.get("started_at") if isinstance(call_state, dict) else None
        action_class = str(call_state.get("action_class") or "") if isinstance(call_state, dict) else ""
        elapsed_ms = int(max(0.0, (time.perf_counter() - started_at) * 1000)) if started_at else 0
        if started_at:
            result = getattr(inputs, "tool_result", None)
            result = result if isinstance(result, dict) else {}
            metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
            browser_agent_log_info("[BROWSER_TIMING] %s", json.dumps({
                "component": "tool_lifecycle", "call_id": self._tool_call_id(inputs),
                "tool": str(getattr(inputs, "tool_name", "")), "elapsed_ms": elapsed_ms,
                "executor_ms": metrics.get("executor_elapsed_ms"),
                "wait_ms": sum(c.get("elapsed_ms", 0) for c in result.get("conditions") or []
                               if isinstance(c, dict) and type(c.get("elapsed_ms", 0)) in {int, float}),
                "execution_state": result.get("execution_state"),
            }))
        return action_class, elapsed_ms

    def _invalidate_rejected_observation(self, result: Any) -> bool:
        if not isinstance(result, dict):
            return False
        codes = {"browser_policy_target_changed", "browser_policy_stale_page", "browser_policy_stale_node",
                 "browser_policy_stale_target", "stale_hover_target", "observed_tab_changed",
                 "browser_observation_stale"}
        stale = None
        # Partial batches may contain a rejected stale step after successful actions.
        # Keep the batch ACK facts; invalidate only its now-disproved observation basis.
        for item in [result, *(result.get("steps") or [])]:
            if not isinstance(item, dict) or item.get("executed") is not False:
                continue
            error = item.get("error")
            message = error.get("message", "") if isinstance(error, dict) else error
            reason = str(item.get("reason") or message or "")
            reason = reason.removeprefix("batch_target_validation_failed: ")
            code = re.split(r"[:;\s]", reason, maxsplit=1)[0]
            if code in codes:
                detail = re.sub(r"[^a-zA-Z0-9_: -]", "", reason.split(";", 1)[0])[:160]
                stale = {"code": "browser_observation_stale", "reason": detail}
                break
            # Compatibility for already emitted PageState errors, not page text or unknown IDs.
            if re.fullmatch(r"Stale PageState generation g\d+; current generation is g\d+\. "
                            r"Probe or snapshot the current page again\.", reason):
                stale = {"code": "browser_observation_stale", "reason": "generation"}
                break
        if stale is None:
            return False
        page = self._runtime.ensure_page_state()
        page.decision_snapshot = {"invalidated": stale["code"], "reason": stale["reason"]}
        page.card_probe_cache = {}
        page.listing_stale = True
        if page.read_observation:
            page.read_observation["interaction_revision"] = -1  # Historical text remains available, never a fresh view.
        self._runtime.clear_post_observation()
        result["observation_invalidated"] = True
        result["observation_error"] = stale
        result["recovery_hint"] = "Refresh the shared observation once before deciding again; do not replay the action."
        return True

    @staticmethod
    def _set_tool_message_outcome(
        inputs: Any,
        *,
        success: bool,
        executed: bool | None,
        state_changed: bool,
        denied: bool,
    ) -> None:
        tool_msg = getattr(inputs, "tool_msg", None)
        if tool_msg is None:
            return
        metadata = dict(tool_msg.metadata) if isinstance(tool_msg.metadata, dict) else {}
        result = getattr(inputs, "tool_result", None)
        if isinstance(result, dict) and result.get("observation_invalidated"):
            metadata["observation_invalidated"] = True
        if isinstance(result, dict) and result.get("execution_state"):
            metadata["execution_state"] = result["execution_state"]
            tool_msg.content = json.dumps(result, ensure_ascii=False, default=str)
        metadata.update(
            {
                "success": success,
                "executed": executed,
                "state_changed": state_changed,
                "denied": denied,
            }
        )
        tool_msg.metadata = metadata

    @staticmethod
    def _compact_large_observation_message(inputs: Any, tool_name: str, tool_result: Any) -> None:
        """Bound one model-visible raw observation after runtime evidence extraction."""

        tool_msg = getattr(inputs, "tool_msg", None)
        content = getattr(tool_msg, "content", None)
        if tool_msg is None or not isinstance(content, str):
            return
        if not _contains_any_token(
            str(tool_name or "").strip().lower(),
            _BROWSER_BOUNDED_OBSERVATION_TOOL_TOKENS,
        ):
            return
        if len(content) <= _BROWSER_OBSERVATION_MESSAGE_MAX_CHARS:
            return

        handle = (getattr(tool_msg, "metadata", None) or {}).get("browser_raw_handle")
        if not handle:
            # A storage failure must not silently discard the only available observation.
            return

        audit = write_browser_agent_audit_artifact("large_browser_observation", tool_result)
        payload = {
            "ok": BrowserAgentRuntime.tool_result_succeeded(tool_result),
            "observation": "bounded_browser_tool_result",
            "tool": str(tool_name or "").rsplit("_", 1)[-1],
            "truncated": True,
            "original_chars": len(content),
            "recall_handle": handle,
            "preview_head": content[:6_000],
            "preview_tail": content[-2_000:],
            "note": (
                "Runtime evidence and targets were recorded before compaction. "
                "Use browser_working_context and browser_state for subsequent actions."
            ),
        }
        if audit:
            payload["audit"] = audit
        rendered = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(rendered) > _BROWSER_OBSERVATION_MESSAGE_MAX_CHARS:
            payload["preview_head"] = content[:4_000]
            payload["preview_tail"] = content[-1_000:]
            rendered = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(rendered) > _BROWSER_OBSERVATION_MESSAGE_MAX_CHARS:
            payload["preview_head"] = content[:2_000]
            payload.pop("preview_tail", None)
            rendered = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(rendered) > _BROWSER_OBSERVATION_MESSAGE_MAX_CHARS:
            payload.pop("preview_head", None)
            rendered = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        tool_msg.content = rendered

    @classmethod
    def _result_may_have_changed_browser_state(
        cls,
        tool_name: str,
        tool_result: Any,
        outcome: Dict[str, Any],
        tool_args: Any = None,
    ) -> bool:
        if not cls._tool_may_change_browser_state(tool_name):
            return False
        args = cls._coerce_tool_args(tool_args)
        tab_select = tool_name.endswith("browser_tabs") and args.get("action") == "select"
        if not tab_select and not execution_journal.is_write(tool_name, args) and cls._is_read_only_recovery(
            tool_name, args
        ):
            return False
        if outcome.get("success"):
            return True
        if outcome.get("timed_out"):
            return True
        if not isinstance(tool_result, dict):
            return False
        if str(tool_result.get("status") or "").strip().lower() != "partial":
            return False
        for step in tool_result.get("steps") or []:
            if not isinstance(step, dict) or step.get("ok") is not True:
                continue
            if str(step.get("op") or "").strip().lower() in _BATCH_MUTATING_TARGET_OPS:
                return True
        return False

    @staticmethod
    def _tool_call_id(inputs: Any) -> str:
        tool_call = getattr(inputs, "tool_call", None)
        call_id = str(getattr(tool_call, "id", "") or "").strip()
        return call_id or f"tool-context-{id(inputs)}"

    @classmethod
    def _denial_code(cls, message: str) -> str:
        normalized = str(message or "").lower()
        if "already" in normalized and "browser task" in normalized:
            return "browser_task_terminal"
        if "semantic" in normalized or "replan" in normalized:
            return "browser_replan_required"
        if "budget exhausted" in normalized:
            return "browser_phase_budget_exhausted"
        if "browser_progress" in normalized:
            return "browser_progress_is_text_protocol"
        if "screenshot input" in normalized:
            return "browser_image_input_unavailable"
        if "known url" in normalized:
            return "browser_direct_navigation_required"
        return "browser_action_denied"

    def _deny_tool_call(self, ctx: AgentCallbackContext, exc: Exception) -> None:
        inputs = getattr(ctx, "inputs", None)
        session = getattr(ctx, "session", None)
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
        state = state if isinstance(state, dict) else {}
        status = str(state.get("status") or "in_progress").strip().lower()
        payload = {
            "ok": False,
            "status": "denied",
            "executed": False,
            "state_changed": False,
            "denied": True,
            "error": {
                "code": self._denial_code(str(exc)),
                "message": str(exc),
                "terminal": status in _BROWSER_TERMINAL_STATUSES,
                "replan_required": bool(state.get("replan_required")),
            },
            "runtime_state": {
                "task_status": status,
                "current_phase": state.get("current_phase"),
                "next_action_class": state.get("next_action_class"),
                "blockers": list(state.get("blockers") or [])[:10],
            },
        }
        target_match = re.search(r"\bt_g\d+_\d+\b", str(exc))
        if target_match is not None:
            payload["runtime_state"].update(
                self._runtime.target_recovery_state(target_match.group(0))
            )
        call_id = self._tool_call_id(inputs)
        inputs.tool_result = payload
        inputs.tool_msg = ToolMessage(
            content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            tool_call_id=call_id,
            metadata={
                "executed": False,
                "state_changed": False,
                "denied": True,
            },
        )
        extra = getattr(ctx, "extra", None)
        if isinstance(extra, dict):
            extra.setdefault(_BROWSER_SKIP_TOOL_CALLS_KEY, {})[call_id] = True
        self._mark_action_group_call_completed(
            ctx,
            {
                "executed": False,
                "state_changed": False,
                "denied": True,
                "new_evidence_fields": [],
            },
        )

    @staticmethod
    def _tool_may_change_browser_state(tool_name: str) -> bool:
        normalized = str(tool_name or "").strip().lower()
        observation_tokens = (
            "browser_probe_cards",
            "browser_probe_interactives",
            "browser_snapshot",
            "browser_find",
            "browser_phase",
        )
        return not _contains_any_token(normalized, observation_tokens)

    def _canonicalize_tool_name(self, tool_name: str) -> str:
        canonical = canonicalize_playwright_tool_name(tool_name)
        normalized = canonical.strip().lower()
        for prefix in ("mcp_playwright-official_", "playwright-official_"):
            local_name = normalized.removeprefix(prefix)
            if local_name != normalized and local_name in _BROWSER_RUNTIME_TOOL_NAMES:
                return local_name
        if not normalized.startswith("browser_") or normalized in _BROWSER_RUNTIME_TOOL_NAMES:
            return canonical
        configured = set(self._runtime.service.allowed_tool_names or CORE_BROWSER_TOOL_NAMES)
        if normalized not in configured:
            return canonical
        server_name = str(getattr(self._runtime.service.mcp_cfg, "server_name", "") or "").strip()
        if not server_name:
            return canonical
        return f"mcp_{server_name}_{normalized}"

    def _mark_action_group_call_completed(
        self,
        ctx: AgentCallbackContext,
        progress_delta: Dict[str, Any],
    ) -> None:
        extra = getattr(ctx, "extra", None)
        if not isinstance(extra, dict):
            return
        call_id = self._tool_call_id(getattr(ctx, "inputs", None))
        group_by_call = extra.get(_BROWSER_ACTION_GROUP_BY_CALL_KEY)
        group_id = group_by_call.pop(call_id, "") if isinstance(group_by_call, dict) else ""
        groups = extra.get(_BROWSER_ACTION_GROUP_RESULTS_KEY)
        group = groups.get(group_id) if isinstance(groups, dict) and group_id else None
        if isinstance(group, dict):
            completed = group.setdefault("completed", [])
            if call_id not in completed:
                completed.append(call_id)
            if progress_delta.get("executed") is False:
                denied = group.setdefault("denied", [])
                if call_id not in denied:
                    denied.append(call_id)
            elif progress_delta.get("executed") is True:
                executed = group.setdefault("executed", [])
                if call_id not in executed:
                    executed.append(call_id)
            if progress_delta.get("state_changed") is True:
                group["state_changed"] = True
            evidence_fields = group.setdefault("evidence_fields", [])
            for field_name in progress_delta.get("new_evidence_fields") or []:
                if field_name not in evidence_fields:
                    evidence_fields.append(field_name)
            if set(completed) >= set(group.get("expected") or []):
                group["ready"] = True
                session = getattr(ctx, "session", None)
                state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
                if isinstance(state, dict):
                    state["last_action_group"] = {
                        "action_group_id": group_id,
                        "call_count": len(group.get("expected") or []),
                        "executed_count": len(group.get("executed") or []),
                        "denied_count": len(group.get("denied") or []),
                        "state_changed": bool(group.get("state_changed")),
                        "evidence_fields": evidence_fields[:32],
                    }
                    save_phase(session, state)
                groups.pop(group_id, None)
                if not groups:
                    extra.pop(_BROWSER_ACTION_GROUP_RESULTS_KEY, None)
        if isinstance(group_by_call, dict) and not group_by_call:
            extra.pop(_BROWSER_ACTION_GROUP_BY_CALL_KEY, None)

    def _attach_page_state(
        self,
        inputs: Any,
        tool_name: str,
        tool_result: Any,
    ) -> None:
        normalized_name = str(tool_name or "").strip().lower()
        page_state_tokens = (
            "browser_navigate",
            "browser_tabs",
            "browser_snapshot",
            "browser_find",
            "browser_evaluate",
            "browser_probe_",
            "browser_batch_interact",
        )
        if not _contains_any_token(normalized_name, page_state_tokens):
            return

        page_state = self._runtime.export_page_state()
        if not isinstance(page_state, dict):
            return
        already_embedded = isinstance(tool_result, dict) and isinstance(
            tool_result.get("page_state"),
            dict,
        )
        if isinstance(tool_result, dict) and not already_embedded:
            tool_result["page_state"] = page_state

        tool_msg = getattr(inputs, "tool_msg", None)
        content = getattr(tool_msg, "content", None)
        if tool_msg is None or not isinstance(content, str):
            return
        summary = {key: value for key, value in page_state.items() if key not in {"cards", "interactives"}}
        # The current-state processor owns the sole full PageState projection.
        # Tool messages contain new data, not cached cards from previous actions.
        if isinstance(tool_result, dict):
            projected = dict(tool_result)
            projected["page_state"] = summary
            if "probe_interactives" in normalized_name:
                visible_keys = {
                    "target_id", "generation_id", "role", "accessible_name", "text", "kind", "region",
                    "match_count", "visible", "enabled", "actionable", "selected", "selected_source", "href",
                    "requires_scroll", "in_viewport", "actionability_reason",
                }
                projected["elements"] = [
                    {key: (value[:160] if isinstance(value, str) and key != "href" else value)
                     for key, value in item.items() if key in visible_keys}
                    for item in tool_result.get("elements", [])[:30] if isinstance(item, dict)
                ]
            handle = (getattr(tool_msg, "metadata", None) or {}).get("browser_raw_handle")
            if handle:
                projected["recall_handle"] = handle
            tool_msg.content = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
            return
        marker = (
            f"\n<{_BROWSER_PAGE_STATE_TAG}>"
            f"{json.dumps(summary, ensure_ascii=False, separators=(',', ':'))}"
            f"</{_BROWSER_PAGE_STATE_TAG}>"
        )
        if f"<{_BROWSER_PAGE_STATE_TAG}>" not in content:
            tool_msg.content = content.rstrip() + marker

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        try:
            session = getattr(ctx, "session", None)
            result = getattr(getattr(ctx, "inputs", None), "result", None)
            if session is None or not isinstance(result, dict):
                return

            session_id = session.get_session_id()
            self._hydrate_service_progress_from_session(session)
            output_text = str(result.get("output") or "")
            clean_output, progress_payload = self._extract_progress_payload(output_text)
            if clean_output != output_text:
                result["output"] = clean_output

            if progress_payload is not None:
                self._apply_worker_progress_to_task_state(session, progress_payload, clean_output)
                if self._finalize_terminal_invoke(session, result, clean_output):
                    return
                progress_state = self._load_progress_state(session)
                parsed_progress = self._build_progress_result(progress_state, clean_output)
                self._runtime.service.set_progress_state(session_id, progress_state)
                exported = progress_state.to_dict()
                if self._runtime.service.should_treat_as_completed(parsed_progress) and clean_output.strip():
                    result["result_type"] = "answer"
                    result["progress_state"] = exported
                    self._clear_progress_state(session)
                    return

                failure_summary = self._runtime.service.build_failure_summary(
                    task=self._load_task_text(session),
                    error=str(parsed_progress.get("error") or "browser_task_incomplete"),
                    page_url=progress_state.last_page_url if progress_state is not None else "",
                    page_title=progress_state.last_page_title if progress_state is not None else "",
                    final=clean_output,
                    screenshot=progress_state.last_screenshot if progress_state is not None else None,
                    attempt=1,
                    progress_state=progress_state,
                )
                result["result_type"] = "error"
                result["failure_summary"] = failure_summary
                result["progress_state"] = exported
                result["output"] = failure_summary if not clean_output else f"{clean_output}\n\n{failure_summary}"
                self._persist_service_progress_to_session(session)
                return

            if self._is_max_iteration_result(result):
                if self._terminalize_invoke_failure(session, "max_iterations_reached"):
                    if self._finalize_terminal_invoke(session, result, clean_output):
                        return
                progress_state = self._load_progress_state(session)
                self._runtime.service.set_progress_state(session_id, progress_state)
                failure_summary = self._runtime.service.build_failure_summary(
                    task=self._load_task_text(session),
                    error="max_iterations_reached",
                    page_url=progress_state.last_page_url if progress_state is not None else "",
                    page_title=progress_state.last_page_title if progress_state is not None else "",
                    final=clean_output or output_text,
                    screenshot=progress_state.last_screenshot if progress_state is not None else None,
                    attempt=1,
                    progress_state=progress_state,
                )
                result["failure_summary"] = failure_summary
                result["progress_state"] = progress_state.to_dict()
                result["output"] = failure_summary
                self._persist_service_progress_to_session(session)
                return

            if str(result.get("result_type", "")).lower() == "answer":
                task_state = session.get_state(_BROWSER_PHASE_STATE_KEY)
                if not isinstance(task_state, dict) or not task_state:
                    self._clear_progress_state(session)
                    return
                self._apply_worker_progress_to_task_state(
                    session,
                    {"status": "completed"},
                    clean_output,
                )
                if self._finalize_terminal_invoke(session, result, clean_output):
                    return
                progress_state = self._load_progress_state(session)
                exported = progress_state.to_dict()
                parsed_progress = self._build_progress_result(progress_state, clean_output)
                if self._runtime.service.should_treat_as_completed(parsed_progress) and clean_output.strip():
                    result["progress_state"] = exported
                    self._clear_progress_state(session)
                    return
                failure_summary = self._runtime.service.build_failure_summary(
                    task=self._load_task_text(session),
                    error="empty_or_unverified_browser_result",
                    page_url=progress_state.last_page_url,
                    page_title=progress_state.last_page_title,
                    final=clean_output,
                    screenshot=progress_state.last_screenshot,
                    attempt=1,
                    progress_state=progress_state,
                )
                result["result_type"] = "error"
                result["failure_summary"] = failure_summary
                result["progress_state"] = exported
                result["output"] = failure_summary if not clean_output else f"{clean_output}\n\n{failure_summary}"
                self._persist_service_progress_to_session(session)
                return

            progress_state = self._load_progress_state(session)
            if str(result.get("result_type") or "").lower() == "error":
                self._terminalize_invoke_failure(session, "browser_execution_error")
            if self._finalize_terminal_invoke(session, result, clean_output):
                return
            exported = progress_state.to_dict() if not progress_state.is_empty() else None
            if exported:
                self._runtime.service.set_progress_state(session_id, progress_state)
                result["progress_state"] = exported
                self._persist_service_progress_to_session(session)

        finally:
            self._emit_status("after_invoke", ctx)
            extra = getattr(ctx, "extra", None)
            if isinstance(extra, dict):
                try:
                    if extra.pop("_browser_owns_task_turn", False):
                        await self._runtime.release_task_resources()
                finally:
                    token = extra.pop(_BROWSER_LOG_CONTEXT_TOKEN_KEY, None)
                    if token is not None:
                        reset_browser_agent_log_context(token)

    def _finalize_terminal_invoke(
        self,
        session: Any,
        result: Dict[str, Any],
        model_summary: str,
    ) -> bool:
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
        if not isinstance(state, dict):
            return False
        status = str(state.get("status") or "").strip().lower()
        if status not in _BROWSER_TERMINAL_STATUSES:
            return False
        output, payload = self._render_authoritative_terminal_output(state, model_summary)
        status = payload["status"]
        if state.get("status") != status:
            state.update(status=status, terminal_reason=payload.get("terminal_reason"))
            save_phase(session, state)
        progress_state = self._load_progress_state(session)
        result["output"] = output
        result["result_type"] = "answer" if status == "completed" else "error"
        result["error"] = None if status == "completed" else "browser_task_incomplete"
        result["progress_state"] = progress_state.to_dict()
        result["authoritative_browser_result"] = payload
        if status == "completed":
            self._clear_progress_state(session, preserve_task=True)
        else:
            result["failure_summary"] = self._runtime.service.build_failure_summary(
                task=self._load_task_text(session),
                error="browser_task_incomplete",
                page_url=progress_state.last_page_url,
                page_title=progress_state.last_page_title,
                final="",
                screenshot=progress_state.last_screenshot,
                attempt=1,
                progress_state=progress_state,
            )
            self._persist_service_progress_to_session(session)
        return True

    @staticmethod
    def _normalize_tool_result(tool_result: Any) -> Any:
        outcome = BrowserAgentRuntime.classify_tool_result(tool_result)
        data = getattr(tool_result, "data", None)
        normalized = data if data is not None else tool_result
        if outcome["success"]:
            return normalized
        if isinstance(normalized, dict):
            result = dict(normalized)
        else:
            result = {"raw_result": str(normalized or "")[:2_000]}
        result["ok"] = False
        result.setdefault("status", "denied" if outcome["denied"] else "failed")
        if not result.get("error"):
            result["error"] = outcome["error"] or "browser tool failed"
        if outcome["denied"]:
            result.setdefault("denied", True)
            result.setdefault("executed", False)
            result.setdefault("state_changed", False)
        if outcome["timed_out"]:
            result["timed_out"] = True
        return result

    def _normalize_playwright_ref_args(self, tool_name: str, tool_args: Any) -> Any:
        """Rewrite aliases and resolve PageState targets for direct MCP tools."""
        normalized_name = str(tool_name or "").strip().lower()
        if "playwright" not in normalized_name or "browser_" not in normalized_name:
            return tool_args

        original_is_json = isinstance(tool_args, str)
        if original_is_json:
            try:
                parsed = json.loads(tool_args)
            except ValueError:
                return tool_args
        elif isinstance(tool_args, dict):
            parsed = dict(tool_args)
        else:
            return tool_args
        if not isinstance(parsed, dict):
            return tool_args

        parsed, changed = self._normalize_playwright_target_payload(parsed)
        if normalized_name.endswith("browser_snapshot") and "element" in parsed:
            parsed.pop("element")
            changed = True
        if normalized_name.endswith("browser_snapshot") and "filename" in parsed:
            # Keep native AX readable. The existing task-scoped recall persists large results.
            parsed.pop("filename")
            changed = True
        if normalized_name.endswith("browser_evaluate"):
            if "field" in parsed:
                parsed.pop("field", None)
                changed = True
            fields = parsed.get("fields")
            if isinstance(fields, list) and all(isinstance(field_name, str) for field_name in fields):
                parsed.pop("fields", None)
                changed = True
        if not changed:
            normalized_args = tool_args
        elif original_is_json:
            normalized_args = json.dumps(parsed, ensure_ascii=False)
        else:
            normalized_args = parsed
        return normalized_args

    def _normalize_playwright_target_payload(
        self,
        tool_args: Dict[str, Any],
    ) -> tuple[Dict[str, Any], bool]:
        parsed = dict(tool_args)
        changed = self._normalize_playwright_target_aliases(parsed)
        for key in _BROWSER_REF_TARGET_KEYS:
            value = str(parsed.get(key) or "").strip()
            if not value.startswith("t_g"):
                continue
            target = self._runtime.resolve_model_target_id(value)
            executable_target = str(target.ref or target.selector or "").strip()
            if not executable_target:
                raise ValueError(f"PageState target_id {target.target_id} has no executable locator.")
            parsed[key] = executable_target
            element_key = {
                "target": "element",
                "startTarget": "startElement",
                "endTarget": "endElement",
            }.get(key)
            if element_key and not str(parsed.get(element_key) or "").strip():
                parsed[element_key] = str(target.text or target.kind or target.target_id)[:200]
            changed = True

        fields = parsed.get("fields")
        if isinstance(fields, list):
            normalized_fields = []
            for field in fields:
                if not isinstance(field, dict):
                    normalized_fields.append(field)
                    continue
                nested, nested_changed = self._normalize_playwright_target_payload(field)
                normalized_fields.append(nested)
                changed = changed or nested_changed
            parsed["fields"] = normalized_fields
        return parsed, changed

    @staticmethod
    def _normalize_playwright_target_aliases(parsed: Dict[str, Any]) -> bool:
        changed = False

        if "target_id" in parsed:
            parsed["target"] = parsed.pop("target_id")
            changed = True
        if "generation_id" in parsed:
            parsed.pop("generation_id", None)
            changed = True

        for alias, target_key in _BROWSER_REF_ALIAS_KEYS.items():
            if alias not in parsed:
                continue
            if target_key not in parsed:
                parsed[target_key] = parsed[alias]
            parsed.pop(alias, None)
            changed = True

        for key in _BROWSER_REF_TARGET_KEYS:
            value = parsed.get(key)
            if not isinstance(value, str):
                continue
            match = _BROWSER_EXPLICIT_REF_RE.fullmatch(value)
            if match is None:
                continue
            parsed[key] = match.group(1)
            changed = True
        return changed

    @staticmethod
    def _extract_playwright_ref_values(tool_args: Any) -> tuple[str, ...]:
        if isinstance(tool_args, str):
            try:
                parsed = json.loads(tool_args)
            except ValueError:
                return ()
        else:
            parsed = tool_args
        if not isinstance(parsed, dict):
            return ()
        values: list[str] = []
        for key in _BROWSER_REF_TARGET_KEYS:
            value = parsed.get(key)
            if not isinstance(value, str):
                continue
            normalized = value.strip()
            if normalized:
                values.append(normalized)
        return tuple(values)

    @staticmethod
    def _is_browser_progress_tool(tool_name: str) -> bool:
        name = (tool_name or "").strip().lower()
        if not name:
            return False
        if name in {
            "browser_cancel_run",
            "browser_clear_cancel",
            "browser_list_custom_actions",
            "browser_runtime_health",
        }:
            return False
        return name.startswith("browser_") or ".browser_" in name

    @staticmethod
    def _extract_progress_payload(output_text: str) -> tuple[str, Optional[Dict[str, Any]]]:
        text = str(output_text or "")
        match = _BROWSER_PROGRESS_TAG_RE.search(text)
        if match is None:
            return text, None
        payload_text = match.group(1).strip()
        try:
            payload = json.loads(payload_text)
        except json.JSONDecodeError:
            return text, None
        cleaned = _BROWSER_PROGRESS_TAG_RE.sub("", text, count=1).strip()
        return cleaned, payload if isinstance(payload, dict) else None

    @staticmethod
    def _build_progress_result(
        progress_state: BrowserTaskProgressState,
        clean_output: str,
    ) -> Dict[str, Any]:
        """Build completion output from runtime-owned progress only."""

        status = str(progress_state.status or "").strip().lower() or "partial"
        progress = progress_state.to_dict()
        return {
            "ok": status == "completed",
            "status": status,
            "progress": progress,
            "final": clean_output,
            "error": None if status == "completed" else "browser_task_incomplete",
        }

    @classmethod
    def _apply_worker_progress_to_task_state(
        cls,
        session: Any,
        payload: Dict[str, Any],
        final: str,
    ) -> None:
        """Preserve worker judgment unless an execution or explicit output contract fails."""

        state = session.get_state(_BROWSER_PHASE_STATE_KEY)
        if not isinstance(state, dict):
            return
        reported_status = str(payload.get("status") or "partial").strip().lower()
        state["worker_reported_status"] = reported_status
        reported_blockers = payload.get("blockers") or payload.get("missing_requirements") or []
        if isinstance(reported_blockers, str):
            reported_blockers = [reported_blockers]
        state["worker_reported_blockers"] = [str(item)[:300] for item in reported_blockers if str(item).strip()][:10]
        next_action = payload.get("next_action") or payload.get("next_step")
        if next_action:
            state["worker_reported_next_action"] = str(next_action)[:200]
        if final:
            state["last_worker_final"] = str(final)[:8_000]

        current_status = str(state.get("status") or "in_progress").strip().lower()
        if current_status in _BROWSER_TERMINAL_STATUSES:
            save_phase(session, state)
            return

        if cls._has_unfinished_tool_intent(final):
            state["status"] = "partial"
            state["next_action_class"] = "finish"
            state["terminal_reason"] = "model_tool_protocol_error"
            save_phase(session, state)
            return

        runtime_blockers = [str(item) for item in state.get("blockers") or [] if str(item).strip()]
        missing_fields = cls._missing_completion_requirements(state)
        contract_missing = cls._business_missing_requirements(state)
        missing_fields = list(dict.fromkeys([*missing_fields, *contract_missing]))
        unavailable_slots = cls._unavailable_evidence_slots(state)
        evidence_available = cls._has_task_evidence(state)
        # Legacy explicit progress-tool completion can return actual extracted values.
        # Passive page metadata is not an answer; empty model responses are handled earlier.
        has_typed_answer = any(
            isinstance(record, dict) and record.get("kind") != "page_metadata"
            and (record.get("value") not in (None, "", [], {}) or record.get("values"))
            for record in [*(state.get("evidence_slots") or []), *(state.get("structured_evidence") or [])]
        )
        completion_requirements_met = (
            bool(final.strip() or has_typed_answer)
            and not runtime_blockers
            and not missing_fields
            and not unavailable_slots
            and evidence_available
        )
        if reported_status == "completed" and completion_requirements_met:
            state["status"] = "completed"
            state["replan_required"] = False
            state["replan_trial_pending"] = False
            state["next_action_class"] = "finish"
            state["terminal_reason"] = "worker_completed_with_observations"
        elif reported_status in _BROWSER_TERMINAL_STATUSES:
            state["status"] = "blocked" if runtime_blockers or reported_status == "blocked" else "partial"
            state["next_action_class"] = "finish"
            state["terminal_reason"] = "runtime_blocked" if runtime_blockers else (
                "worker_reported_incomplete" if reported_status != "completed"
                else "model_output_empty" if not final.strip()
                else "no_task_observation" if not evidence_available
                else "runtime_completion_requirements_missing"
            )
            if runtime_blockers:
                state["blockers"] = runtime_blockers[:10]
        save_phase(session, state)


    @staticmethod
    def _is_max_iteration_result(result: Dict[str, Any]) -> bool:
        output = str(result.get("output") or "").strip()
        result_type = str(result.get("result_type") or "").strip().lower()
        return result_type == "error" and MAX_ITERATION_MESSAGE.lower() in output.lower()

    @staticmethod
    def _load_task_text(session: Any) -> str:
        if session is None:
            return ""
        return str(session.get_state(_BROWSER_PROGRESS_TASK_KEY) or "").strip()

    @staticmethod
    def _load_progress_state(session: Any) -> BrowserTaskProgressState:
        if session is None:
            return BrowserTaskProgressState()
        task_state = session.get_state(_BROWSER_PHASE_STATE_KEY)
        if isinstance(task_state, dict) and task_state:
            return BrowserTaskProgressState.from_task_state(task_state)
        return BrowserTaskProgressState.from_dict(session.get_state(_BROWSER_PROGRESS_STATE_KEY))

    def _hydrate_service_progress_from_session(self, session: Any) -> BrowserTaskProgressState:
        session_id = session.get_session_id()
        progress_state = self._load_progress_state(session)
        if progress_state.is_empty():
            self._runtime.service.clear_progress_state(session_id)
            return progress_state
        self._runtime.service.set_progress_state(session_id, progress_state)
        return progress_state

    def _persist_service_progress_to_session(self, session: Any) -> None:
        if session is None:
            return
        session_id = session.get_session_id()
        progress_state = self._load_progress_state(session)
        if progress_state.is_empty():
            self._runtime.service.clear_progress_state(session_id)
            exported: Dict[str, Any] = {}
        else:
            self._runtime.service.set_progress_state(session_id, progress_state)
            exported = progress_state.to_dict()
        session.update_state({_BROWSER_PROGRESS_STATE_KEY: None})
        session.update_state(
            {
                _BROWSER_PROGRESS_STATE_KEY: exported,
            }
        )

    @staticmethod
    def _retire_inferred_requirements(state: dict[str, Any]) -> None:
        """Retire old inferred checklists while preserving their source records."""
        if state.get("requirements_source") != "inferred":
            return
        state.update(requirements_source="observations", required_fields=[], required_evidence_slots=[],
                     requested_result_count=0, field_coverage=[])
        state.pop("acceptance_evidence", None)
        state["blockers"] = [b for b in state.get("blockers") or []
                             if not str(b).startswith(("missing_required_field:", "missing_evidence_slot:"))]

    def _ensure_task_state(
        self, session: Any, task: str, *, resume: bool = False, original_goal: str | None = None,
    ) -> Dict[str, Any]:
        normalized_task = str(task or "").strip()
        state = session.get_state(_BROWSER_PHASE_STATE_KEY)
        if isinstance(state, dict) and state.get("requirements_source") == "inferred":
            self._retire_inferred_requirements(state)
            save_phase(session, state)
        if isinstance(state, dict) and str(state.get("task") or "").strip() == normalized_task:
            self._runtime.set_task_requested_fields(state.get("required_fields") or [])
            return state
        if isinstance(state, dict) and resume:
            resumed = self._resume_task_state(session, state, normalized_task)
            self._runtime.set_task_requested_fields(resumed.get("required_fields") or [])
            return resumed
        self._runtime.reset_semantic_task()
        self._runtime.service.clear_progress_state(session.get_session_id())
        from ..decision.intent import normalize_goal

        goal = normalize_goal(original_goal or normalized_task) or normalized_task
        state = self._build_phase_state(goal)
        state["task"] = normalized_task
        self._runtime.set_task_requested_fields(state.get("required_fields") or [])
        save_phase(session, state)
        session.update_state({_BROWSER_PROGRESS_STATE_KEY: None})
        session.update_state(
            {
                _BROWSER_PROGRESS_TASK_KEY: normalized_task,
                _BROWSER_PROGRESS_STATE_KEY: {},
            }
        )
        return state

    @staticmethod
    def _browser_run_context(ctx: AgentCallbackContext) -> Dict[str, Any]:
        context = getattr(getattr(ctx, "inputs", None), "run_context", None)
        if context is None:
            context = (getattr(ctx, "extra", None) or {}).get("run_context")
        if isinstance(context, dict):
            return context.get("extra", context)
        extra = getattr(context, "extra", None)
        return extra if isinstance(extra, dict) else {}

    @staticmethod
    def _bind_shared_task_deadline(
        ctx: AgentCallbackContext,
        session: Any,
        state: Dict[str, Any],
        *,
        started_at: float | None = None,
    ) -> float:
        if session is None or not isinstance(state, dict) or not state:
            return 0.0
        extra = getattr(ctx, "extra", None)
        shared_context = BrowserRuntimeRail._browser_run_context(ctx)
        context_budget_s = float(shared_context.get("browser_query_budget_s") or 0.0)
        budget_s = float(
            state.get("deadline_budget_s")
            or context_budget_s
            or browser_task_budget_s(ctx.agent, state.get("task_type", "simple"))
        )
        now = time.time()
        context_started_at = float(shared_context.get("browser_query_started_at") or 0.0)
        context_deadline_at = float(shared_context.get("browser_query_deadline_at") or 0.0)
        started_at = float(state.get("deadline_started_at") or context_started_at or started_at or now)
        deadline_at = float(state.get("deadline_at") or context_deadline_at or started_at + budget_s)
        if context_deadline_at:
            deadline_at = min(deadline_at, context_deadline_at)
        query_id = str(shared_context.get("browser_query_id") or state.get("query_id") or "").strip()
        if query_id:
            state["query_id"] = query_id[:128]
        state["deadline_budget_s"] = budget_s
        state["deadline_started_at"] = started_at
        state["deadline_at"] = deadline_at
        remaining_s = max(0.0, deadline_at - now)
        state["deadline_remaining_s"] = round(remaining_s, 3)
        save_phase(session, state)
        if isinstance(extra, dict):
            invocation_deadline = float(extra.get(_BROWSER_INVOCATION_DEADLINE_KEY) or 0.0)
            if not invocation_deadline:
                invocation_deadline = time.monotonic() + remaining_s
                extra[_BROWSER_INVOCATION_DEADLINE_KEY] = invocation_deadline
            effective_remaining_s = min(
                remaining_s,
                max(0.0, invocation_deadline - time.monotonic()),
            )
            extra[_BROWSER_TASK_DEADLINE_KEY] = time.monotonic() + effective_remaining_s
            state["invocation_remaining_s"] = round(effective_remaining_s, 3)
            save_phase(session, state)
            return effective_remaining_s
        return remaining_s

    @classmethod
    def _finish_if_task_deadline_exhausted(
        cls,
        ctx: AgentCallbackContext,
        session: Any,
        state: Dict[str, Any],
    ) -> bool:
        if session is None or not isinstance(state, dict) or not state:
            return False
        deadline_at = float(state.get("deadline_at") or 0.0)
        shared_exhausted = bool(deadline_at and time.time() >= deadline_at)
        extra = getattr(ctx, "extra", None)
        invocation_deadline = (
            float(extra.get(_BROWSER_INVOCATION_DEADLINE_KEY) or 0.0)
            if isinstance(extra, dict)
            else 0.0
        )
        invocation_exhausted = bool(invocation_deadline and time.monotonic() >= invocation_deadline)
        if not shared_exhausted and not invocation_exhausted:
            return False
        status = str(state.get("status") or "in_progress").strip().lower()
        if status not in _BROWSER_TERMINAL_STATUSES:
            evidence_available = cls._has_task_evidence(state)
            state["status"] = "partial" if evidence_available else "blocked"
            blockers = list(state.get("blockers") or [])
            blocker = "task_deadline_exhausted" if shared_exhausted else "task_invocation_slice_exhausted"
            if blocker not in blockers:
                blockers.append(blocker)
            state["blockers"] = blockers[:10]
            state["terminal_reason"] = blocker
            state["next_action_class"] = "finish"
            state["deadline_remaining_s"] = (
                0.0 if shared_exhausted else round(max(0.0, deadline_at - time.time()), 3)
            )
            state["invocation_remaining_s"] = 0.0
            save_phase(session, state)
        ctx.request_force_finish(cls._structured_terminal_result(state))
        return True

    @staticmethod
    def _terminalize_invoke_failure(session: Any, reason: str) -> bool:
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
        if not isinstance(state, dict) or not state:
            return False
        status = str(state.get("status") or "in_progress").strip().lower()
        if status not in _BROWSER_TERMINAL_STATUSES:
            evidence_available = BrowserRuntimeRail._has_task_evidence(state)
            state["status"] = "partial" if evidence_available else "blocked"
            state["next_action_class"] = "finish"
            state["terminal_reason"] = reason
            blockers = list(state.get("blockers") or [])
            if reason not in blockers:
                blockers.append(reason)
            state["blockers"] = blockers[:10]
            save_phase(session, state)
        return True

    def _resume_task_state(
        self,
        session: Any,
        state: Dict[str, Any],
        resume_instruction: str,
    ) -> Dict[str, Any]:
        if str(state.get("resume_instruction") or "").strip() == resume_instruction:
            return state
        self._retire_inferred_requirements(state)
        missing = self._missing_completion_requirements(state)
        # Reaching this method requires an explicit same-task resume request. Let
        # the caller correct worker judgment without a runtime business classifier.
        resumable = {**state, "status": "partial"} if state.get("status") == "completed" else state
        if not self._terminal_result_retryable(resumable, missing):
            return state

        state["resume_count"] = int(state.get("resume_count") or 0) + 1
        state["resume_instruction"] = resume_instruction[:2_000]
        state.pop("last_worker_final", None)
        previous_failure = state.pop("model_failure", {})
        state["status"] = "in_progress"
        state["next_action_class"] = "continue_from_current_page"
        state["terminal_reason"] = ""
        state.pop(_BROWSER_TERMINAL_SYNTHESIS_KEY, None)
        state["replan_required"] = False
        state["replan_trial_pending"] = False
        state["replan_count"] = 0
        state["replan_denial_count"] = 0
        state["blocked_strategy"] = ""
        state["trial_strategy"] = ""
        state["model_protocol_retry_count"] = 0
        recoverable_prefixes = (
            "semantic_",
            "missing_required_field:",
            "missing_evidence_slot:",
            "model_provider_unavailable",
            "model_tool_protocol_error",
            "browser_execution_error",
            "task_invocation_slice_exhausted",
        )
        retained_blockers = []
        for blocker in state.get("blockers") or []:
            normalized_blocker = str(blocker).strip().lower()
            if (normalized_blocker.startswith(recoverable_prefixes)
                    or normalized_blocker == previous_failure.get("code")
                    or normalized_blocker == "max_iterations_reached"):
                continue
            if normalized_blocker.endswith("_phase_budget_exhausted"):
                continue
            retained_blockers.append(blocker)
        state["blockers"] = retained_blockers[:10]
        known_urls = list(state.get("known_urls") or [])
        for url in explicit_urls(resume_instruction):
            if url not in known_urls:
                known_urls.append(url)
        state["known_urls"] = known_urls[:4]
        save_phase(session, state)
        self._runtime.reset_semantic_task()
        return state

    @staticmethod
    def _build_phase_state(task: str) -> Dict[str, Any]:
        task_type = browser_task_type(task)
        phase_names = tuple(_BROWSER_PHASE_DEFINITIONS) if task_type == "complex" else ("navigation", "extraction")
        phases = {
            name: {
                "status": "pending",
                "attempts": 0,
                "budget": _BROWSER_PHASE_DEFINITIONS[name]["budget"],
                "completion_condition": _BROWSER_PHASE_DEFINITIONS[name]["completion_condition"],
                "blocked_signature": "",
            }
            for name in phase_names
        }
        return {
            "task_id": hashlib.sha256(str(task).encode("utf-8")).hexdigest()[:16],
            "task": task,
            "goal": task,
            "requirements_source": "observations",
            "task_type": task_type,
            "status": "in_progress",
            "phases": phases,
            "current_phase": phase_names[0],
            "known_urls": explicit_urls(task),
            "constraints": [],
            "required_fields": [],
            "required_evidence_slots": [],
            "requested_result_count": 0,
            "observed_result_count": 0,
            "replan_count": 0,
            "replan_denial_count": 0,
            "resume_count": 0,
            "direct_navigation_guidance_count": 0,
            "read_only_recovery_counts": {},
            "model_protocol_retry_count": 0,
            "replan_required": False,
            "replan_trial_pending": False,
            "blocked_strategy": "",
            "failed_strategies": [],
            "trial_strategy": "",
            "last_strategy_fingerprint": "",
            "next_action_class": "navigation",
            "semantic_revision": 0,
            "structured_evidence": [],
            "evidence_slots": [],
            "field_coverage": [],
            "blockers": [],
            "recent_actions": [],
            "action_sequence": 0,
            "last_page": {},
        }





    @staticmethod
    def _contains_field_alias(text: str, alias: str) -> bool:
        normalized_alias = str(alias or "").strip().lower()
        if not normalized_alias:
            return False
        if any("\u4e00" <= character <= "\u9fff" for character in normalized_alias):
            return normalized_alias in text
        return re.search(rf"(?<![a-z0-9_]){re.escape(normalized_alias)}(?![a-z0-9_])", text) is not None


    @staticmethod
    def _snake_case_field_name(value: Any) -> str:
        text = str(value or "").strip()
        text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
        text = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "_", text)
        return text.strip("_").lower()

    @classmethod
    def _canonical_field_name(cls, value: Any) -> str:
        snake_name = cls._snake_case_field_name(value)
        normalized = " ".join(snake_name.replace("_", " ").split())
        if not normalized:
            return ""
        for field_name, aliases in _BROWSER_FIELD_ALIASES.items():
            candidates = (field_name.replace("_", " "), *aliases)
            if any(normalized == candidate.lower() for candidate in candidates):
                return field_name
        return str(value or "").strip()[:80]

    @classmethod
    def _canonical_evaluate_field_name(cls, value: Any) -> str:
        snake_name = cls._snake_case_field_name(value)
        if not snake_name:
            return ""
        explicit = _BROWSER_EVALUATE_FIELD_ALIASES.get(snake_name)
        if explicit:
            return explicit
        canonical = cls._canonical_field_name(snake_name)
        if canonical != snake_name:
            return canonical
        for suffix in ("_raw", "_text", "_value"):
            if not snake_name.endswith(suffix):
                continue
            base_name = snake_name[: -len(suffix)]
            canonical_base = cls._canonical_field_name(base_name)
            if canonical_base in _BROWSER_FIELD_ALIASES:
                return canonical_base
        return snake_name[:80]

    @classmethod
    def _field_mentioned(cls, field_name: str, text: str) -> bool:
        aliases = _BROWSER_FIELD_ALIASES.get(str(field_name), (str(field_name),))
        return any(cls._contains_field_alias(text, alias) for alias in aliases)

    def _sync_semantic_progress(self, session: Any) -> None:
        if session is None:
            return
        progress = self._runtime.semantic_progress
        if BrowserWorkingContextStore.sync_semantic_progress(session, progress):
            self._runtime.acknowledge_semantic_replan()

    @staticmethod
    def _coerce_tool_args(tool_args: Any) -> Dict[str, Any]:
        if isinstance(tool_args, dict):
            return tool_args
        if isinstance(tool_args, str):
            try:
                parsed = json.loads(tool_args)
            except ValueError:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    @classmethod
    def _classify_tool_phase(
        cls,
        tool_name: str,
        tool_args: Any,
        state: Dict[str, Any],
    ) -> str:
        if str(tool_name).endswith("browser_page_action"):
            args = cls._coerce_tool_args(tool_args)
            if args.get("op") in {"read_text", "find", "snapshot", "tabs", "wait"}:
                return "extraction"

        name = str(tool_name or "").strip().lower()
        args = cls._coerce_tool_args(tool_args)
        serialized = json.dumps(args, ensure_ascii=False).lower()
        if name == "browser_phase":
            return "extraction"
        if name == "browser_page_action":
            return "extraction" if args.get("op") == "scroll" else "navigation"
        if any(token in name for token in ("navigate", "navigate_back", "tabs")):
            return "navigation"
        filter_terms = (
            "filter",
            "sort",
            "price",
            "rating",
            "category",
            "\u7b5b\u9009",
            "\u6392\u5e8f",
            "\u4ef7\u683c",
            "\u8bc4\u5206",
            "\u5206\u7c7b",
        )
        filter_terms_present = _contains_any_token(serialized, filter_terms)
        script_tool = any(token in name for token in ("evaluate", "run_code"))
        filter_intent = bool(
            filter_terms_present
            and (
                not script_tool
                or cls._operation_intent(name, args) == "script_mutation"
            )
        )
        if "browser_batch_interact" in name:
            steps = args.get("steps")
            operations = {str(step.get("op") or "").lower() for step in steps or [] if isinstance(step, dict)}
            extraction_operations = {"extract_text", "extract_value"}
            mutating_operations = _BATCH_MUTATING_TARGET_OPS | {"press", "navigate", "navigate_back"}
            if operations & extraction_operations and not operations & mutating_operations:
                return "extraction"
            if filter_intent:
                return "filtering"
            if operations & {
                "fill",
                "type",
                "autocomplete",
                "select_option",
                "select_visible_text",
                "set_checked",
            }:
                return "form"
            if operations & {"extract_text", "extract_value"}:
                return "extraction"
            if operations & {"click", "hover"}:
                return "filtering" if state.get("current_phase") == "filtering" else "form"
        if filter_intent:
            return "filtering"
        if any(token in name for token in ("fill", "type", "select", "press", "file_upload")):
            return "form"
        if any(token in name for token in ("click", "hover")):
            return "filtering" if state.get("current_phase") == "filtering" else "form"
        extraction_tokens = (
            "probe",
            "snapshot",
            "evaluate",
            "run_code",
            "console",
            "network_request",
        )
        if _contains_any_token(name, extraction_tokens):
            return "extraction"
        current = str(state.get("current_phase") or "navigation")
        return current if current in _BROWSER_PHASE_DEFINITIONS else "navigation"

    @classmethod
    def _phase_action_signature(
        cls,
        tool_name: str,
        tool_args: Any,
    ) -> str:
        args = cls._coerce_tool_args(tool_args)
        semantic_keys = (
            "url",
            "href",
            "name",
            "text",
            "query",
            "value",
            "values",
            "text_value",
            "label_value",
            "option_value",
            "option_label",
            "option_text",
            "choose_text",
            "checked",
            "key",
            "field",
            "action",
            "direction",
            "element",
        )
        actions: list[Dict[str, Any]] = []
        steps = args.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if isinstance(step, dict):
                    compact = _copy_non_none_values(step, semantic_keys)
                    compact["op"] = str(step.get("op") or "").strip().lower()
                    actions.append(compact)
        else:
            compact = _copy_non_none_values(args, semantic_keys)
            normalized_name = str(tool_name or "").strip().lower()
            operation = normalized_name.rsplit("browser_", 1)[-1]
            compact["op"] = str(args.get("op") or operation) if operation == "page_action" else operation
            actions.append(compact)
        return json.dumps(
            actions,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )[:600]

    @classmethod
    def _strategy_fingerprint(
        cls,
        state: Dict[str, Any],
        tool_name: str,
        tool_args: Any,
        action_class: str,
        current_page_state: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Identify a material strategy without selector or generation noise."""

        args = cls._coerce_tool_args(tool_args)
        fields = cls._requested_strategy_fields(state, args)
        intent = cls._operation_intent(tool_name, args)
        descriptor = {
            "action_class": action_class,
            "page": cls._normalize_navigation_url(cls._current_page_url(state, current_page_state)),
            "target": cls._strategy_target(args, current_page_state),
            "fields": fields,
            "intent": intent,
        }
        serialized = json.dumps(
            descriptor,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        field_label = ",".join(fields[:4]) or "none"
        return (f"{action_class}:{intent}:{field_label}:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()[:16]}")[
            :240
        ]

    @staticmethod
    def _current_page_url(
        state: Dict[str, Any],
        current_page_state: Optional[Dict[str, Any]],
    ) -> str:
        page_state = current_page_state if isinstance(current_page_state, dict) else {}
        last_page = state.get("last_page") if isinstance(state.get("last_page"), dict) else {}
        return str(page_state.get("url") or last_page.get("url") or "")

    @classmethod
    def _strategy_target(
        cls,
        args: Dict[str, Any],
        current_page_state: Optional[Dict[str, Any]] = None,
    ) -> str:
        url = str(args.get("url") or args.get("href") or "").strip()
        if url:
            return cls._normalize_navigation_url(url)
        target_id = str(args.get("target_id") or "").strip()
        if target_id:
            return cls._target_semantic_identity(target_id, current_page_state)
        for key in ("name", "label", "placeholder", "text", "element"):
            value = " ".join(str(args.get(key) or "").split()).lower()
            if value:
                return f"semantic:{value[:120]}"
        steps = args.get("steps")
        if isinstance(steps, list):
            labels = []
            for step in steps[:12]:
                if not isinstance(step, dict):
                    continue
                step_target_id = str(step.get("target_id") or "").strip()
                if step_target_id:
                    labels.append(cls._target_semantic_identity(step_target_id, current_page_state))
                    continue
                label = next(
                    (
                        " ".join(str(step.get(key) or "").split()).lower()
                        for key in ("name", "label", "placeholder", "text", "element")
                        if str(step.get(key) or "").strip()
                    ),
                    "",
                )
                labels.append(label[:80] or "page_target")
            if labels:
                return "batch:" + "|".join(labels)
        return (
            "page_target" if _has_non_empty_mapping_value(args, ("target_id", "target", "ref", "selector")) else "page"
        )

    @staticmethod
    def _target_semantic_identity(
        target_id: str,
        current_page_state: Optional[Dict[str, Any]],
    ) -> str:
        page_state = current_page_state if isinstance(current_page_state, dict) else {}

        def find_target(value: Any) -> Optional[Dict[str, Any]]:
            if isinstance(value, dict):
                if str(value.get("target_id") or "") == target_id:
                    return value
                for nested in value.values():
                    match = find_target(nested)
                    if match is not None:
                        return match
            elif isinstance(value, list):
                for nested in value:
                    match = find_target(nested)
                    if match is not None:
                        return match
            return None

        target = find_target(page_state)
        if target is None:
            return "registered_target"
        identity = {
            key: " ".join(str(target.get(key) or "").split()).lower()[:160]
            for key in ("href", "field", "role", "kind", "region", "text")
            if str(target.get(key) or "").strip()
        }
        return json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))[:400]

    @classmethod
    def _requested_strategy_fields(cls, state: Dict[str, Any], args: Dict[str, Any]) -> list[str]:
        fields: set[str] = set()
        for value in (args.get("field"), args.get("fields")):
            values = value if isinstance(value, list) else [value]
            for item in values:
                canonical = cls._canonical_field_name(item)
                if canonical:
                    fields.add(canonical)
        steps = args.get("steps")
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, dict):
                    continue
                canonical = cls._canonical_field_name(step.get("field"))
                if canonical:
                    fields.add(canonical)
        serialized = json.dumps(args, ensure_ascii=False, default=str).lower()
        for field_name in state.get("required_fields") or []:
            if cls._field_mentioned(str(field_name), serialized):
                fields.add(str(field_name))
        return sorted(fields)

    @staticmethod
    def _operation_intent(tool_name: str, args: Dict[str, Any]) -> str:
        steps = args.get("steps")
        if isinstance(steps, list):
            operations = sorted(
                {
                    str(step.get("op") or "").strip().lower()
                    for step in steps
                    if isinstance(step, dict) and str(step.get("op") or "").strip()
                }
            )
            return "+".join(operations)[:120] or "batch"
        name = str(tool_name or "").strip().lower().rsplit("browser_", 1)[-1]
        if name in {"evaluate", "run_code", "run_code_unsafe"}:
            expression = str(
                args.get("function") or args.get("expression") or args.get("script") or args.get("code") or ""
            ).lower()
            if re.search(r"\.click\s*\(|dispatchEvent|\.value\s*=|setAttribute\s*\(", expression):
                return "script_mutation"
            if re.search(r"textContent|innerText|return|querySelector|document\.title", expression):
                return "script_extraction"
            return "script_inspection"
        return name or "other"


    @classmethod
    def _classify_action_class(cls, tool_name: str, tool_args: Any, state: Dict[str, Any]) -> str:
        name = str(tool_name or "").strip().lower()
        args = cls._coerce_tool_args(tool_args)
        serialized = json.dumps(args, ensure_ascii=False).lower()
        if name == "browser_phase":
            return "structured_extraction"
        if name == "browser_page_action":
            op = args.get("op")
            return ("structured_extraction" if op in {"read_text", "find"} else
                    "target_discovery" if op in {"snapshot", "tabs", "wait", "hover"} else
                    "viewport_exploration" if op == "scroll" else "navigation")
        if any(token in name for token in ("navigate", "navigate_back", "tabs")):
            return "navigation"
        if any(token in name for token in ("mouse_wheel", "scroll")):
            return "viewport_exploration"
        if any(token in name for token in ("evaluate", "run_code")):
            return "script_exploration"
        if "probe_cards" in name:
            return "structured_extraction"
        if any(token in name for token in ("probe_interactives", "snapshot", "find")):
            return "target_discovery"
        phase = cls._classify_tool_phase(tool_name, tool_args, state)
        if phase == "extraction":
            return "structured_extraction"
        if phase in {"form", "filtering"}:
            return phase
        if any(token in name for token in ("click", "hover", "press", "drag", "drop")):
            return "interaction"
        if any(token in serialized for token in ("filter", "sort", "price", "rating", "筛选", "排序", "价格")):
            return "filtering"
        return "other"

    @classmethod
    def _consume_phase_budget(
        cls,
        session: Any,
        tool_name: str,
        tool_args: Any,
        *,
        current_page_state: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Record approximate phase costs; only execution safety/deadlines may veto dispatch."""
        if session is None:
            return "other"
        state = session.get_state(_BROWSER_PHASE_STATE_KEY)
        if not isinstance(state, dict):
            return "other"
        cls._reject_terminal_state(state)
        if tool_name == "browser_phase" or cls._is_replan_exempt_tool(tool_name):
            if tool_name == "browser_phase":
                return "management"
            return cls._classify_action_class(tool_name, tool_args, state)
        phases = state.setdefault("phases", {})
        phase = cls._classify_tool_phase(tool_name, tool_args, state)
        details = cls._phase_details(phases, phase)
        signature = cls._phase_action_signature(tool_name, tool_args)
        action_class = cls._classify_action_class(tool_name, tool_args, state)
        strategy_fingerprint = cls._strategy_fingerprint(
            state,
            tool_name,
            tool_args,
            action_class,
            current_page_state,
        )

        attempts = int(details.get("attempts") or 0)
        details["attempts"] = attempts + 1
        details["status"] = "in_progress"
        details["last_signature"] = signature
        details["last_semantic_signature"] = signature
        state["current_phase"] = phase
        state["last_action_class"] = action_class
        state["last_strategy_fingerprint"] = strategy_fingerprint
        state["next_action_class"] = ""
        save_phase(session, state)
        return action_class


    @staticmethod
    def _normalize_navigation_url(value: Any, *, include_query: bool = True) -> str:
        raw = str(value or "").strip().rstrip(".,;，。；)")
        if not raw:
            return ""
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return raw.lower()
        if not parsed.netloc:
            return raw.lower().rstrip("/")
        path = unquote(parsed.path or "/").rstrip("/") or "/"
        query = ""
        if include_query:
            query_items = [
                (key, item)
                for key, item in parse_qsl(parsed.query, keep_blank_values=True)
                if not key.lower().startswith("utm_")
            ]
            query = urlencode(sorted(query_items))
        normalized = f"{parsed.netloc.lower()}{path}"
        return f"{normalized}?{query}" if query else normalized

    @staticmethod
    def _reject_terminal_state(state: Dict[str, Any]) -> None:
        status = str(state.get("status") or "in_progress").strip().lower()
        if status in _BROWSER_TERMINAL_STATUSES:
            raise ValueError(
                f"Browser task is already {status}; do not issue another browser action. "
                "Finish with the runtime evidence and blockers."
            )

    @staticmethod
    def _phase_details(phases: Dict[str, Any], phase: str) -> Dict[str, Any]:
        return phases.setdefault(
            phase,
            {
                "status": "pending",
                "attempts": 0,
                "budget": _BROWSER_PHASE_DEFINITIONS[phase]["budget"],
                "completion_condition": _BROWSER_PHASE_DEFINITIONS[phase]["completion_condition"],
                "blocked_signature": "",
            },
        )


    @staticmethod
    def _is_replan_exempt_tool(tool_name: str) -> bool:
        normalized_name = str(tool_name or "").strip().lower()
        exempt_tokens = (
            "browser_recall_offload",
            "browser_runtime_health",
            "browser_list_custom_actions",
            "browser_phase",
        )
        return _contains_any_token(normalized_name, exempt_tokens)


    @classmethod
    def _is_read_only_recovery(cls, tool_name: str, tool_args: Any) -> bool:
        normalized_name = str(tool_name or "").strip().lower()
        args = cls._coerce_tool_args(tool_args)
        if normalized_name.endswith(("browser_phase", "browser_recall_offload", "browser_runtime_health",
                                     "browser_list_custom_actions")):
            return True
        if normalized_name == "browser_page_action":
            from .policy_page_action import READ_PAGE_OPERATIONS

            return args.get("op") in READ_PAGE_OPERATIONS
        if any(token in normalized_name for token in ("probe", "find", "snapshot", "screenshot")):
            return True
        if "browser_tabs" in normalized_name:
            return str(args.get("action") or "list").strip().lower() in {"list", "select"}
        if any(token in normalized_name for token in ("evaluate", "run_code")):
            return cls._operation_intent(normalized_name, args) != "script_mutation"
        if "browser_batch_interact" not in normalized_name:
            return False
        steps = args.get("steps")
        if not isinstance(steps, list) or not steps:
            return False
        read_only_ops = _BATCH_SAFE_READ_SELECTOR_OPS | _BATCH_EXPLICIT_SELECTOR_OPS | {
            "wait_for_text",
            "wait_for_load_state",
            "wait_for_url",
            "wait_for_tab",
        }
        return all(
            isinstance(step, dict) and str(step.get("op") or "").strip().lower() in read_only_ops
            for step in steps
        )


    @classmethod
    def _record_phase_result(
        cls,
        session: Any,
        tool_name: str,
        tool_args: Any,
        tool_result: Any,
    ) -> Dict[str, Any]:
        state = session.get_state(_BROWSER_PHASE_STATE_KEY)
        if not isinstance(state, dict):
            return {}
        if str(state.get("status") or "").strip().lower() in _BROWSER_TERMINAL_STATUSES:
            return {
                "phase": state.get("current_phase") or "unknown",
                "success": BrowserAgentRuntime.tool_result_succeeded(tool_result),
                "new_evidence_fields": [],
                "evidence_added": False,
                "recovered": False,
            }
        phase = cls._classify_tool_phase(tool_name, tool_args, state)
        phases = state.get("phases")
        if not isinstance(phases, dict):
            return {}
        details = phases.get(phase)
        if not isinstance(details, dict):
            return {}
        succeeded = BrowserAgentRuntime.tool_result_succeeded(tool_result)
        if not succeeded:
            args = cls._coerce_tool_args(tool_args)
            result = tool_result if isinstance(tool_result, dict) else {"result": tool_result}
            evidence_delta = cls._record_tool_evidence(
                state,
                result,
                tool_name=tool_name,
                tool_args=args,
            )
            completion_evidence = cls._phase_completion_evidence(
                phase,
                str(tool_name or "").strip().lower(),
                args,
                result,
            )
            cls._record_failed_phase_result(state, details, tool_result)
            missing_fields = cls._missing_completion_requirements(state) if phase == "extraction" else []
            if completion_evidence and not missing_fields:
                cls._complete_phase(state, phases, phase, details, completion_evidence)
            save_phase(session, state)
            return {"phase": phase, "success": False, **evidence_delta}

        details["successes"] = int(details.get("successes") or 0) + 1
        details["last_error"] = ""
        args = cls._coerce_tool_args(tool_args)
        result = tool_result if isinstance(tool_result, dict) else {"result": tool_result}
        evidence_delta = cls._record_tool_evidence(state, result, tool_name=tool_name, tool_args=args)
        if evidence_delta.get("recovered"):
            BrowserWorkingContextStore.mark_replan_recovered(state)
        completion_evidence = cls._phase_completion_evidence(
            phase,
            str(tool_name or "").strip().lower(),
            args,
            result,
        )
        missing_fields = cls._missing_completion_requirements(state) if phase == "extraction" else []
        if completion_evidence and not missing_fields:
            cls._complete_phase(state, phases, phase, details, completion_evidence)
        elif details.get("status") != "replan_required":
            details["status"] = "in_progress"
            details["missing_fields"] = missing_fields
        save_phase(session, state)
        return {"phase": phase, "success": True, **evidence_delta}

    @staticmethod
    def _missing_required_fields(state: Dict[str, Any]) -> list[str]:
        required = {str(item) for item in state.get("required_fields") or [] if str(item).strip()}
        coverage = {str(item) for item in state.get("field_coverage") or [] if str(item).strip()}
        return sorted(required - coverage)

    @staticmethod
    def _has_task_evidence(state: Dict[str, Any]) -> bool:
        """Use evidence records, not compatibility coverage, as task truth."""
        records = [*(state.get("evidence_slots") or []), *(state.get("structured_evidence") or [])]
        for record in records:
            if not isinstance(record, dict):
                continue
            if record.get("observation_status") == "not_observed":
                continue
            if record.get("raw_text") and record.get("source"):
                return True
            # A screenshot the model was shown is evidence for what it read from it.
            if record.get("kind") == "screenshot_observation" and record.get("source"):
                return True
            if record.get("value") not in (None, "", [], {}):
                return True
            values = record.get("values")
            if isinstance(values, dict) and any(value not in (None, "", [], {}) for value in values.values()):
                return True
            if any(isinstance(card, dict) and (card.get("title") or card.get("primary_link"))
                   for card in record.get("cards") or []):
                return True
        return False

    @staticmethod
    def _task_observations(state: dict[str, Any]) -> list[dict[str, Any]]:
        return source_observations(state)


    @staticmethod
    def _requires_destination_page(state: Dict[str, Any]) -> bool:
        return requires_destination_page(state.get("goal") or state.get("task"))

    @staticmethod
    def _is_search_page(url: str) -> bool:
        try:
            parsed = urlsplit(url)
        except ValueError:
            return False
        return bool(re.search(r"/(?:search|s|results|all)(?:/|$)", parsed.path)) or bool(
            {"wd", "search_query"}.intersection(parse_qs(parsed.query))
        )

    @classmethod
    def _missing_completion_requirements(cls, state: Dict[str, Any]) -> list[str]:
        if state.get("requirements_source") != "explicit":
            return []
        missing = cls._missing_required_fields(state)
        missing_field_names = set(missing)
        missing_slots = cls._missing_evidence_slots(state)
        missing.extend(
            f"evidence_slot:{slot['entity']}:{slot['variant']}:{slot['field']}"
            for slot in missing_slots
            if not (slot["variant"] == "default" and slot["field"] in missing_field_names)
        )
        requested_count = int(state.get("requested_result_count") or 0)
        observed_count = int(state.get("observed_result_count") or 0)
        if requested_count and observed_count < requested_count:
            missing.append(f"result_count:{observed_count}/{requested_count}")
        return missing

    @staticmethod
    def _destination_observed(state: Dict[str, Any], source: str) -> bool:
        identity = evidence_subject(source)
        query_id = str(state.get("query_id") or state.get("task_id") or "")
        return bool(identity) and any(
            item.get("destination_verified") and evidence_subject(item.get("entity_url")) == identity
            and item.get("query_id", query_id) == query_id
            for item in state.get("structured_evidence") or [] if isinstance(item, dict)
        )

    @classmethod
    def _destination_selection(cls, state: Dict[str, Any], source: str, tool_name: str,
                               tool_args: Dict[str, Any], *, landed_url: str = "") -> bool:
        if not source or cls._is_search_page(source):
            return False
        if cls._destination_observed(state, source):
            return True
        identity = evidence_subject(source)
        previous_url = tool_args.get("_runtime_source_url") or (state.get("last_page") or {}).get("url")
        query_id = str(state.get("query_id") or state.get("task_id") or "")
        for record in state.get("structured_evidence") or []:
            if not isinstance(record, dict):
                continue
            if record.get("query_id", query_id) != query_id:
                continue
            if cls._is_search_page(str(previous_url or "")) and (
                evidence_subject(record.get("source") or record.get("url")) != evidence_subject(previous_url)
            ):
                continue
            for card in record.get("cards") or []:
                if not isinstance(card, dict) or not cls._is_natural_evidence_card(card):
                    continue
                if evidence_subject(card.get("primary_link") or card.get("href")) == identity:
                    return True
        selected = evidence_subject(tool_args.get("_runtime_selected_url") or tool_args.get("url"))
        if not selected or not landed_url or evidence_subject(landed_url) != identity:
            return False
        # Redirects/popups are accepted only from a link actually observed for
        # this task on the source page, not from any departure from a search URL.
        return any(
            evidence_subject(record.get("source") or record.get("url")) == evidence_subject(previous_url)
            and record.get("query_id", query_id) == query_id
            and any(cls._is_natural_evidence_card(card)
                    and evidence_subject(card.get("primary_link") or card.get("href")) == selected
                    for card in record.get("cards") or [])
            for record in state.get("structured_evidence") or [] if isinstance(record, dict)
        )

    @classmethod
    def _missing_evidence_slots(cls, state: Dict[str, Any]) -> list[Dict[str, str]]:
        if state.get("requirements_source") != "explicit":
            return []
        required_slots = set()
        for slot in state.get("required_evidence_slots") or []:
            if isinstance(slot, dict):
                required_slots.add(cls._evidence_slot_key(slot))

        covered_slots = set()
        for slot in state.get("evidence_slots") or []:
            if not isinstance(slot, dict):
                continue
            if slot.get("observation_status") == "not_observed":
                continue
            status = str(slot.get("status") or "").strip().lower()
            if slot.get("value") not in (None, "") or status in {"missing", "unknown"}:
                covered_slots.add(cls._evidence_slot_key(slot))
        return [
            {"entity": entity, "variant": variant, "field": field_name}
            for entity, variant, field_name in sorted(required_slots - covered_slots)
        ]

    @classmethod
    def _unavailable_evidence_slots(cls, state: Dict[str, Any]) -> list[Dict[str, str]]:
        if state.get("requirements_source") != "explicit":
            return []
        required_slots = set()
        for slot in state.get("required_evidence_slots") or []:
            if isinstance(slot, dict):
                required_slots.add(cls._evidence_slot_key(slot))

        unavailable = []
        for slot in state.get("evidence_slots") or []:
            if not isinstance(slot, dict):
                continue
            key = cls._evidence_slot_key(slot)
            status = str(slot.get("status") or "").strip().lower()
            if key not in required_slots or status not in {"missing", "unknown"}:
                continue
            if slot.get("observation_status") == "not_observed":
                continue
            unavailable.append(
                {
                    "entity": key[0],
                    "variant": key[1],
                    "field": key[2],
                    "status": status or "unknown",
                }
            )
        return unavailable

    @staticmethod
    def _evidence_slot_key(slot: Dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(slot.get("entity") or "").strip().lower(),
            str(slot.get("variant") or "").strip().lower(),
            str(slot.get("field") or "").strip().lower(),
        )

    @staticmethod
    def _record_failed_phase_result(state: Dict[str, Any], details: Dict[str, Any], tool_result: Any) -> None:
        if str(state.get("status") or "").strip().lower() in _BROWSER_TERMINAL_STATUSES:
            return
        details["status"] = "pending"
        if isinstance(tool_result, dict):
            details["last_error"] = str(tool_result.get("error") or "")[:300]
        if not state.get("replan_trial_pending"):
            return
        trial_strategy = str(state.get("trial_strategy") or "")
        state["replan_trial_pending"] = False
        state["replan_required"] = True
        state["blocked_strategy"] = trial_strategy
        BrowserWorkingContextStore.record_failed_strategy(state, trial_strategy)
        state["status"] = "replan_required"

    @classmethod
    def _record_tool_evidence(
        cls,
        state: Dict[str, Any],
        result: Dict[str, Any],
        *,
        tool_name: str,
        tool_args: Dict[str, Any],
    ) -> Dict[str, Any]:
        previous_evidence = {
            cls._evidence_signature(item) for item in state.get("structured_evidence") or []
            if isinstance(item, dict)
        }
        previous_coverage = set(state.get("field_coverage") or [])
        cls._record_structured_evidence(state, result, tool_name=tool_name, tool_args=tool_args)
        evidence_added = any(
            cls._evidence_signature(item) not in previous_evidence
            for item in state.get("structured_evidence") or [] if isinstance(item, dict)
        )
        new_evidence_fields = sorted(set(state.get("field_coverage") or []) - previous_coverage)
        return {
            "new_evidence_fields": new_evidence_fields,
            "evidence_added": evidence_added,
            "recovered": bool(evidence_added or new_evidence_fields),
        }


    @classmethod
    def _record_structured_evidence(
        cls,
        state: Dict[str, Any],
        result: Dict[str, Any],
        *,
        tool_name: str,
        tool_args: Dict[str, Any],
    ) -> None:
        if cls._probe_source_mismatch(state, result, tool_name):
            return
        evidence = cls._structured_evidence(result)
        if state.get("requirements_source") == "explicit" and not evidence and "evaluate" in tool_name.lower():
            evidence = cls._ordered_result_evidence(state, result, tool_name, tool_args) or cls._evaluate_evidence(
                result,
                tool_args,
                required_fields=state.get("required_fields") or [],
            )
        if not evidence and "probe_interactives" in str(tool_name or "").lower():
            evidence = cls._interactive_probe_evidence(result)
        metadata = cls._page_metadata_evidence(state, result, tool_name, tool_args)
        stored_evidence = state.setdefault("structured_evidence", [])
        known_signatures = {cls._evidence_signature(item) for item in stored_evidence if isinstance(item, dict)}
        observation = cls._page_observation_evidence(state, result, tool_name, tool_args)
        for item in (evidence, metadata, observation):
            if not item:
                continue
            variant, source = cls._evidence_variant_and_url(state, result, tool_args)
            if source:
                item["source"] = source
            item["variant"] = variant
            if result.get("recall_handle"):
                item["recall_handle"] = result["recall_handle"]
            item["query_id"] = str(state.get("query_id") or state.get("task_id") or "")
            item["observed_at_ms"] = int(time.time() * 1000)
            page = result.get("page_state") or {}
            if page.get("page_id") and page.get("generation_id") and type(page.get("interaction_revision")) is int:
                item["observation_scope"] = {
                    key: page[key] for key in ("page_id", "generation_id", "interaction_revision")
                }
            signature = cls._evidence_signature(item)
            if signature in known_signatures:
                # A repeated read refreshes its historical reference/recency, not live node bindings.
                stored_evidence[:] = [old for old in stored_evidence if cls._evidence_signature(old) != signature]
            stored_evidence.append(item)
            known_signatures.add(signature)
        # Keep the current navigation milestone inside the existing bounded
        # evidence window; long reading loops must not resurrect its old gate.
        phase_version = (state.get("active_phase_contract") or {}).get("version", 0)
        query_id = str(state.get("query_id") or state.get("task_id") or "")
        destination = None
        for item in reversed(stored_evidence):
            same_task = item.get("phase_version", 0) == phase_version and item.get("query_id", query_id) == query_id
            if item.get("destination_verified") and same_task:
                destination = item
                break
        retained = bounded_source_records(stored_evidence, 20)
        if destination and destination not in retained:
            retained = [destination, *bounded_source_records(stored_evidence, 19)]
        stored_evidence[:] = retained
        if evidence.get("kind") in {"card_probe", "ordered_results"}:
            state["observed_result_count"] = max(
                int(state.get("observed_result_count") or 0),
                int(evidence.get("observed_count") or 0),
            )
        if state.get("requirements_source") == "explicit":
            retain_acceptance(state)
            for item in (metadata, evidence):
                if item:
                    cls._record_evidence_slots(state, item, result=result, tool_name=tool_name, tool_args=tool_args)
            BrowserWorkingContextStore.refresh_field_coverage(state)

    @staticmethod
    def _probe_source_mismatch(state: Any, result: Any, tool_name: str, current_page: Any = None) -> bool:
        if "probe" not in tool_name or not isinstance(state, dict) or not isinstance(result, dict):
            return False
        binding = current_page if isinstance(current_page, dict) and current_page.get("url") else (
            state.get("last_page") or {}
        )
        expected = evidence_subject(binding.get("url"))
        observed = evidence_subject(result.get("url"))
        if expected and observed and expected != observed:
            return True
        # URL equality alone does not authorize another page/document's target bindings.
        observed_page = result.get("page_state") or result
        if not isinstance(observed_page, dict):
            observed_page = result
        return any(binding.get(key) and observed_page.get(key) and binding[key] != observed_page[key]
                   for key in ("page_id", "generation_id"))

    @classmethod
    def _page_metadata_evidence(
        cls, state: Dict[str, Any], result: Dict[str, Any], tool_name: str, tool_args: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not BrowserAgentRuntime.tool_result_succeeded(result) or "probe" in tool_name:
            return {}
        _, source = cls._evidence_variant_and_url(state, result, tool_args)
        page = result.get("page_state") or result.get("page") or {}
        if not isinstance(page, dict):
            page = {}
        # The primitive batch executor may compile a registered primary-link
        # click into navigation. Its receipt, not the model's description, is proof.
        runtime_navigation = (
            tool_name == "browser_batch_interact" and result.get("execution_mode") == "primitive"
            and (result.get("metrics") or {}).get("tool_name") == "browser_navigate"
        ) or (tool_name == "browser_page_action" and tool_args.get("op") in {"navigate", "navigate_back"})
        binding = result.get("page_binding") or {}
        compact_rpc = tool_name == "browser_batch_interact" and result.get("execution_mode") == "compact_rpc"
        unbound_popup = binding.get("tab_switched") and binding.get("mcp_selected") is not True
        if compact_rpc and unbound_popup:
            return {}  # An unbound popup cannot certify the current shared page.
        compact_navigation = (
            tool_name == "browser_batch_interact" and result.get("execution_mode") == "compact_rpc"
            and bool(tool_args.get("_runtime_selected_url"))
            and (not binding.get("tab_switched") or binding.get("mcp_selected") is True)
            and (not binding.get("mcp_current_url") or binding["mcp_current_url"] == page.get("url"))
        )
        runtime_navigation = runtime_navigation or compact_navigation
        navigation = runtime_navigation or any(
            token in tool_name for token in ("browser_navigate", "browser_click", "browser_tabs")
        )
        destination = cls._requires_destination_page(state)
        if not source or not (navigation or destination):
            return {}
        if not destination and (set(state.get("required_fields") or []) - {"url"} or cls._is_search_page(source)):
            return {}
        actual_page = page if runtime_navigation else BrowserAgentRuntime.extract_result_page({
            key: value for key, value in result.items() if key != "page_state"
        }) if navigation else {}
        if actual_page.get("url") and not same_page_url(source, actual_page["url"]):
            return {}  # Source attribution must agree with the actual navigation receipt.
        destination_verified = destination and cls._destination_selection(
            state, source, "browser_navigate" if runtime_navigation else tool_name,
            tool_args,
            landed_url=actual_page.get("url", ""),
        )
        metadata_title = BrowserAgentRuntime.extract_result_page(result).get("title") if navigation else ""
        title = page.get("title") or metadata_title
        values = {"url": source}
        if title and (navigation or destination):
            values["title"] = str(title)
        generation = str(result.get("generation_id") or page.get("generation_id") or "")
        return {
            "kind": "page_metadata", "fields": list(values), "values": values,
            "generation_id": generation, "entity_url": source,
            "destination_verified": destination_verified,
            "phase_version": (state.get("active_phase_contract") or {}).get("version", 0),
            "navigation": {"requested_url": tool_args.get("url"), "landed_url": actual_page.get("url")}
            if "browser_navigate" in tool_name and actual_page else {},
            "provenance": {key: {"source": source, "raw_text": value, "generation_id": generation}
                           for key, value in values.items()},
        }

    @classmethod
    def _page_observation_evidence(
        cls,
        state: Dict[str, Any],
        result: Dict[str, Any],
        tool_name: str,
        tool_args: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Retain source text without inventing field coverage or another memory store."""
        if not BrowserAgentRuntime.tool_result_succeeded(result):
            return {}
        is_page_read = tool_name == "browser_page_action" and tool_args.get("op") in {"read_text", "find", "snapshot"}
        if not is_page_read and not _contains_any_token(tool_name, (
            "browser_evaluate", "browser_find", "browser_snapshot", "browser_probe_cards",
        )):
            return {}
        if not cls._is_read_only_recovery(tool_name, tool_args):
            return {}
        if "browser_probe_cards" in tool_name:
            value = []
            observation_fields = (
                "title", "summary", "text_preview", "primary_link", "kind", "region", "is_ad", "provenance",
            )
            for card in result.get("cards") or []:
                if not isinstance(card, dict):
                    continue
                # Raw observations preserve header/footer/recommendation context;
                # they do not promote those cards into natural/business result rows.
                value.append({key: card.get(key) for key in observation_fields if key in card})
        else:
            value = cls._evaluate_result_value(result)
        if value in (None, "", [], {}) or isinstance(value, bool):
            return {}
        if not BrowserAgentRuntime.tool_result_succeeded(value):
            return {}
        entries = cls._explicit_evaluate_entries(value)
        if not entries and isinstance(value, dict) and all(
            cls._canonical_evaluate_field_name(key) in _BROWSER_FIELD_ALIASES for key in value
        ):
            entries = value
        if entries and not any(cls._evaluate_entry_has_content(item) for item in entries.values()):
            return {}
        raw_text = value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
        )
        raw_text = raw_text.split("### Ran Playwright code", 1)[0].strip()
        # AX references and selector spelling are identity metadata, not new facts.
        normalized = re.sub(r"\s*\[(?:ref|target_id|generation_id)=[^\]]+\]", "", raw_text)
        normalized = " ".join(normalized.split())
        if not normalized:
            return {}
        # Preserve source provenance in the excerpt, but identity/provenance-only
        # changes must not become new content or task progress.
        content_key = normalized if isinstance(value, str) else cls._evidence_signature(value)
        content_key = " ".join(re.sub(r"\s*\[(?:ref|target_id|generation_id)=[^\]]+\]", "", content_key).split())
        _, source = cls._evidence_variant_and_url(state, result, tool_args)
        if not source:
            return {}
        page = result.get("page_state") or {}
        generation = str(result.get("generation_id") or page.get("generation_id") or "")
        target = str(tool_args.get("target") or tool_args.get("selector") or "")
        return {
            "kind": "page_observation",
            "source": source,
            "generation_id": generation,
            "raw_text": raw_text[:SOURCE_TEXT_LIMIT],
            "raw_text_length": len(raw_text),
            "raw_text_truncated": len(raw_text) > SOURCE_TEXT_LIMIT,
            "content_hash": hashlib.sha256(content_key.encode("utf-8")).hexdigest()[:20],
            "read_scope": {
                "operation": tool_args.get("op") if is_page_read else tool_name.rsplit("browser_", 1)[-1],
                **{key: tool_args[key] for key in ("query", "viewport_only") if key in tool_args},
                **({"target": target} if target else {}),
            },
            "provenance": {
                "tool": tool_name,
                **cls._evaluate_execution_provenance(tool_args, target),
            },
        }

    @classmethod
    def _record_evidence_slots(
        cls,
        state: Dict[str, Any],
        evidence: Dict[str, Any],
        *,
        result: Dict[str, Any],
        tool_name: str,
        tool_args: Dict[str, Any],
    ) -> None:
        if state.get("requirements_source") != "explicit" or not state.get("required_evidence_slots"):
            return
        variant, source_url = cls._evidence_variant_and_url(state, result, tool_args)
        values, generation, provenance, field_status = cls._evidence_values(
            evidence, required_fields=state.get("required_fields") or (),
        )
        if not values and not field_status:
            return
        for required in state.get("required_evidence_slots") or []:
            if not isinstance(required, dict):
                continue
            key = cls._evidence_slot_key(required)
            if key[1] != "default" and key[1] != variant:
                continue
            if key[2] in {"title", "url"} and cls._requires_destination_page(state):
                if not cls._destination_observed(state, source_url):
                    continue
                if evidence.get("kind") in {"card_probe", "ordered_results"}:
                    continue
                entity_url = evidence.get("entity_url")
                if entity_url and evidence_subject(entity_url) != evidence_subject(source_url):
                    continue
            slot = cls._build_evidence_slot(
                key,
                values=values,
                provenance=provenance,
                field_status=field_status,
                generation=generation,
                source_url=source_url,
                tool_name=tool_name,
            )
            if slot is None:
                continue
            slot["entity_source"] = evidence_subject(
                evidence.get("entity_url") or values.get("primary_link") or values.get("href") or source_url
            )
            slot["evidence_scope"] = (
                "listing" if evidence.get("kind") in {"card_probe", "ordered_results"}
                and cls._is_search_page(source_url)
                else "detail" if not cls._is_search_page(source_url) else "page"
            )
            if key[2] == "price" and evidence.get("qualifier"):
                slot["qualifier"] = evidence["qualifier"]
            if evidence.get("date"):
                slot["date"] = evidence["date"]
            merge_evidence_slot(state, slot, selected_entity=bool(evidence.get("entity_title") or values.get("title")))

    @staticmethod
    def _build_evidence_slot(
        key: tuple[str, str, str],
        *,
        values: Dict[str, Any],
        provenance: Dict[str, Any],
        field_status: Dict[str, Any],
        generation: str,
        source_url: str,
        tool_name: str,
    ) -> Optional[Dict[str, Any]]:
        value = values.get(key[2])
        status = str(field_status.get(key[2]) or ("present" if value not in (None, "") else "")).lower()
        if status not in {"present", "missing", "unknown"}:
            return None
        if status == "present" and value in (None, ""):
            return None
        item = provenance.get(key[2]) if isinstance(provenance, dict) else None
        item = item if isinstance(item, dict) else {}
        slot = {
            "entity": key[0],
            "variant": key[1],
            "field": key[2],
            "status": status,
            "source": str(
                item.get("source") if evidence_subject(item.get("source")) else source_url or tool_name or ""
            ),
            "generation": str(item.get("generation_id") or generation or ""),
        }
        if status == "present":
            slot["value"] = str(value) if key[2] in {"url", "source"} else str(value)[:500]
        for provenance_key in ("selector", "raw_text"):
            provenance_value = str(item.get(provenance_key) or "").strip()
            if provenance_value:
                slot[provenance_key] = provenance_value if provenance_key == "selector" else provenance_value[:600]
        if status != "present":
            slot["observation_status"] = item.get("observation_status") or (
                "explicit_absence" if item.get("raw_text") else "not_observed"
            )
        if key[2] == "duration":
            slot["qualifier"] = str(item.get("scope") or "unknown")
        return slot

    @staticmethod
    def _evidence_values(
        evidence: Dict[str, Any],
        *,
        required_fields: Iterable[str] = (),
    ) -> tuple[Dict[str, Any], str, Dict[str, Any], Dict[str, str]]:
        values = evidence.get("values")
        if isinstance(values, dict):
            provenance = evidence.get("provenance")
            statuses = evidence.get("field_status")
            return (
                values,
                str(evidence.get("generation_id") or ""),
                provenance if isinstance(provenance, dict) else {},
                dict(statuses) if isinstance(statuses, dict) else {},
            )
        cards = evidence.get("cards")
        if not isinstance(cards, list):
            return {}, str(evidence.get("generation_id") or ""), {}, {}
        first = next((card for card in cards if isinstance(card, dict)), {})
        weather_card = None
        for card in cards:
            if not isinstance(card, dict):
                continue
            if card.get("high_temperature") not in (None, "") and card.get("low_temperature") not in (None, ""):
                weather_card = card
                break
        if weather_card is not None and {"high_temperature", "low_temperature"}.intersection(required_fields):
            first = weather_card
        if not first:
            return {}, "", {}, {}
        provenance = first.get("provenance")
        statuses = first.get("field_status")
        return (
            first,
            str(first.get("generation_id") or evidence.get("generation_id") or ""),
            provenance if isinstance(provenance, dict) else {},
            dict(statuses) if isinstance(statuses, dict) else {},
        )

    @staticmethod
    def _evidence_variant_and_url(
        state: Dict[str, Any],
        result: Dict[str, Any],
        tool_args: Dict[str, Any],
    ) -> tuple[str, str]:
        page_state = result.get("page_state") if isinstance(result.get("page_state"), dict) else {}
        last_page = state.get("last_page") if isinstance(state.get("last_page"), dict) else {}
        source_url = str(
            page_state.get("url")
            or BrowserAgentRuntime.extract_result_url(result)
            or tool_args.get("url")
            or last_page.get("url")
            or ""
        ).strip()
        query: Dict[str, list[str]] = {}
        try:
            query = parse_qs(urlsplit(source_url).query)
        except ValueError:
            pass
        order = " ".join(query.get("order", []) + query.get("sort", [])).lower()
        selected = (result.get("values") or {}).get("sort_state")
        if not selected and result.get("cards"):
            selected = result["cards"][0].get("sort_state")
        if not selected:
            controls = result.get("elements") or page_state.get("interactives") or []
            labels = [c.get("name") or c.get("accessible_name") or c.get("text") for c in controls
                      if c.get("selected") is True and str(c.get("kind") or "").startswith("sort")]
            selected = labels[0] if len(labels) == 1 else None
        variant = observed_sort(source_url, selected)
        if variant == "latest":
            return "latest", source_url
        if variant == "comprehensive":
            return "comprehensive", source_url
        required_variants = {
            str(slot.get("variant") or "")
            for slot in state.get("required_evidence_slots") or []
            if isinstance(slot, dict)
        }
        if required_variants == {"comprehensive", "latest"} and source_url and not order:
            return "comprehensive", source_url
        return "default", source_url

    @classmethod
    def _evidence_signature(cls, evidence: Dict[str, Any]) -> str:
        if isinstance(evidence, dict) and evidence.get("kind") == "page_observation":
            return json.dumps([evidence.get("source"), evidence.get("variant"), evidence.get("content_hash"),
                               evidence.get("read_scope") or {}], ensure_ascii=False, sort_keys=True)
        ignored_keys = {
            "generation",
            "generation_id",
            "sel",
            "selector",
            "selector_hint",
            "ref",
            "target_id",
            "target",
            "provenance",
            "execution_provenance",
            "observation_scope",
            "interaction_revision",
            "capture_id",
            "observed_at_ms",
            "recall_handle",
        }

        def semantic_value(value: Any) -> Any:
            if isinstance(value, dict):
                return {str(key): semantic_value(item) for key, item in value.items() if str(key) not in ignored_keys}
            if isinstance(value, list):
                return [semantic_value(item) for item in value]
            return value

        return json.dumps(
            semantic_value(evidence),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )

    @classmethod
    def _evaluate_evidence(
        cls,
        result: Dict[str, Any],
        tool_args: Dict[str, Any],
        *,
        required_fields: Iterable[str] = (),
    ) -> Dict[str, Any]:
        value = cls._evaluate_result_value(result)
        if value is None:
            return {}
        page = result.get("page_state") if isinstance(result.get("page_state"), dict) else {}
        value = normalize_profile_evaluate_fields(
            value, source=str(page.get("url") or ""),
            expression=str(tool_args.get("function") or tool_args.get("expression") or ""),
        )
        trusted_fields, allowed_fields = cls._evaluate_field_scope(tool_args, required_fields)
        compact_values, fields, field_status, raw_values = cls._compact_evaluate_values(
            value,
            allowed_fields=allowed_fields,
            trusted_fields=trusted_fields,
        )
        if not compact_values and not field_status:
            return {}
        raw_preview = json.dumps(value, ensure_ascii=False, default=str) if not isinstance(value, str) else value
        generation_id = str(result.get("generation_id") or page.get("generation_id")
                            or tool_args.get("generation_id") or "")
        identity = value[0] if isinstance(value, list) and value else value
        identity = identity if isinstance(identity, dict) else {}
        entries = cls._explicit_evaluate_entries(value) or dict(identity)
        price = entries.get("price") if isinstance(entries.get("price"), dict) else {}
        target = str(tool_args.get("target") or tool_args.get("selector")
                     or identity.get("selector") or identity.get("sel") or "")
        provenance = cls._evaluate_field_provenance(
            compact_values, field_status=field_status, raw_values=raw_values,
            target=target, generation_id=generation_id,
        )
        for key, item in entries.items():
            field_name = cls._canonical_evaluate_field_name(key)
            if field_name not in provenance:
                continue
            if field_status.get(field_name) != "present":
                provenance[field_name]["observation_status"] = "not_observed"
            if not isinstance(item, dict):
                continue
            if field_status.get(field_name) != "present":
                explicit_absence = (
                    str(item.get("status") or "").lower() in {"missing", "unknown"}
                    and bool(str(item.get("raw_text") or "").strip())
                )
                provenance[field_name]["observation_status"] = (
                    "explicit_absence" if explicit_absence else "not_observed"
                )
            for prop in ("selector", "raw_text"):
                if isinstance(item.get(prop), str) and item[prop]:
                    provenance[field_name][prop] = item[prop] if prop == "selector" else item[prop][:600]
            if field_name == "duration" and item.get("scope") in {"current_part", "collection", "video", "unknown"}:
                provenance[field_name]["scope"] = item.get("scope")
        return {
            "kind": "targeted_evaluate",
            "entity_url": cls._evaluate_entity_url(value),
            "entity_title": str(identity.get("title") or "")[:300],
            "qualifier": str(identity.get("qualifier") or price.get("qualifier") or "")[:80],
            "date": str(identity.get("date") or "")[:80],
            "generation_id": generation_id,
            "fields": fields,
            "values": compact_values,
            "field_status": field_status,
            "preview": " ".join(raw_preview.split())[:800],
            "provenance": provenance,
            "execution_provenance": cls._evaluate_execution_provenance(tool_args, target),
        }

    @classmethod
    def _ordered_result_evidence(cls, state: Dict[str, Any], result: Dict[str, Any],
                                 tool_name: str, tool_args: Dict[str, Any]) -> Dict[str, Any]:
        """Count actual source-bearing rows, never a scalar count asserted by an extractor."""
        if not BrowserAgentRuntime.tool_result_succeeded(result):
            return {}
        if not cls._is_read_only_recovery(tool_name, tool_args):
            return {}
        value = cls._evaluate_result_value(result)
        rows = value.get("results") if isinstance(value, dict) else value
        if not isinstance(rows, list):
            return {}
        _, source = cls._evidence_variant_and_url(state, result, tool_args)
        if not source:
            return {}
        generation = str((result.get("page_state") or {}).get("generation_id") or "")
        cards, seen = [], set()
        for row in rows[:100]:
            if not isinstance(row, dict) or not isinstance(row.get("title"), str):
                continue
            href = str(row.get("href") or row.get("url") or row.get("link") or "")
            if not href or href.startswith(("#", "javascript:")):
                continue
            href = urljoin(source, href)
            identity = evidence_subject(href)
            if not identity or identity in seen or not str(row.get("title") or "").strip():
                continue
            seen.add(identity)
            cards.append({**row, "primary_link": href, "order_known": row.get("order_known") is True,
                          "order_source": "extractor_array"})
        payload = normalize_card_probe_payload({"url": source, "generation_id": generation, "cards": cards})
        for card in payload.get("cards", []):
            # An extractor returning title/href did not inspect every possible field.
            card["field_status"] = {key: status for key, status in card.get("field_status", {}).items() if key in card}
        evidence = cls._card_probe_evidence(payload)
        if evidence:
            evidence.update({"kind": "ordered_results", "source": source, "generation_id": generation,
                             "execution_provenance": cls._evaluate_execution_provenance(tool_args, "")})
        return evidence

    @staticmethod
    def _evaluate_entry_has_content(item: Any) -> bool:
        if isinstance(item, dict):
            return (
                item.get("value") not in (None, "", [], {})
                or bool(str(item.get("raw_text") or "").strip())
            )
        return item not in (None, "", [], {})

    @classmethod
    def _explicit_evaluate_entries(cls, value: Any) -> Dict[str, Any]:
        """Flatten explicit fields only when they refer to one entity and one quote per field."""
        if isinstance(value, list):
            items = value[:32]
            if not items or not all(isinstance(item, dict) and isinstance(item.get("field"), str) for item in items):
                return {}
            identities = {
                (evidence_subject(item.get("url") or item.get("href")),
                 str(item.get("date") or ""), str(item.get("variant") or ""))
                for item in items
            }
            fields = {cls._canonical_evaluate_field_name(item["field"]) for item in items}
            if len(identities) != 1 or len(fields) != len(items):
                items = items[:1]
            return {str(item["field"]): item for item in items}
        if isinstance(value, dict):
            if isinstance(value.get("fields"), dict):
                return dict(value["fields"])
            if isinstance(value.get("field"), str):
                return {value["field"]: value}
        return {}

    @staticmethod
    def _evaluate_entity_url(value: Any) -> str:
        first = value[0] if isinstance(value, list) and value else value
        if not isinstance(first, dict):
            return ""
        return next(
            (str(first[key]) for key in ("primary_link", "href", "url", "link")
             if evidence_subject(first.get(key))),
            "",
        )

    @staticmethod
    def _evaluate_result_value(result: Dict[str, Any]) -> Any:
        value = next(
            (result.get(key) for key in ("result", "value", "data") if result.get(key) is not None),
            None,
        )
        return decode_mcp_result(value)

    @classmethod
    def _evaluate_field_scope(
        cls,
        tool_args: Dict[str, Any],
        required_fields: Iterable[str],
    ) -> tuple[set[str], set[str]]:
        trusted_fields = {
            cls._canonical_field_name(field_name)
            for field_name in tool_args.get("_runtime_evidence_fields") or []
        }
        trusted_fields.discard("")
        allowed_fields = {
            cls._canonical_field_name(field_name)
            for field_name in required_fields
        }
        allowed_fields.discard("")
        allowed_fields.update(trusted_fields)
        return trusted_fields, allowed_fields

    @staticmethod
    def _evaluate_execution_provenance(tool_args: Dict[str, Any], target: str) -> Dict[str, str]:
        expression = str(
            tool_args.get("function")
            or tool_args.get("expression")
            or tool_args.get("script")
            or tool_args.get("code")
            or ""
        )
        return {
            "target": target,
            "expression_sha256": hashlib.sha256(expression.encode("utf-8")).hexdigest()[:16] if expression else "",
        }

    @classmethod
    def _compact_evaluate_values(
        cls,
        value: Any,
        *,
        allowed_fields: set[str],
        trusted_fields: set[str],
    ) -> tuple[Dict[str, str], list[str], Dict[str, str], Dict[str, str]]:
        if isinstance(value, dict):
            return cls._compact_evaluate_mapping(
                value,
                allowed_fields=allowed_fields,
                trusted_fields=trusted_fields,
            )
        if isinstance(value, list) and value and all(isinstance(item, dict) for item in value[:5]):
            return cls._compact_evaluate_list(
                value,
                allowed_fields=allowed_fields,
                trusted_fields=trusted_fields,
            )
        return {}, [], {}, {}

    @classmethod
    def _compact_evaluate_mapping(
        cls,
        value: Dict[str, Any],
        *,
        allowed_fields: set[str],
        trusted_fields: set[str],
    ) -> tuple[Dict[str, str], list[str], Dict[str, str], Dict[str, str]]:
        compact_values: Dict[str, str] = {}
        field_status: Dict[str, str] = {}
        raw_values: Dict[str, str] = {}
        explicit = value.get("fields")
        entries = dict(value)
        if isinstance(explicit, dict):
            entries.update(explicit)
        if isinstance(value.get("field"), str) and "value" in value:
            entries[value["field"]] = value
        for key, item in list(entries.items())[:32]:
            normalized = cls._normalize_evaluate_mapping_item(
                key,
                item,
                allowed_fields=allowed_fields,
                trusted_fields=trusted_fields,
            )
            if normalized is None:
                continue
            field_name, field_value, status, raw_value = normalized
            if field_status.get(field_name) == "present" and status != "present":
                continue
            field_status[field_name] = status
            raw_values[field_name] = raw_value
            if status == "present":
                compact_values[field_name] = field_value
        # A localized comment section can state zero even when its count selector is absent.
        for key, item in entries.items():
            name = cls._snake_case_field_name(key)
            local_header = re.fullmatch(r"comments?_(?:header|count(?:_text)?|empty(?:_text)?|status)", name)
            if not local_header or not isinstance(item, str):
                continue
            if allowed_fields and "comments" not in allowed_fields:
                continue
            local_text = re.sub(r"[\u200b-\u200f\ufeff]", "", item)
            if re.search(r"还没有评论|暂无评论|没有评论|\bno comments?\b", local_text, re.IGNORECASE):
                if "comments" not in compact_values:
                    compact_values["comments"] = "0"
                    field_status["comments"] = "present"
                    raw_values["comments"] = local_text[:600]
        temperatures, raw_value = today_temperature_fields(
            " ".join(str(value.get(name) or "") for name in ("text", "summary", "raw_text"))
        )
        for field_name, field_value in temperatures.items():
            if field_name in allowed_fields and field_name not in compact_values:
                compact_values[field_name] = field_value
                field_status[field_name] = "present"
                raw_values[field_name] = raw_value
        return compact_values, sorted(compact_values), field_status, raw_values

    @classmethod
    def _normalize_evaluate_mapping_item(
        cls,
        key: Any,
        item: Any,
        *,
        allowed_fields: set[str],
        trusted_fields: set[str],
    ) -> tuple[str, str, str, str] | None:
        selected_sort = cls._selected_sort_value(key, item)
        normalized: tuple[str, str, str, str] | None = None
        if selected_sort:
            if not allowed_fields or "sort_state" in allowed_fields:
                normalized = ("sort_state", selected_sort, "present", f"{key}={item}"[:600])
        else:
            snake_name = cls._snake_case_field_name(key)
            canonical = cls._canonical_evaluate_field_name(key)
            field_allowed = canonical in _BROWSER_FIELD_ALIASES and (
                not allowed_fields or canonical in allowed_fields
            )
            contextual_alias_allowed = (
                snake_name not in _BROWSER_CONTEXTUAL_EVALUATE_FIELD_ALIASES
                or canonical in trusted_fields
            )
            if field_allowed and contextual_alias_allowed and not (
                canonical == "sort_state" and isinstance(item, bool)
            ):
                normalized_value, status = cls._normalize_evaluate_field_value(canonical, item)
                normalized = (canonical, normalized_value, status, str(item)[:600])
        return normalized

    @staticmethod
    def _merge_first_values(target: Dict[str, str], source: Dict[str, str]) -> None:
        for field_name, field_value in source.items():
            target.setdefault(field_name, field_value)

    @classmethod
    def _compact_evaluate_list(
        cls,
        value: list[Dict[str, Any]],
        *,
        allowed_fields: set[str],
        trusted_fields: set[str],
    ) -> tuple[Dict[str, str], list[str], Dict[str, str], Dict[str, str]]:
        entries = cls._explicit_evaluate_entries(value)
        if entries:
            return cls._compact_evaluate_mapping(
                {"fields": entries}, allowed_fields=allowed_fields, trusted_fields=trusted_fields,
            )
        compact_values: Dict[str, str] = {}
        field_status: Dict[str, str] = {}
        raw_values: Dict[str, str] = {}
        fields: set[str] = set()
        # A list can contain different products/dates. Never fill the first row's
        # missing fields with values from subsequent rows.
        for item in value[:1]:
            item_values, item_fields, item_status, item_raw = cls._compact_evaluate_mapping(
                item,
                allowed_fields=allowed_fields,
                trusted_fields=trusted_fields,
            )
            fields.update(item_fields)
            cls._merge_first_values(compact_values, item_values)
            cls._merge_first_values(field_status, item_status)
            cls._merge_first_values(raw_values, item_raw)
        if not fields and not field_status:
            return {}, [], {}, {}
        compact_values["items"] = json.dumps(value[:3], ensure_ascii=False, default=str)[:800]
        return compact_values, sorted(fields), field_status, raw_values

    @classmethod
    def _selected_sort_value(cls, key: Any, value: Any) -> str:
        snake_name = cls._snake_case_field_name(key)
        if snake_name in {"active_tab", "active_tabs", "selected_tab", "selected_tabs"}:
            if isinstance(value, bool):
                return ""
            text = " ".join(str(value or "").split())
            return text[:120] if text else ""
        if not snake_name.endswith(("_selected", "_tab_selected")) or value is not True:
            return ""
        base_name = re.sub(r"(?:_tab)?_selected$", "", snake_name)
        for token, label in _BROWSER_SELECTED_SORT_LABELS.items():
            if token in base_name:
                return label
        return ""

    @staticmethod
    def _normalize_evaluate_field_value(field_name: str, value: Any) -> tuple[str, str]:
        if isinstance(value, dict):
            status = str(value.get("status") or "").strip().lower()
            if status in {"missing", "unknown"}:
                return "", status
            if "value" not in value:
                return "", "unknown"
            value = value["value"]
        if value in (None, "", [], {}):
            return "", "missing"
        if field_name in {"url", "source"} and evidence_subject(value):
            return str(value).strip(), "present"
        text = " ".join(str(value).split())[:300]
        if field_name == "author" and author_is_action_label(text):
            return "", "unknown"
        if field_name == "comments" and _BROWSER_ZERO_COMMENT_RE.fullmatch(text):
            return "0", "present"
        if _BROWSER_UNKNOWN_VALUE_RE.fullmatch(text):
            return "", "unknown"
        return text, "present"

    @staticmethod
    def _evaluate_field_provenance(
        values: Dict[str, str],
        *,
        field_status: Dict[str, str],
        raw_values: Dict[str, str],
        target: str,
        generation_id: str,
    ) -> Dict[str, Dict[str, str]]:
        return {
            field_name: {
                "source": "browser_evaluate",
                "selector": target,
                "raw_text": str(raw_values.get(field_name) or values.get(field_name) or "")[:600],
                "generation_id": generation_id,
            }
            for field_name in set(values) | set(field_status)
        }

    @classmethod
    def _interactive_probe_evidence(cls, result: Dict[str, Any]) -> Dict[str, Any]:
        elements = result.get("elements")
        if not isinstance(elements, list) or not elements:
            return {}
        targets = [
            {
                "target_id": str(item.get("target_id") or ""),
                "generation_id": str(item.get("generation_id") or result.get("generation_id") or ""),
                "kind": str(item.get("kind") or ""),
                "region": str(item.get("region") or ""),
                "name": str(item.get("accessible_name") or item.get("text") or "")[:160],
                "actionable": bool(item.get("actionable")),
                "selected": bool(item.get("selected")),
                "selected_source": str(item.get("selected_source") or "")[:40],
            }
            for item in elements[:12]
            if isinstance(item, dict)
        ]
        selected_sort = next(
            (
                target
                for target in targets
                if target["selected"] and cls._is_sort_interactive_target(target)
            ),
            None,
        )
        evidence = {
            "kind": "interactive_probe",
            "generation_id": str(result.get("generation_id") or ""),
            "fields": [],
            "target_count": len(targets),
            "targets": targets,
        }
        if selected_sort and selected_sort["name"]:
            evidence["fields"] = ["sort_state"]
            evidence["values"] = {"sort_state": selected_sort["name"]}
            evidence["provenance"] = {
                "sort_state": {
                    "source": "browser_probe_interactives",
                    "selector": selected_sort["target_id"],
                    "raw_text": selected_sort["name"],
                    "generation_id": selected_sort["generation_id"],
                    "selection_source": selected_sort["selected_source"],
                }
            }
        return evidence

    @staticmethod
    def _is_sort_interactive_target(target: Dict[str, Any]) -> bool:
        if str(target.get("kind") or "") in {"sort", "sort_tab", "sort_option"}:
            return True
        name = str(target.get("name") or "").strip().lower()
        region = str(target.get("region") or "").strip().lower()
        return bool(
            region in {"sort", "filtering", "search_controls"}
            or any(token in name for token in _BROWSER_SELECTED_SORT_LABELS)
        )

    @classmethod
    def _record_recent_action(
        cls,
        session: Any,
        *,
        tool_name: str,
        tool_args: Any,
        tool_result: Any,
        action_class: str,
        elapsed_ms: int,
        progress_delta: Dict[str, Any],
    ) -> bool:
        state = session.get_state(_BROWSER_PHASE_STATE_KEY)
        if not isinstance(state, dict):
            return False
        state["action_sequence"] = int(state.get("action_sequence") or 0) + 1
        recent_actions = deque(state.get("recent_actions") or [], maxlen=6)
        recent_actions.append(
            cls._build_action_record(
                state,
                tool_name=tool_name,
                tool_args=tool_args,
                tool_result=tool_result,
                action_class=action_class,
                elapsed_ms=elapsed_ms,
                progress_delta=progress_delta,
            )
        )
        state["recent_actions"] = list(recent_actions)
        cls._update_last_page(state, tool_result)
        save_phase(session, state)
        return bool(progress_delta.get("recovered"))

    @classmethod
    def _build_action_record(
        cls,
        state: Dict[str, Any],
        *,
        tool_name: str,
        tool_args: Any,
        tool_result: Any,
        action_class: str,
        elapsed_ms: int,
        progress_delta: Dict[str, Any],
    ) -> Dict[str, Any]:
        succeeded = bool(progress_delta.get("success"))
        error = str(tool_result.get("error") or "").strip() if isinstance(tool_result, dict) else ""
        semantic_delta = "evidence_added" if progress_delta.get("evidence_added") else "pending"
        outcome_status = "success" if succeeded else "failed"
        if progress_delta.get("ambiguous"):
            outcome_status = "ambiguous"
            semantic_delta = "awaiting_observation"
        elif not succeeded:
            semantic_delta = "error"
        return {
            "seq": state["action_sequence"],
            "call_id": progress_delta.get("call_id"),
            "phase": progress_delta.get("phase") or state.get("current_phase"),
            "action_class": action_class or cls._classify_action_class(tool_name, tool_args, state),
            "target_summary": cls._target_summary(tool_name, tool_args),
            "outcome": "success" if succeeded else f"error: {error[:180] or 'tool_failed'}",
            "outcome_status": outcome_status,
            "semantic_delta": semantic_delta,
            "new_evidence_fields": list(progress_delta.get("new_evidence_fields") or []),
            "elapsed_ms": max(0, int(elapsed_ms)),
        }

    @staticmethod
    def _update_last_page(state: Dict[str, Any], tool_result: Any) -> None:
        result = tool_result if isinstance(tool_result, dict) else {}
        page_state = result.get("page_state") if isinstance(result.get("page_state"), dict) else {}
        page = BrowserAgentRuntime.extract_result_page(page_state) or BrowserAgentRuntime.extract_result_page(result)
        url, title = page.get("url", ""), page.get("title", "")
        if url or title:
            last_page = state.setdefault("last_page", {})
            if url:
                if url != last_page.get("url"):
                    last_page["title"] = ""
                last_page["url"] = url
            if title:
                last_page["title"] = title

    @classmethod
    def _target_summary(cls, tool_name: str, tool_args: Any) -> str:
        args = cls._coerce_tool_args(tool_args)
        name = str(tool_name or "").strip().rsplit(".", 1)[-1]
        summary: Dict[str, Any] = {"tool": name}
        for key in ("url", "target_id", "target", "ref", "element", "name", "label", "text", "value"):
            value = args.get(key)
            if value not in (None, "", [], {}):
                summary[key] = str(value)[:160]
        steps = args.get("steps")
        if isinstance(steps, list):
            summary["ops"] = [str(step.get("op") or "") for step in steps[:12] if isinstance(step, dict)]
        expression = str(args.get("function") or args.get("expression") or args.get("script") or args.get("code") or "")
        if expression:
            summary["expression_sha256"] = hashlib.sha256(expression.encode("utf-8")).hexdigest()[:16]
            summary["expression_chars"] = len(expression)
        return json.dumps(summary, ensure_ascii=False, separators=(",", ":"))[:600]

    @staticmethod
    def _phase_completion_evidence(
        phase: str,
        tool_name: str,
        args: Dict[str, Any],
        result: Dict[str, Any],
    ) -> str:
        successful_condition_operations = {
            str(condition.get("op") or "").strip().lower()
            for condition in (result.get("conditions") if isinstance(result.get("conditions"), list) else [])
            if isinstance(condition, dict) and condition.get("ok") is True
        }
        if phase == "navigation":
            result_url = BrowserAgentRuntime.extract_result_url(result)
            if result_url or "navigate" in tool_name:
                return result_url or "navigation tool succeeded"
        if phase == "form" and successful_condition_operations & {
            "wait_for_url",
            "wait_for_selector",
            "wait_for_text",
            "wait_for_first_card_title",
            "wait_for_result_count",
            "wait_for_dom_text_change",
            "wait_for_stable",
            "wait_for_tab",
        }:
            return "form batch completed with an observable condition"
        if phase == "filtering" and successful_condition_operations & {
            "wait_for_sort_state",
            "wait_for_result_count",
            "wait_for_dom_text_change",
            "wait_for_first_card_title",
        }:
            return "requested state and changed results were observed"
        if phase == "extraction":
            extracted = result.get("extracted")
            cards = result.get("cards")
            if isinstance(extracted, dict) and extracted:
                return f"structured extraction returned {len(extracted)} field(s)"
            if isinstance(cards, list) and cards:
                excluded_regions = {"hot_search", "sidebar", "account", "chat"}
                excluded_kinds = {
                    "hot_search",
                    "paid_column",
                    "promotion",
                    "activity",
                    "account",
                    "shop",
                    "chat",
                }
                natural_cards = []
                for card in cards:
                    if not isinstance(card, dict) or card.get("is_ad") is True:
                        continue
                    if str(card.get("region") or "") in excluded_regions:
                        continue
                    if str(card.get("kind") or "") in excluded_kinds:
                        continue
                    natural_cards.append(card)
                if natural_cards:
                    return f"card probe returned {len(natural_cards)} structured result(s)"
        return ""

    @staticmethod
    def _complete_phase(
        state: Dict[str, Any],
        phases: Dict[str, Any],
        phase: str,
        details: Dict[str, Any],
        completion_evidence: str,
    ) -> None:
        if str(state.get("status") or "").strip().lower() in _BROWSER_TERMINAL_STATUSES:
            return
        details["status"] = "completed"
        details["completion_evidence"] = completion_evidence[:300]
        phase_order = list(phases)
        try:
            remaining_phases = phase_order[phase_order.index(phase) + 1:]
        except ValueError:
            remaining_phases = []
        next_phase = next(
            (
                candidate
                for candidate in remaining_phases
                if isinstance(phases.get(candidate), dict) and phases[candidate].get("status") != "completed"
            ),
            phase,
        )
        state["current_phase"] = next_phase
        if state.get("required_evidence_slots") and all(
            isinstance(item, dict) and item.get("status") == "completed" for item in phases.values()
        ):
            # Coverage is a suggestion, not proof of the user's complete goal.
            state["next_action_class"] = "may_finish"
        else:
            state["next_action_class"] = next_phase

    @classmethod
    def _structured_evidence(cls, result: Dict[str, Any]) -> Dict[str, Any]:
        extracted = result.get("extracted")
        if isinstance(extracted, dict) and extracted:
            return cls._structured_extraction_evidence(result, extracted)
        condition_evidence = cls._condition_evidence(result)
        if condition_evidence:
            return condition_evidence
        return cls._card_probe_evidence(result)

    @classmethod
    def _structured_extraction_evidence(
        cls,
        result: Dict[str, Any],
        extracted: Dict[str, Any],
    ) -> Dict[str, Any]:
        provenance = result.get("field_provenance")
        compact_values: Dict[str, str] = {}
        compact_provenance: Dict[str, Any] = {}
        for key, value in list(extracted.items())[:20]:
            if value in (None, "", [], {}):
                continue
            canonical = cls._canonical_field_name(key) or str(key)
            compact_values[canonical] = str(value)[:300]
            if isinstance(provenance, dict) and isinstance(provenance.get(key), dict):
                compact_provenance[canonical] = dict(provenance[key])
        condition_values, condition_provenance = cls._successful_condition_values(result)
        for key, value in condition_values.items():
            compact_values.setdefault(key, value)
            if key in condition_provenance:
                compact_provenance.setdefault(key, condition_provenance[key])
        return {
            "kind": "structured_extraction",
            "generation_id": str(result.get("generation_id") or ""),
            "fields": sorted(compact_values),
            "values": compact_values,
            "provenance": compact_provenance,
        }

    @classmethod
    def _condition_evidence(cls, result: Dict[str, Any]) -> Dict[str, Any]:
        values, provenance = cls._successful_condition_values(result)
        if not values:
            return {}
        return {
            "kind": "condition_observation",
            "generation_id": str(result.get("generation_id") or ""),
            "fields": sorted(values),
            "values": values,
            "provenance": provenance,
        }

    @staticmethod
    def _successful_condition_values(
        result: Dict[str, Any],
    ) -> tuple[Dict[str, str], Dict[str, Dict[str, str]]]:
        field_by_op = {
            "wait_for_sort_state": "sort_state",
            "wait_for_result_count": "result_count",
            "wait_for_first_card_title": "title",
            "wait_for_url": "url",
            "wait_for_dom_text_change": "dom_text",
            "wait_for_tab": "tab_state",
        }
        values: Dict[str, str] = {}
        provenance: Dict[str, Dict[str, str]] = {}
        generation_id = str(result.get("generation_id") or "")
        conditions = result.get("conditions")
        for item in conditions if isinstance(conditions, list) else []:
            if not isinstance(item, dict) or item.get("ok") is not True:
                continue
            field_name = field_by_op.get(str(item.get("op") or "").strip().lower())
            if not field_name:
                continue
            observed = item.get("observed")
            if isinstance(observed, dict):
                value = next(
                    (
                        observed[key]
                        for key in ("value", "text", "url", "count", "tabs", "stable")
                        if observed.get(key) not in (None, "", [], {})
                    ),
                    None,
                )
            else:
                value = observed
            raw_value = value
            if field_name == "sort_state" and isinstance(value, dict):
                if value.get("selected") is not True:
                    continue
                value = value.get("text")
            if value in (None, "", [], {}):
                continue
            rendered = (
                json.dumps(value, ensure_ascii=False, default=str)
                if isinstance(value, (dict, list))
                else str(value)
            )
            values[field_name] = rendered[:500]
            provenance[field_name] = {
                "source": "browser_batch_interact",
                "raw_text": (json.dumps(raw_value, ensure_ascii=False, default=str)
                             if isinstance(raw_value, (dict, list)) else str(raw_value))[:600],
                "generation_id": generation_id,
                "selector": str(item.get("selector") or ""),
            }
        return values, provenance

    @classmethod
    def _card_probe_evidence(cls, result: Dict[str, Any]) -> Dict[str, Any]:
        cards = result.get("cards")
        if not isinstance(cards, list) or not cards:
            return {}
        compact_cards: list[Dict[str, Any]] = []
        fields: set[str] = set()
        for card in cards:
            compact = cls._compact_evidence_card(card, result)
            if compact is None:
                continue
            metadata_fields = {
                "generation_id",
                "result_index",
                "kind",
                "provenance",
                "field_status",
                "duration_scope",
            }
            field_status = compact.get("field_status", {})
            for field_name in compact:
                if field_name in metadata_fields:
                    continue
                if field_status.get(field_name, "present") == "present":
                    fields.add(field_name)
            compact_cards.append(compact)
            if len(compact_cards) >= 5:
                break
        if not compact_cards:
            return {}
        return {
            "kind": "card_probe",
            "fields": sorted(fields),
            "cards": compact_cards,
            "observed_count": int(result.get("observed_count", len(compact_cards)) or 0),
        }

    @classmethod
    def _compact_evidence_card(
        cls,
        card: Any,
        result: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(card, dict) or not cls._is_natural_evidence_card(card):
            return None
        compact: Dict[str, Any] = {
            "generation_id": str(card.get("generation_id") or result.get("generation_id") or ""),
            "result_index": card.get("result_index"),
            "kind": card.get("kind"),
            "duration_scope": card.get("duration_scope", "unknown"),
            "order_known": card.get("order_known") is True,
            "region": card.get("region", ""),
            "is_ad": card.get("is_ad") is True,
        }
        for field_name in CARD_EVIDENCE_FIELDS:
            value = card.get(field_name)
            if value in (None, "", [], {}):
                continue
            rendered = str(value) if field_name in {"primary_link", "href"} else str(value)[:300]
            compact.setdefault(cls._canonical_field_name(field_name) or field_name, rendered)
        compact["primary_link"] = str(card.get("primary_link") or card.get("href") or "")
        provenance = card.get("field_provenance")
        if isinstance(provenance, dict):
            compact["provenance"] = {
                cls._canonical_field_name(field_name) or str(field_name): dict(item)
                for field_name, item in list(provenance.items())[:20]
                if isinstance(item, dict)
            }
        statuses = card.get("field_status")
        if isinstance(statuses, dict):
            compact["field_status"] = {
                cls._canonical_field_name(field_name) or str(field_name): str(status)
                for field_name, status in list(statuses.items())[:20]
                if str(status).strip().lower() in {"present", "missing", "unknown"}
            }
        return compact

    @staticmethod
    def _is_natural_evidence_card(card: Dict[str, Any]) -> bool:
        region = str(card.get("region") or "")
        kind = str(card.get("kind") or "")
        if not (region or kind or "is_ad" in card):
            return True
        return (
            card.get("is_ad") is not True
            and region
            not in {
                "hot_search",
                "sidebar",
                "account",
                "chat",
                "activity",
                "sponsored_result",
                "resource",
                "commercial_module",
                "ai_overview",
                "ai_answer",
                "navigation",
                "header",
                "footer",
                "non_result",
                "question_module",
                "related",
            }
            and kind
            not in {
                "hot_search",
                "paid_column",
                "promotion",
                "activity",
                "account",
                "shop",
                "chat",
                "download_resource",
                "commercial_module",
                "ai_overview",
                "people_also_ask",
                "related_links",
                "knowledge_panel",
            }
        )

    @classmethod
    def interrupted_task_result(
        cls, session: Any, reason: str, *, failure: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Preserve captured facts on every failure, independently of retry eligibility."""
        state = session.get_state(_BROWSER_PHASE_STATE_KEY) if session is not None else None
        state = state if isinstance(state, dict) else {}
        has_facts = cls._has_task_evidence(state) or bool(state.get("execution_journal"))
        state.update(status="partial" if has_facts else "blocked", terminal_reason=reason,
                     next_action_class="finish")
        state["blockers"] = list(dict.fromkeys([*(state.get("blockers") or []), reason]))[:10]
        if failure is not None:
            state["model_failure"] = dict(failure)
        if session is not None:
            save_phase(session, state)
        return cls._structured_terminal_result(state)

    def _clear_progress_state(self, session: Any, *, preserve_task: bool = False) -> None:
        if session is None:
            return
        session_id = session.get_session_id()
        self._runtime.service.clear_progress_state(session_id)
        if not preserve_task:
            save_phase(session, {})
        session.update_state({_BROWSER_PROGRESS_STATE_KEY: None})
        session.update_state(
            {
                _BROWSER_PROGRESS_STATE_KEY: {},
                _BROWSER_PROGRESS_TASK_KEY: "",
            }
        )

    def _image_input_supported(self, agent: Any) -> bool:
        """Whether the browser agent's model may receive screenshots.

        Decided once per run in ``before_invoke``, on the browser DeepAgent.
        Model and tool hooks get the inner ReActAgent, which has no
        ``deep_config`` and would always answer False, so they reuse that
        answer: the tool list, the system prompt and the batch-screenshot
        check agree.
        """
        if self._image_input_answer is not None:
            return self._image_input_answer
        return should_enable_read_image_multimodal(agent)

    async def _effective_browser_tool_allowlist(
        self,
        agent: Any,
        mcp_cfg: McpServerConfig,
    ) -> tuple[str, ...]:
        del mcp_cfg
        configured = self._runtime.service.allowed_tool_names or CORE_BROWSER_TOOL_NAMES
        if self._image_input_supported(agent):
            return tuple(configured)

        return tuple(tool_name for tool_name in configured if tool_name not in _BROWSER_SCREENSHOT_TOOL_NAMES)

    async def _ensure_browser_mcp_ability(self, ctx: AgentCallbackContext) -> None:
        agent = getattr(ctx, "agent", None)
        # before_invoke runs on the browser DeepAgent: decide its image support once
        # for this run. The later model and tool hooks only see the inner ReActAgent,
        # and the worker that browser_task starts has no rail, so both use this answer.
        self._image_input_answer = should_enable_read_image_multimodal(agent)
        self._runtime.service.image_input_supported = self._image_input_answer
        self._screenshot_tool_offered = False
        ability_manager = getattr(agent, "ability_manager", None)
        if ability_manager is None:
            return
        mcp_cfg = self._runtime.service.mcp_cfg
        ability_manager.add(mcp_cfg)
        allowed_tool_names = await self._effective_browser_tool_allowlist(
            agent,
            mcp_cfg,
        )
        if allowed_tool_names is not None:
            ability_manager.set_mcp_tool_allowlist(mcp_cfg, allowed_tool_names)
        self._screenshot_tool_offered = any(name in _BROWSER_SCREENSHOT_TOOL_NAMES for name in allowed_tool_names or ())
