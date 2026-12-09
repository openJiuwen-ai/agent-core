# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The model's side of revert: read the revert list, and ask for a revert that a person confirms.

``list_revertible_operations`` shows the model the operations of recent rounds with
their numbers. ``revert_operations`` never runs on the model's word alone:
:class:`RevertConfirmRail` plans the revert before the call, pauses it with the plan
for a person, and only an approval lets the call run the plan. A rejection
returns the person's answer instead.
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any, Optional

from pydantic import ConfigDict, Field, ValidationError

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool import Tool, ToolCard, ToolExposure
from openjiuwen.core.single_agent.interrupt.response import InterruptRequest
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.interrupt.confirm_rail import ConfirmInterruptRail, ConfirmPayload
from openjiuwen.harness.rails.interrupt.interrupt_base import InterruptDecision
from openjiuwen.harness.revert.effects import parse_args
from openjiuwen.harness.revert.models import Initiator, RoundView, RevertApproval, RevertPlan
from openjiuwen.harness.revert.presentation import later_text, plan_action, unchecked_text
from openjiuwen.harness.revert.reasons import reason_text

if TYPE_CHECKING:
    from openjiuwen.harness.revert.manager import RevertManager

REVERT_TOOL = "revert_operations"
LIST_TOOL = "list_revertible_operations"
PLAN_ARG = "_revert_plan_id"
"""Argument the confirm rail adds once a person approved; the model never fills it."""

_TEXTS = {
    "cn": {
        LIST_TOOL: "列出最近几轮里可以撤销的操作及其编号（#n）。撤销用 revert_operations。",
        "rounds": "最多列出多少轮，默认 5。",
        REVERT_TOOL: "撤销 list_revertible_operations 列出的操作，例如装错的包或改坏的文件。执行前会请用户确认，"
                     "之后改过同一文件或包的操作会一并撤销。只能撤销列表里标为可撤销的编号。",
        "op_ids": "要撤销的操作编号，例如 [7, 8]。",
        "reason": "为什么要撤销，会展示给用户。",
        "missing": "这次撤销没有经过用户确认，没有执行。",
        "approve": ("同意撤销", "按这张撤销单执行一次"),
        "reject": ("拒绝", "不撤销，并告诉模型"),
    },
    "en": {
        LIST_TOOL: "List the operations of recent rounds that can be reverted, with their numbers (#n). "
                   "Revert them with revert_operations.",
        "rounds": "How many rounds to list; 5 by default.",
        REVERT_TOOL: "Revert operations listed by list_revertible_operations, such as a wrong install or a "
                     "broken edit. The user confirms first; later operations on the same files or packages are "
                     "reverted too. Only numbers listed as revertible can be reverted.",
        "op_ids": "Numbers of the operations to revert, for example [7, 8].",
        "reason": "Why to revert them; shown to the user.",
        "missing": "This revert was not confirmed by the user, so it did not run.",
        "approve": ("Revert", "Run this revert plan once"),
        "reject": ("Reject", "Do not revert; the model is told"),
    },
}


def _session_id(kwargs: dict) -> str | None:
    session = kwargs.get("session")
    return session.get_session_id() if session is not None and hasattr(session, "get_session_id") else None


def render_rounds(rounds: list[RoundView]) -> str:
    """The revert list as plain text, one line per operation."""
    lines = []
    for view in rounds:
        lines.append(f"round {view.round}: {view.query}")
        for op in view.operations:
            if op.reverted_by is not None:
                state = f"reverted by #{op.reverted_by}"
            elif op.revertible:
                state = "revertible: " + "; ".join(op.revert)
                if op.reason:  # Part of it cannot be reverted and stays.
                    state += f" — stays after the revert: {op.reason}"
            else:
                state = f"cannot be reverted: {op.reason}"
            what = f"revert of {', '.join(f'#{n}' for n in op.revert_of)}" if op.revert_of else op.args_summary
            lines.append(f"  #{op.op_id} {op.tool_name}: {what} — {state}")
    return "\n".join(lines) or "no operations yet"


def render_plan(plan: RevertPlan, language: str = "en") -> str:
    """What the person is asked to confirm."""
    cn = language != "en"
    title = "模型申请撤销" if cn else "Revert requested by the model"
    lines = [title + (("：" if cn else ": ") + plan.reason if plan.reason else "")]
    for op in plan.operations:
        lines.extend(["", f"#{op.op_id} {op.tool_name}: {op.args_summary}"])
        if op.pulled_in:
            shared = ", ".join(op.shared)
            lines.append(f"连带撤销：在 #{op.pulled_by} 之后也改了 {shared}" if cn
                         else f"Included because it changed {shared} after #{op.pulled_by}")
        lines.extend(f"  - {plan_action(action, cn)}" for action in op.actions)
        if any(action.requires_verification for action in op.actions):
            lines.append("  ! 命令结果未知，请核实后在工具撤销面板勾选已完成。" if cn else
                         "  ! Command result unknown. Verify its effect, then mark it complete in Tool Revert.")
        prefix = "  ! 无法撤销：" if cn else "  ! cannot revert: "
        lines.extend(prefix + reason_text(reason, cn) for reason in op.blockers)
    later = {key: kind for op in plan.operations for action in op.actions for key, kind in action.overwrites.items()}
    if later:
        prefix = ("撤销会覆盖或删除之后的人为改动：" if cn
                  else "This revert overwrites or deletes later changes by someone else: ")
        lines.extend(["", prefix + later_text(later, cn)])
    unchecked = unchecked_text([action for op in plan.operations for action in op.actions], cn)
    if unchecked:
        prefix = ("调用后的状态没有记下，无法确认之后有没有人改动，撤销仍会恢复到调用前：" if cn
                  else "Not recorded after the call, so later changes by someone else cannot be told; "
                       "the revert still puts them back to before the call: ")
        lines.extend(["", prefix + unchecked])
    return "\n".join(lines)


class ListRevertibleOperationsTool(Tool):
    def __init__(self, manager: "RevertManager", language: str = "cn"):
        texts = _TEXTS["en" if language == "en" else "cn"]
        super().__init__(ToolCard(
            id=f"{LIST_TOOL}_{uuid.uuid4().hex[:8]}", name=LIST_TOOL, description=texts[LIST_TOOL],
            exposure=ToolExposure.DIRECT,  # Shown even when other tools wait behind tool_search.
            input_params={"type": "object", "properties": {
                "rounds": {"type": "integer", "description": texts["rounds"]},
            }},
        ))
        self._manager = manager

    async def invoke(self, inputs: dict, **kwargs: Any) -> dict:
        session_id = _session_id(kwargs)
        if session_id is None:
            return {"success": False, "error": "no session"}
        rounds = inputs.get("rounds") if isinstance(inputs.get("rounds"), int) else 5
        views = await self._manager.list_rounds(session_id, limit=max(1, rounds))
        return {"success": True, "content": render_rounds(views)}

    async def stream(self, inputs: dict, **kwargs: Any):
        yield await self.invoke(inputs, **kwargs)


class RevertOperationsTool(Tool):
    def __init__(self, manager: "RevertManager", language: str = "cn"):
        self._texts = _TEXTS["en" if language == "en" else "cn"]
        super().__init__(ToolCard(
            id=f"{REVERT_TOOL}_{uuid.uuid4().hex[:8]}", name=REVERT_TOOL, description=self._texts[REVERT_TOOL],
            exposure=ToolExposure.DIRECT,
            parallel_safe=False,  # A revert scans like a call; another call at the same time would mix into it.
            input_params={"type": "object", "properties": {
                "op_ids": {"type": "array", "items": {"type": "integer"}, "description": self._texts["op_ids"]},
                "reason": {"type": "string", "description": self._texts["reason"]},
            }, "required": ["op_ids", "reason"]},
        ))
        self._manager = manager

    async def invoke(self, inputs: dict, **kwargs: Any) -> dict:
        plan_id = inputs.get(PLAN_ARG)
        if not isinstance(plan_id, str) or not plan_id:
            return {"success": False, "error": self._texts["missing"]}
        approval = RevertApproval(
            plan_id=plan_id,
            cancelled_actions=[str(a) for a in inputs.get("_cancelled_actions") or []],
        )
        result = await self._manager.apply_revert(approval, initiator=Initiator.MODEL, session_id=_session_id(kwargs))
        return {"success": result.status.value == "completed", "content": result.note, "status": result.status.value}

    async def stream(self, inputs: dict, **kwargs: Any):
        yield await self.invoke(inputs, **kwargs)


class RevertConfirmPayload(ConfirmPayload):
    """Human answer to a model's revert request, including excluded commands.

    ``auto_confirm`` and ``persist_allow`` are accepted for hosts that send them
    with every answer, and ignored: every revert is asked.
    """

    model_config = ConfigDict(extra="forbid")
    cancelled_actions: list[str] = Field(default_factory=list)


def _answer_schema() -> dict:
    """The answer schema hosts are shown: without the fields that remember an answer."""
    schema = RevertConfirmPayload.model_json_schema()
    for name in ("auto_confirm", "persist_allow"):
        schema["properties"].pop(name, None)
    return schema


class RevertConfirmRail(ConfirmInterruptRail):
    """Pauses every ``revert_operations`` call with its plan until a person answers.

    The answer is a :class:`RevertConfirmPayload` or a matching dictionary with
    ``cancelled_actions`` as in :class:`RevertApproval`.
    Auto-confirmation does not apply.
    """

    def __init__(self, manager: "RevertManager"):
        super().__init__(tool_names=[REVERT_TOOL])
        self.request.payload_schema = _answer_schema()
        self._manager = manager

    def _options(self, language: str) -> list[dict[str, str]]:
        """Approve once or reject: a host must not offer to remember the answer, every revert is asked."""
        texts = _TEXTS[language]
        return [{"label": texts[key][0], "value": value, "description": texts[key][1]}
                for key, value in (("approve", "allow_once"), ("reject", "reject"))]

    async def resolve_interrupt(
        self,
        ctx: AgentCallbackContext,
        tool_call: Optional[ToolCall],
        user_input: Optional[Any],
        auto_confirm_config: Optional[dict] = None,
    ) -> InterruptDecision:
        call_id = getattr(tool_call, "id", "") or ""
        if user_input is None:
            args = parse_args(getattr(tool_call, "arguments", None))
            session_id = ctx.session.get_session_id() if ctx.session is not None else ""
            try:
                op_ids = [int(n) for n in args.get("op_ids") or []]
                plan = await self._manager.plan_revert(session_id, op_ids, initiator=Initiator.MODEL,
                                                     reason=str(args.get("reason") or ""))
            except Exception as exc:  # Bad numbers or a greyed operation: tell the model, ask nobody.
                return self.reject(tool_result=f"Revert was not planned: {exc}")
            language = self._manager.display_language()  # The person's, which may differ from the agent's.
            return self.interrupt(InterruptRequest(
                message=render_plan(plan, language), payload_schema=self.request.payload_schema,
                ui_options=self._options(language), metadata={"revert_plan": plan.model_dump(mode="json")},
            ))
        # The plan shown travels in the answered request, so it survives a restart between pause and resume.
        own = self.find_own_answer(ctx.extra, call_id)
        plan_id = ((own.request.metadata or {}).get("revert_plan") or {}).get("plan_id") if own else None
        if not plan_id:
            return self.reject(tool_result="Revert was not run: the confirmation was lost; ask again.")
        # Another rail may pause the same call after this answer; it comes back then and was acted on already.
        answered_before = self.is_carried_answer(ctx.extra, call_id)
        try:
            answer = RevertConfirmPayload.model_validate(user_input)
        except ValidationError:
            if not answered_before:
                await self._manager.decline_revert(plan_id)
            return self.reject(tool_result="Invalid revert confirmation; use the advertised revert answer schema.")
        if not answer.approved:
            if not answered_before:
                await self._manager.decline_revert(plan_id)
            return self.reject(tool_result=f"The user declined the revert. {answer.feedback}".strip())
        args = parse_args(getattr(tool_call, "arguments", None))
        args.update({PLAN_ARG: plan_id, "_cancelled_actions": answer.cancelled_actions})
        return self.approve(new_args=json.dumps(args))
