# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Autonomous review-request body.

Scheduled dispatch does not call this. Its handoff stays in
``agent/scheduling/`` mailbox templates.
"""

from __future__ import annotations

import re
from pathlib import Path

from openjiuwen.agent_teams.i18n import t
from openjiuwen.agent_teams.prompts.messages import USER_REQUEST_INLINE_CHARS
from openjiuwen.agent_teams.prompts.verifier_recipe import (
    is_contract_verifier,
    temp_verifier_prompt,
    temp_verifier_template_path,
)
from openjiuwen.agent_teams.user_request import strip_front_matter, user_request_path

_MISSING_CN = (
    "本轮没有读到 USER_REQUEST.md。先按路径 read_file 全文。"
    "仍没有正文则 verify_task(decision='fail')，类别写「契约问题：没有用户原话」，不要只按任务卡通过。"
)
_MISSING_EN = (
    "USER_REQUEST.md was not readable for this review. read_file the full path first. "
    "If there is still no body, call verify_task(decision='fail') with category "
    "\"contract issue: no user request\", and do not pass on the task card alone."
)
_UNSYNCED_CN = (
    "本轮没有读到 USER_REQUEST.md。版本控制已关闭，基准未同步，不要据此 fail。"
    "先按路径 read_file；读到正文后再按用户原话验收。"
)
_UNSYNCED_EN = (
    "USER_REQUEST.md was not readable for this review. Version control is off, "
    "so the baseline was not synced. Do not fail for that. "
    "read_file the path first; once the body is readable, judge against the user's words."
)


def build_review_request_body(
    *,
    member_name: str,
    task_id: str,
    author: str | None,
    review_round: int,
    workspace_path: str | None,
    language: str = "cn",
    version_control: bool | None = None,
    task_content: str | None = None,
) -> str:
    """Opening i18n line plus the seat-specific acceptance block.

    ``USER_REQUEST.md`` is read here, at send time. The standing verifier
    does not get a second copy of ``contract_verifier.md``. Every other
    reviewer gets ``temp_verifier.md``, scoped to this ``task_id``.
    """
    lang = "en" if str(language).lower().startswith("en") else "cn"
    opening = t(
        "dispatcher.task_submitted_for_review_to_reviewer",
        lang=lang,
        task_id=task_id,
        author=author or "?",
    )
    block = _acceptance_block(
        member_name=member_name,
        task_id=task_id,
        review_round=int(review_round or 0),
        workspace_path=workspace_path,
        language=lang,
        version_control=version_control,
        task_content=task_content,
    )
    return f"{opening}\n\n{block}"


def _acceptance_block(
    *,
    member_name: str,
    task_id: str,
    review_round: int,
    workspace_path: str | None,
    language: str,
    version_control: bool | None = None,
    task_content: str | None = None,
) -> str:
    request_path, request_body = _read_user_request(workspace_path)
    request_section = _user_request_section(
        request_path,
        request_body,
        language,
        version_control=version_control,
    )
    header = f"【本轮验收｜仅 task_id={task_id}｜review_round={review_round}】"
    if language == "en":
        header = f"[This review | task_id={task_id} only | review_round={review_round}]"
    measurable = _measurable_criteria_line(language)
    spec_section = _spec_paths_section(task_content, workspace_path, language)
    if is_contract_verifier(member_name):
        persona_note = (
            "验收条文已在你的系统人设中，本消息不重复。"
            if language == "cn"
            else "The acceptance rules are already in your persona. This message does not repeat them."
        )
        path_line = _path_line("USER_REQUEST 路径" if language == "cn" else "USER_REQUEST path", request_path, language)
        parts = [header, measurable]
        if spec_section:
            parts.extend(["", spec_section])
        parts.extend([persona_note, "", path_line, "", request_section])
        return "\n".join(parts)
    contract_path = str(temp_verifier_template_path(language=language))
    contract = temp_verifier_prompt(language=language)
    clipped = len(contract) > USER_REQUEST_INLINE_CHARS
    contract_note = (
        "已截断，请按契约路径 read_file。"
        if language == "cn"
        else f"Truncated. Continue with read_file at `{contract_path}`."
    )
    contract_body = _clip(contract, note=contract_note)
    scope = (
        "下面的验收条文只用于对本 task_id 调用 verify_task。它不替换你的角色人设。"
        "条文里的「不实现、不改交付文件」只约束你对本 task_id 的这一次验收，"
        "不约束你在其他任务上的本职工作。"
        if language == "cn"
        else (
            "The acceptance rules below apply only when you call verify_task for this task_id. "
            "They do not replace your role persona. \"Do not implement or edit deliverables\" "
            "constrains only this review of this task_id, not your other work."
        )
    )
    contract_label = "契约路径" if language == "cn" else "Contract path"
    request_label = "USER_REQUEST 路径" if language == "cn" else "USER_REQUEST path"
    rules_heading = "## 验收条文" if language == "cn" else "## Acceptance rules"
    parts = [header, measurable]
    if spec_section:
        parts.extend(["", spec_section])
    parts.append(scope)
    parts.append("")
    if clipped:
        parts.append(_path_line(contract_label, contract_path, language))
    parts.extend(
        [
            _path_line(request_label, request_path, language),
            "",
            rules_heading,
            contract_body,
            "",
            request_section,
        ]
    )
    return "\n".join(parts)


def _measurable_criteria_line(language: str) -> str:
    if language == "cn":
        return (
            "可机测条件（次数、下限、禁止项）只有在来自用户原话或【验收规格路径】时，才作为 fail 依据。"
            "content 自行加严或放宽的次数、下限、禁止项不要 fail。"
            "产物已符合用户原话时直接 verify_task(decision='pass')，不要因此 fail。"
            "角色清单过了但用户原话或规格路径里的条件没过，必须 verify_task(decision='fail')。"
        )
    return (
        "Machine-checkable criteria (counts, floors, bans) are fail grounds only when they "
        "come from the user's own words or Acceptance-spec paths. Do not fail on counts, "
        "floors, or bans that content tightened or loosened on its own. When the artifact "
        "already matches the user's words, call verify_task(decision='pass'). "
        "Do not fail for a warped task card. A pass does not keep feedback. "
        "If the role checklist passes but a "
        "criterion in the user's words or the spec paths does not, call verify_task(decision='fail')."
    )


def _user_request_section(
    path: str | None,
    body: str,
    language: str,
    *,
    version_control: bool | None = None,
) -> str:
    heading = "## 用户原话（本轮送审时读取）" if language == "cn" else "## User request (read at review send time)"
    if not body:
        if version_control is False:
            missing = _UNSYNCED_CN if language == "cn" else _UNSYNCED_EN
        else:
            missing = _MISSING_CN if language == "cn" else _MISSING_EN
        return f"{heading}\n{missing}"
    note = (
        "已截断。忽略文首 ---。同一事项以后来的 Follow-up 为准。请 read_file 全文后再裁决。"
        if language == "cn"
        else (
            "Truncated. Ignore a leading ---. A later Follow-up on the same point wins. "
            f"read_file the full file at `{path}` before you vote."
        )
    )
    return f"{heading}\n{_clip(body, note=note)}"


def _path_line(label: str, path: str | None, language: str) -> str:
    if path:
        return f"{label}：`{path}`" if language == "cn" else f"{label}: `{path}`"
    missing = "（本轮没有工作区路径）" if language == "cn" else "(no workspace path for this review)"
    return f"{label}：{missing}" if language == "cn" else f"{label}: {missing}"


def _read_user_request(workspace_path: str | None) -> tuple[str | None, str]:
    if not workspace_path:
        return None, ""
    path = user_request_path(workspace_path)
    try:
        shown = str(path.resolve())
    except OSError:
        shown = str(path)
    if not path.is_file():
        return shown, ""
    try:
        body = strip_front_matter(path.read_text(encoding="utf-8"))
    except OSError:
        return shown, ""
    return shown, body


def _clip(text: str, *, note: str) -> str:
    if len(text) <= USER_REQUEST_INLINE_CHARS:
        return text
    return text[:USER_REQUEST_INLINE_CHARS].rstrip() + "\n" + note


_SPEC_MARK_RE = re.compile(r"【验收规格路径】|Acceptance-spec paths", re.IGNORECASE)
_NEXT_SECTION_RE = re.compile(r"\n\s*(?:【|##\s+\S)")
_PATH_LABEL_RE = re.compile(r"^(?:路径|path)\s*[:：]\s*", re.IGNORECASE)
_SPEC_PROBE_LIMIT = 8


def _extract_spec_paths(content: str | None) -> list[str]:
    """Paths listed under the task card's acceptance-spec heading."""
    text = content or ""
    match = _SPEC_MARK_RE.search(text)
    if not match:
        return []
    rest = text[match.end():]
    stop = _NEXT_SECTION_RE.search(rest)
    block = rest[: stop.start()] if stop else rest
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        text = _PATH_LABEL_RE.sub("", raw.strip().strip("`").strip()).rstrip("。.")
        if not text or text in seen or not _looks_like_path(text):
            return
        seen.add(text)
        found.append(text)

    for quoted in re.findall(r"`([^`]+)`", block):
        add(quoted)
    for line in block.splitlines():
        add(line.strip().lstrip("-*• ").lstrip("0123456789.）) "))
    return found[:_SPEC_PROBE_LIMIT]


def _looks_like_path(text: str) -> bool:
    if len(text) > 400 or any(mark in text for mark in ("。", "？", "！", "?", "；")):
        return False
    if re.search(r"[\\/]", text):
        return True
    return bool(re.search(r"\.(?:md|txt|json|csv|ya?ml|py|docx|pdf|html)$", text, re.IGNORECASE))


def _probe_spec_path(raw: str, workspace_path: str | None) -> tuple[str, str]:
    """Return ``(state, shown)`` where state is ok, empty, or missing."""
    candidate = Path(raw)
    if not candidate.is_absolute() and workspace_path:
        candidate = Path(workspace_path) / candidate
    try:
        shown = str(candidate.resolve())
    except OSError:
        shown = str(candidate)
    try:
        if not candidate.is_file():
            return "missing", shown
        size = candidate.stat().st_size
    except OSError:
        return "missing", shown
    if size == 0:
        return "empty", shown
    try:
        with candidate.open(encoding="utf-8", errors="replace") as handle:
            sample = handle.read(4096)
    except OSError:
        return "missing", shown
    if sample.strip():
        return "ok", shown
    if size > len(sample.encode("utf-8", errors="replace")):
        return "ok", shown
    return "empty", shown


def _spec_paths_section(
    task_content: str | None,
    workspace_path: str | None,
    language: str,
) -> str:
    paths = _extract_spec_paths(task_content)
    if not paths:
        return ""
    lines: list[str] = []
    unavailable = False
    for raw in paths:
        state, shown = _probe_spec_path(raw, workspace_path)
        if language == "cn":
            note = {"ok": "有正文，验收前用 read_file 精读", "empty": "内容为空", "missing": "读不到"}[state]
        else:
            note = {"ok": "has a body; read_file it before voting", "empty": "empty", "missing": "unreadable"}[state]
        if state != "ok":
            unavailable = True
        lines.append(f"- `{shown}`：{note}" if language == "cn" else f"- `{shown}`: {note}")
    if language == "cn":
        heading = "## 验收规格路径（本轮送审时读取）"
        verdict = (
            "上列路径有的读不到或内容为空。verify_task(decision='fail')，类别写规格不可用。"
            "不要用产物符合用户原话代替没读到的规格。"
            if unavailable
            else "上列路径都有正文。先 read_file，再按用户原话和这些规格裁决。"
        )
    else:
        heading = "## Acceptance-spec paths (read at review send time)"
        verdict = (
            "A path above is unreadable or empty. verify_task(decision='fail') and "
            "categorize it as spec unavailable. Do not treat a match to the user's words "
            "as a substitute for the unread spec."
            if unavailable
            else "Every path above has a body. read_file them, then judge against the user's words and these specs."
        )
    return "\n".join([heading, *lines, verdict])


__all__ = ["build_review_request_body"]
