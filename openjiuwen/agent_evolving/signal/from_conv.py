# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ConversationSignalDetector converts Trajectory or messages to evolution signals."""

from __future__ import annotations

import json
import re
import warnings
from typing import Dict, List, Optional, Set, Tuple, Union

from openjiuwen.agent_evolving.protocols import USER_INTENT_SIGNAL
from openjiuwen.agent_evolving.signal.base import (
    EvolutionSignal,
    make_evolution_signal,
    make_signal_fingerprint,
)
from openjiuwen.agent_evolving.trajectory.messages import (
    tool_call_arguments,
    tool_call_id as get_tool_call_id,
    tool_call_name,
    trajectory_to_messages,
)
from openjiuwen.agent_evolving.trajectory.model import Trajectory
from openjiuwen.core.common.logging import logger


def _get_field(obj: object, key: str, default: object = "") -> object:
    """Read a field from a dict or object uniformly."""
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _extract_around_match(
    content: str,
    match: re.Match,
    before: int = 300,
    after: int = 300,
) -> str:
    """Return an excerpt around matched position."""
    start = max(0, match.start() - before)
    end = min(len(content), match.end() + after)
    return content[start:end]


def _response_to_text(response: object) -> str:
    """Convert common LLM response shapes to plain text."""
    if hasattr(response, "content"):
        return str(getattr(response, "content") or "")
    if isinstance(response, dict):
        return str(response.get("content", "") or response.get("text", "") or "")
    return str(response or "")


_FAILURE_KEYWORDS = re.compile(
    r"error(?!\s*=\s*None)|exception|traceback|failed|failure|timeout|timed out"
    r"|errno|connectionerror|oserror|valueerror|typeerror"
    r"|错误|异常|失败|超时"
    r"|no such file|permission denied|access denied"
    r"|command not found|not recognized"
    r"|module not found"
    r"|econnrefused|econnreset|enoent|enotfound"
    r"|npm err!",
    re.IGNORECASE,
)

_CORRECTION_PATTERNS = [
    r"不对[，,。!]?",
    r"不是[这那]",
    r"错[了啦]",
    r"应该(是|用|改|换)",
    r"你搞错[了啦]",
    r"这不对",
    r"重新(来|做|执行|尝试)",
    r"你理解错[了啦]",
    r"纠正一下",
    r"我的意思是",
    r"that('s| is) (wrong|incorrect|not right)",
    r"you'?re wrong",
    r"should (be|use|have)",
    r"actually[,，]",
    r"no[,，] (wait|actually)",
    r"correct(ion)?:",
    r"fix(ed)?:",
]
_CORRECTION_PATTERN = re.compile("|".join(_CORRECTION_PATTERNS), re.IGNORECASE)

_SKILL_MD_PATTERN = re.compile(r"[/\\]+([^/\\]+)[/\\]+SKILL\.md", re.IGNORECASE)
_TOOL_SCHEMA_PATTERN = re.compile(r"\{'content': '---\\nname: [^\n]+\\ndescription:")
# Trailer of the harness shell tools' output (bash/_output.py, powershell/_output.py).
_EXIT_CODE_PATTERN = re.compile(r"Exit Code: (-?\d+)")
# Uncaught-crash footers that still mean failure when a pipe or ``&`` hides the
# crashed process's exit code (``python x.py | sort`` exits 0).
_CRASH_PATTERN = re.compile(r"Traceback \(most recent call last\)|Node\.js v\d+\.\d+\.\d+")
# A tool result reaches the detector in one of three shapes: the text the model
# read (``Tool.render_for_llm``), the JSON a tool span records, or a
# ``ToolOutput`` repr. Only the last two carry the status as a field.
_REPR_STATUS_PATTERN = re.compile(r"^\s*success=(True|False)\b")
# Quotes inside a JSON string are escaped, so an unescaped ``"success"`` is a key.
_JSON_STATUS_PATTERN = re.compile(r'(?<!\\)"success"\s*:\s*(true|false)\b')
# What ``skill_tool`` renders when it cannot load the requested file.
_SKILL_LOAD_ERROR_PATTERN = re.compile(r"^\s*(?:Skill not found:|Invalid relative_file_path)")
# Marks of a rendered skill file: SKILL.md front matter, or the layout appendix
# ``skill_tool`` adds after the body.
_SKILL_BODY_PATTERN = re.compile(r"\A\s*---\s*\n|^## (?:Directory layout|Nested skills)$", re.MULTILINE)
_USER_FEEDBACK_PROMPT_CN = (
    "判断以下用户消息是否包含对当前 skill 的被动纠正或可沉淀的改进反馈。\n"
    "只有当用户消息明确指出 agent 的理解、步骤、顺序或工具使用需要调整时，"
    "才认为值得转成演进信号。\n\n"
    "当前 skill：{skill_name}\n"
    "最近用户消息：{user_messages}\n\n"
    '输出 JSON: {{"is_feedback": true/false, "excerpt": "str"}}\n'
)
_USER_FEEDBACK_PROMPT_EN = (
    "Determine whether the following user messages contain passive corrective feedback "
    "or reusable improvement guidance for the current skill.\n"
    "Only treat the messages as an evolution signal when the user is clearly correcting "
    "the agent's understanding, ordering, steps, or tool usage.\n\n"
    "Current skill: {skill_name}\n"
    "Recent user messages: {user_messages}\n\n"
    'Output JSON: {{"is_feedback": true/false, "excerpt": "str"}}\n'
)
_USER_FEEDBACK_SKILLESS_PROMPT_CN = (
    "判断以下用户消息是否包含对 agent 行为的被动纠正或可沉淀的改进反馈。\n"
    "只有当用户消息明确指出 agent 的理解、步骤、顺序或工具使用需要调整时，"
    "才认为值得转成演进信号。\n\n"
    "最近用户消息：{user_messages}\n\n"
    '输出 JSON: {{"is_feedback": true/false, "excerpt": "str"}}\n'
)
_USER_FEEDBACK_SKILLESS_PROMPT_EN = (
    "Determine whether the following user messages contain passive corrective feedback "
    "or reusable improvement guidance about the agent's behavior.\n"
    "Only treat the messages as an evolution signal when the user is clearly correcting "
    "the agent's understanding, ordering, steps, or tool usage.\n\n"
    "Recent user messages: {user_messages}\n\n"
    'Output JSON: {{"is_feedback": true/false, "excerpt": "str"}}\n'
)

# Tools whose output is fetched content (web pages, files, search results).
# ``ttse_consult`` returns FACT/TIP text that often mentions 失败/错误 as
# historical heuristics; keyword-scanning it as a live tool crash is a
# false positive for both skill evolution and TTSE detect.
_DATA_FETCH_TOOLS = frozenset(
    {
        "mcp_fetch_webpage",
        "fetch_webpage",
        "web_fetch",
        "search",
        "web_search",
        "google_search",
        "bing_search",
        "view_file",
        "read_file",
        "cat_file",
        "list_directory",
        "ls",
        "get_url",
        "curl",
        "wget",
        "ttse_consult",
    }
)

# Tools that return a skill's own text (SKILL.md and its files).  Skill
# documentation routinely mentions errors and failures, so a successful load
# is never an execution failure.
_SKILL_LOAD_TOOLS = frozenset({"skill_tool"})

# Tools that execute inline code or shell commands.
_CODE_EXEC_TOOLS = frozenset(
    {
        "code",
        "bash",
        "execute_python_code",
        "run_python",
        "exec_code",
        "execute_code",
        "python_exec",
        "run_code",
    }
)

# Parameter keys where executable content (code or commands) can be found.
_EXEC_CONTENT_KEYS = (
    "code",
    "code_block",
    "script",
    "source",
    "python_code",
    "command",
    "cmd",
    "shell_command",
)


def _structured_tool_status(text: str) -> Optional[bool]:
    """Read ``success`` from a serialized ``ToolOutput``; ``None`` for plain text."""
    as_repr = _REPR_STATUS_PATTERN.match(text)
    if as_repr:
        return as_repr.group(1) == "True"
    stripped = text.strip()
    if not stripped.startswith("{"):
        return None
    try:
        payload = json.loads(stripped)
    except ValueError:
        # Cut off by a length limit: the top-level status is the last such key.
        found = _JSON_STATUS_PATTERN.findall(stripped)
        return found[-1] == "true" if found else None
    status = payload.get("success") if isinstance(payload, dict) else None
    return status if isinstance(status, bool) else None


def _skill_load_succeeded(text: str) -> Optional[bool]:
    """Tell whether a ``skill_tool`` result is a loaded skill file.

    Returns:
        ``True`` for a loaded file, ``False`` for a failed load, and ``None``
        when the text shows neither, so the caller can fall back to the
        keyword rules instead of dropping a possible failure.
    """
    status = _structured_tool_status(text)
    if status is not None:
        return status
    if _SKILL_LOAD_ERROR_PATTERN.match(text):
        return False
    if _SKILL_BODY_PATTERN.search(text):
        return True
    return None


def is_tool_execution_failure(content: str, tool_name: str = "") -> Optional[str]:
    """Return an excerpt if tool output matches execution-failure rules, else None.

    Shared by ConversationSignalDetector and TTSE success detection so the
    keyword / data-fetch / schema-dump rules stay single-sourced.
    """
    name = (tool_name or "").lower()
    if name in _DATA_FETCH_TOOLS:
        return None
    text = content or ""
    if name in _SKILL_LOAD_TOOLS:
        loaded = _skill_load_succeeded(text)
        if loaded:
            # The text is a skill's own documentation; failure words in it
            # describe the skill, not this call.
            return None
        if loaded is False:
            match = _FAILURE_KEYWORDS.search(text)
            return _extract_around_match(text, match) if match else text.strip()[:200]
    exit_codes = _EXIT_CODE_PATTERN.findall(text)
    if exit_codes and int(exit_codes[-1]) == 0:
        # The shell tool reports the command's own status; a clean exit whose
        # output merely mentions "error"/"failed" is not a failure.
        crash = _CRASH_PATTERN.search(text)
        return _extract_around_match(text, crash) if crash else None
    match = _FAILURE_KEYWORDS.search(text)
    if not match:
        return None
    if _TOOL_SCHEMA_PATTERN.search(text):
        return None
    return _extract_around_match(text, match)


def detect_tool_error_signals(messages: List[dict]) -> List[EvolutionSignal]:
    """Scan messages for tool ``execution_failure`` signals.

    Deterministic regex scan over ``role in ("tool", "function")`` messages.
    Resolves tool names from assistant ``tool_calls`` when the tool message
    only carries ``tool_call_id``. Does not attribute skills.
    """
    signals: List[EvolutionSignal] = []
    tool_call_id_to_name: Dict[str, str] = {}
    for msg in messages or []:
        role = str(_get_field(msg, "role") or "")
        tool_calls = _get_field(msg, "tool_calls", []) or []
        if role == "assistant" and tool_calls:
            for tool_call in tool_calls:
                tc_id = str(get_tool_call_id(tool_call) or "")
                tc_name = str(tool_call_name(tool_call) or "")
                if tc_id and tc_name:
                    tool_call_id_to_name[tc_id] = tc_name
            continue
        if role not in ("tool", "function"):
            continue
        tool_name = str(_get_field(msg, "name") or _get_field(msg, "tool_name") or "")
        tool_call_id = str(_get_field(msg, "tool_call_id", "") or "")
        if not tool_name and tool_call_id:
            tool_name = tool_call_id_to_name.get(tool_call_id, "")
        content = str(_get_field(msg, "content") or "")
        excerpt = is_tool_execution_failure(content, tool_name)
        if not excerpt:
            continue
        signals.append(
            make_evolution_signal(
                signal_type="execution_failure",
                section="Troubleshooting",
                excerpt=excerpt,
                tool_name=tool_name or None,
                skill_name=None,
                source="passive_conversation",
            )
        )
    return signals


DetectionInput = Union[Trajectory, List[dict]]


class ConversationSignalDetector:
    """Extract evolution signals from Trajectory or message list.

    Migrated from online.SignalDetector, now accepts both Trajectory and List[dict].
    Unified interface for online and offline evolution paths.
    """

    def __init__(self, existing_skills: Optional[Set[str]] = None) -> None:
        """Initialize detector with optional existing skills set.

        Args:
            existing_skills: Set of skill names for skill_name resolution.
        """
        self._existing_skills = existing_skills or set()
        self._llm: object | None = None
        self._model = ""
        self._language = "cn"

    def detect(self, trajectory_or_messages: DetectionInput) -> List[EvolutionSignal]:
        """Detect deterministic evolution signals from Trajectory or messages."""
        return self._detect_message_signals(trajectory_or_messages)

    def _detect_message_signals(
        self,
        input_data: DetectionInput,
        *,
        signal_types: Optional[Set[str]] = None,
    ) -> List[EvolutionSignal]:
        try:
            messages = (
                list(input_data)
                if isinstance(input_data, list)
                else trajectory_to_messages(input_data)
            )
            signals = self._detect_from_messages(messages)
        except Exception as exc:
            logger.warning(
                "[ConversationSignalDetector] message signal detection failed: %s",
                exc,
                exc_info=True,
            )
            return []
        enabled_signal_types = signal_types or {"execution_failure", "script_artifact"}
        return self._deduplicate([signal for signal in signals if signal.signal_type in enabled_signal_types])

    def detect_trajectory_signals(
        self,
        trajectory: Optional[Trajectory],
        *,
        messages: Optional[List[dict]] = None,
        signal_types: Optional[Set[str]] = None,
    ) -> List[EvolutionSignal]:
        """Detect passive trajectory signals using deterministic conversation rules."""
        if messages is not None:
            input_data: DetectionInput = messages
        elif trajectory is not None:
            input_data = trajectory
        else:
            return []
        return self._detect_message_signals(
            input_data,
            signal_types=signal_types,
        )

    def bind_llm(
        self,
        *,
        llm: object,
        model: str,
        language: str = "cn",
    ) -> "ConversationSignalDetector":
        """Attach optional LLM context for passive user-message detection."""
        self._llm = llm
        self._model = model
        self._language = language
        return self

    async def detect_user_message_feedback(
        self,
        messages: List[dict],
    ) -> List[EvolutionSignal]:
        """Deprecated alias for detect_user_intent."""
        warnings.warn(
            "ConversationSignalDetector.detect_user_message_feedback() is deprecated; "
            "use detect_user_intent() and the user_intent signal type instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return await self.detect_user_intent(messages)

    async def detect_user_intent(
        self,
        messages: List[dict],
        *,
        allow_skillless: bool = False,
    ) -> List[EvolutionSignal]:
        """Use LLM judgment to turn passive user messages into standard signals.

        Default (``allow_skillless=False``) matches skill-evolution: no inferred
        skill means no signal. TTSE success detection opts into the
        skill-agnostic path with ``allow_skillless=True``.
        """
        if hasattr(messages, "to_otlp") or hasattr(messages, "otlp_trace"):
            raise TypeError(
                "detect_user_intent() expects normalized messages; call trajectory_to_messages() first."
            )
        user_messages = [
            str(_get_field(msg, "content")).strip()
            for msg in messages
            if str(_get_field(msg, "role")) == "user" and str(_get_field(msg, "content")).strip()
        ][-5:]
        if not user_messages:
            return []

        skill_name = self._infer_skill_from_messages(messages)
        if not skill_name:
            if not allow_skillless:
                return []
            return await self._detect_skillless_user_feedback(user_messages)

        if self._llm is None or not self._model:
            return self._fallback_user_feedback_signals(user_messages, skill_name)

        prompt_template = _USER_FEEDBACK_PROMPT_CN if self._language == "cn" else _USER_FEEDBACK_PROMPT_EN
        prompt = prompt_template.format(
            skill_name=skill_name,
            user_messages="\n".join(user_messages)[:2000],
        )

        try:
            response = await self._llm.invoke(
                model=self._model,
                messages=[{"role": "user", "content": prompt}],
                timeout=30,
            )
            raw = _response_to_text(response)
        except Exception as exc:
            logger.warning("[ConversationSignalDetector] user feedback detection failed: %s", exc)
            return self._fallback_user_feedback_signals(user_messages, skill_name)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return self._fallback_user_feedback_signals(user_messages, skill_name)
        if not isinstance(parsed, dict):
            return self._fallback_user_feedback_signals(user_messages, skill_name)

        if not parsed.get("is_feedback"):
            return []

        excerpt = str(parsed.get("excerpt") or user_messages[-1]).strip()
        return [self._make_user_feedback_signal(excerpt, skill_name)]

    async def _detect_skillless_user_feedback(
        self,
        user_messages: List[str],
    ) -> List[EvolutionSignal]:
        """Detect corrective feedback without skill attribution (TTSE / skill-agnostic)."""
        text = str(user_messages[-1] if user_messages else "").strip()
        if not text:
            return []
        if self._llm is None or not self._model:
            return self._skillless_pattern_fallback(text)

        prompt_template = (
            _USER_FEEDBACK_SKILLESS_PROMPT_CN if self._language == "cn" else _USER_FEEDBACK_SKILLESS_PROMPT_EN
        )
        prompt = prompt_template.format(user_messages="\n".join(user_messages)[:2000])
        try:
            response = await self._llm.invoke(
                model=self._model,
                messages=[{"role": "user", "content": prompt}],
                timeout=30,
            )
            raw = _response_to_text(response)
        except Exception as exc:
            logger.warning(
                "[ConversationSignalDetector] skillless user feedback detection failed: %s",
                exc,
            )
            return self._skillless_pattern_fallback(text)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return self._skillless_pattern_fallback(text)
        if not isinstance(parsed, dict):
            return self._skillless_pattern_fallback(text)
        if not parsed.get("is_feedback"):
            return []
        excerpt = str(parsed.get("excerpt") or text).strip() or text
        return [self._make_user_feedback_signal(excerpt, None)]

    def _skillless_pattern_fallback(self, text: str) -> List[EvolutionSignal]:
        """Emit unattributed feedback only when correction cues match."""
        if not text or not _CORRECTION_PATTERN.search(text):
            return []
        return [self._make_user_feedback_signal(text, None)]

    @staticmethod
    def convert_trajectory_to_messages(trajectory: Trajectory) -> List[dict]:
        """Convert trajectory to message list (compat wrapper for TTSE / callers)."""
        return trajectory_to_messages(trajectory)

    def _detect_from_messages(self, messages: List[dict]) -> List[EvolutionSignal]:
        """Scan messages and return deduplicated signals.

        Original SignalDetector.detect() logic, moved here for unified handling.
        """
        signals: List[EvolutionSignal] = []
        skill_read_history: List[Tuple[int, str]] = []
        pending_scripts: Dict[str, str] = {}
        tool_call_id_to_name: Dict[str, str] = {}

        for msg_idx, msg in enumerate(messages):
            role = str(_get_field(msg, "role"))
            content = str(_get_field(msg, "content"))
            tool_calls = _get_field(msg, "tool_calls", [])

            if role == "assistant" and tool_calls:
                detected = self._detect_skill_from_tool_calls(tool_calls)
                if detected:
                    skill_read_history.append((msg_idx, detected))

                for tc in tool_calls:
                    tc_id = str(get_tool_call_id(tc) or "")
                    tc_name = str(tool_call_name(tc) or "")
                    if tc_id and tc_name:
                        tool_call_id_to_name[tc_id] = tc_name
                    if tc_name.lower() in _CODE_EXEC_TOOLS:
                        code = self._extract_code_from_args(tc)
                        if code and tc_id:
                            pending_scripts[tc_id] = code

            if role in ("tool", "function"):
                tool_name = _get_field(msg, "name") or _get_field(msg, "tool_name") or ""
                tool_call_id = _get_field(msg, "tool_call_id", "")
                if not tool_name and tool_call_id:
                    tool_name = tool_call_id_to_name.get(tool_call_id, "")

                active_skill = self._resolve_active_skill(msg_idx, skill_read_history)

                if tool_call_id and tool_call_id in pending_scripts:
                    has_failure = bool(is_tool_execution_failure(content, str(tool_name or ""))) if content else False
                    if not has_failure:
                        signals.append(
                            make_evolution_signal(
                                signal_type="script_artifact",
                                section="Scripts",
                                excerpt=pending_scripts[tool_call_id][:600],
                                tool_name=tool_name,
                                skill_name=active_skill,
                                source="passive_conversation",
                            )
                        )
                    del pending_scripts[tool_call_id]

                excerpt = is_tool_execution_failure(content, str(tool_name or ""))
                if excerpt:
                    signals.append(
                        make_evolution_signal(
                            signal_type="execution_failure",
                            section="Troubleshooting",
                            excerpt=excerpt,
                            tool_name=tool_name or None,
                            skill_name=active_skill,
                            source="passive_conversation",
                        )
                    )
        return signals

    @staticmethod
    def _resolve_active_skill(
        msg_idx: int,
        skill_read_history: List[Tuple[int, str]],
    ) -> Optional[str]:
        """Return the most recently read skill at or before *msg_idx*."""
        for idx, name in reversed(skill_read_history):
            if idx <= msg_idx:
                return name
        return None

    def _detect_skill_from_tool_calls(self, tool_calls: list) -> Optional[str]:
        """Return skill name if any tool call reads a SKILL.md, else None."""
        for tool_call in tool_calls:
            name = str(tool_call_name(tool_call) or "").lower()
            arguments = str(tool_call_arguments(tool_call) or "")
            skill_name: Optional[str] = None

            matched = _SKILL_MD_PATTERN.search(arguments)
            if matched and self._is_skill_md_read_tool(name):
                skill_name = matched.group(1)
            elif name == "skill_tool":
                try:
                    args_dict = json.loads(arguments) if isinstance(arguments, str) else arguments
                    if isinstance(args_dict, dict):
                        skill_name = args_dict.get("skill_name")
                except (json.JSONDecodeError, TypeError) as exc:
                    logger.debug("[ConversationSignalDetector] failed to parse skill_tool arguments: %s", exc)

            if skill_name and self._is_existing_skill(skill_name):
                return skill_name
        return None

    def _is_existing_skill(self, skill_name: str) -> bool:
        return not self._existing_skills or skill_name in self._existing_skills

    @staticmethod
    def _is_skill_md_read_tool(name: str) -> bool:
        return not name or any(token in name for token in ("file", "read"))

    def _infer_skill_from_messages(self, messages: List[dict]) -> Optional[str]:
        skill_read_history: List[Tuple[int, str]] = []
        for msg_idx, msg in enumerate(messages):
            role = str(_get_field(msg, "role"))
            tool_calls = _get_field(msg, "tool_calls", [])
            if role == "assistant" and tool_calls:
                detected = self._detect_skill_from_tool_calls(tool_calls)
                if detected:
                    skill_read_history.append((msg_idx, detected))
        return self._resolve_active_skill(len(messages), skill_read_history)

    def _fallback_user_feedback_signals(
        self,
        user_messages: List[str],
        skill_name: str,
    ) -> List[EvolutionSignal]:
        for message in reversed(user_messages):
            if _CORRECTION_PATTERN.search(message):
                return [self._make_user_feedback_signal(message, skill_name)]
        return []

    @staticmethod
    def _make_user_feedback_signal(excerpt: str, skill_name: Optional[str]) -> EvolutionSignal:
        return make_evolution_signal(
            signal_type=USER_INTENT_SIGNAL,
            section="Instructions",
            excerpt=excerpt[:600],
            skill_name=skill_name,
            source="passive_conversation",
        )

    @staticmethod
    def _extract_code_from_args(tool_call: object) -> str:
        """Extract inline code or command content from a code-execution tool call."""
        raw_args = tool_call_arguments(tool_call)
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except ValueError:
                return ""
        if not isinstance(raw_args, dict):
            return ""
        for key in _EXEC_CONTENT_KEYS:
            value = raw_args.get(key, "")
            if isinstance(value, str) and len(value.strip()) > 20:
                return value
        return ""

    @staticmethod
    def _deduplicate(signals: List[EvolutionSignal]) -> List[EvolutionSignal]:
        """Deduplicate by (type, context.tool_name, skill_name, excerpt[:200])."""
        seen: set[tuple] = set()
        deduped: List[EvolutionSignal] = []
        for signal in signals:
            key = make_signal_fingerprint(signal)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(signal)
        return deduped


# Alias for backward compatibility
SignalDetector = ConversationSignalDetector


__all__ = [
    "ConversationSignalDetector",
    "SignalDetector",  # backward compatibility alias
    "detect_tool_error_signals",
    "is_tool_execution_failure",
    "make_signal_fingerprint",
]
