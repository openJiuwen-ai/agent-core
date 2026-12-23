"""Runtime wiring for explicitly selected ``deliberative-delivery`` requests.

``DeliveryHardeningRail`` turns the native task-board flow into a protected
delivery flow, but only for the single final delivery task registered by a
request that explicitly selected and successfully loaded the
``deliberative-delivery`` Skill:

* the Leader's ``update_task`` that attaches a reviewer auto-registers the
  final task once the light-decision document yields structured required
  paths;
* the independent reviewer can request a fixed static audit in a read-only
  verification sandbox. Ordinary shell results are never evidence.

Registration requires a successful load in the current request. A bound task's
review may resume later without relaunching Skill-driven registration.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sys
import tempfile
from typing import Any, Callable, Iterable

from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.delivery.freezer import _sha256_file
from openjiuwen.agent_teams.delivery.models import (
    CandidateManifest,
    DeliveryRegistration,
)
from openjiuwen.agent_teams.delivery import validator_contract
from openjiuwen.agent_teams.delivery.store import DeliveryStore, DeliveryStoreError, validator_intact
from openjiuwen.agent_teams.paths import team_workspace_dir
from openjiuwen.agent_teams.schema.status import TaskStatus
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.skill.request_scope import (
    DELIBERATIVE_DELIVERY_SKILL,
    RequestScope,
    get_active_scope,
    guard_critic_message,
)
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, mark_tool_skipped, tool_call_skipped
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.tools.base_tool import ToolOutput

# A normal shell callback cannot attest where a command executed.
_AUDIT_COMMAND = "delivery_quick_audit"
_COMMAND_TOOLS = {"bash", "execute_cmd"}
_DIRECT_FILE_WRITE_TOOLS = {"write_file", "edit_file"}
_READ_INSPECT_TOOLS = {"read_file", "list_dir", "glob", "grep"}
_ACCEPTANCE_ERRATUM_PREFIX = "[ACCEPTANCE_ERRATUM]"
_RULING_PREFIX = "[RULING]"

_UPDATE_TASK_TOOL = "update_task"
_VERIFY_TASK_TOOL = "verify_task"
_DECISION_DIR = "_deliberation"
_DELIVERY_MANIFEST_NAME = "delivery.json"
_DECISION_SUFFIXES = (".md", ".json")
_DEFAULT_OUTPUT_DIR = "_delivery"
_REQUIRED_MARKER_RE = re.compile(
    r"required_paths|required\s+paths|必交相对路径|必交路径",
    re.IGNORECASE,
)
_REQUIRED_START_RE = re.compile(
    r"^\s*(?:[-*+]\s*)?(?:\*\*)?(?:required_paths|required\s+paths|必交相对路径|必交路径)"
    r"(?:\*\*)?\s*[:：]",
    re.IGNORECASE,
)
_STRUCTURED_LINE_RE = re.compile(
    r"^\s*(?:[-*+]|\d+[.)])?\s*(?:\*\*|__)?"
    r"(?:(?:产出根|输出根目录|输出目录|草稿目录|正式交付目录|正式目录|发布目标目录|发布目录)\s*[（(]?\s*)?"
    r"(?:\*\*|__)?`?(?P<key>output_root|outputRoot|输出根目录|output_dir|outputDir|"
    r"publish_target_dir|publishTargetDir|发布目录|publish_dir|publishDir)`?"
    r"(?:\*\*|__)?\s*(?:[（(][^）)\n:：]{1,60}[）)])?\s*[）)]?(?:\*\*|__)?\s*[:：]\s*(?P<value>.+?)\s*$",
    re.IGNORECASE,
)
_UNPARSED_ROOT_HINT_RE = re.compile(
    r"^\s*(?:[-*+]|\d+[.)])?\s*[^:：\n]*(?:\boutput_root\b|\bpublish_target_dir\b|输出根目录|发布目录|正式交付目录)[^:：\n]*[:：]",
    re.IGNORECASE,
)
_SAME_AS_ABOVE_VALUES = frozenset(
    {
        "同上",
        "同前",
        "同output_root",
        "同 output_root",
        "同产出根",
        "同输出根目录",
        "same",
        "same as above",
        "same as output_root",
        "ditto",
    }
)
_PROJECT_ROOT_ALIASES = frozenset(
    {
        "项目目录",
        "当前项目目录",
        "会话项目目录",
        "用户项目目录",
        "输出目录",
        "用户指定输出目录",
        "工作区根目录",
        "根目录",
        ".",
        "./",
    }
)
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
_TABLE_ROW_RE = re.compile(r"^\s*\|(.+)\|\s*$")
_BOLD_SECTION_RE = re.compile(r"^\s*\*\*[^*]+\*\*\s*[:：]?\s*$")
_DECISION_PATH_RE = re.compile(
    r"(?P<path>(?:[A-Za-z]:)?[^\s`'\"<>()（）【】]*_deliberation[\\/]+"
    r"(?:delivery\.json|decision(?:\.md|\.json)))",
    re.IGNORECASE,
)

_JSON_REQUIRED_KEYS = frozenset(
    {"required_paths", "requiredPaths", "必交相对路径", "必交路径"}
)
_JSON_ITEM_PATH_KEYS = frozenset(
    {"path", "relative_path", "required_path", "必交相对路径", "必交路径"}
)
_JSON_OUTPUT_KEYS = frozenset(
    {"output_root", "outputRoot", "输出根目录", "output_dir", "outputDir"}
)
_JSON_PUBLISH_KEYS = frozenset(
    {
        "publish_target_dir",
        "publishTargetDir",
        "发布目录",
        "publish_dir",
        "publishDir",
    }
)

# ``output_summary`` is review evidence handed to a human/LLM reader, not a
# transcript: keep it long enough to prove the check ran, short enough to stay
# readable in an outcome record.
SUMMARY_LIMIT = 500


@dataclass(frozen=True)
class DeliveryVerificationContext:
    """Read-only acceptance context for one independent reviewer.

    ``candidate_dir`` is the frozen payload (never writable); ``scratch_dir``
    is a per-reviewer, per-round directory the reviewer may write to. Both are
    resolved from the current frozen candidate so a stale round can never be
    handed to the verification sandbox.
    """

    task_id: str
    candidate_dir: Path
    scratch_dir: Path
    manifest: CandidateManifest
    registration: DeliveryRegistration
    sysop_card: Any = None


@dataclass(frozen=True)
class _Decision:
    """Structured light-decision facts used for auto-registration."""

    ref: str
    required_paths: list[str]
    optional_paths: list[str] = field(default_factory=list)
    output_root: str = ""
    publish_target_dir: str = ""
    preserve_draft: bool = False
    publish_scope: str = "all"
    single_project_root: bool = False
    inherit_from: str = ""
    deleted_paths: tuple[str, ...] = ()


class DeliveryHardeningRail(DeepAgentRail):
    """Register a protected delivery and run the isolated static audit."""

    # Team rails run after the coordination tools have been assembled.
    priority = 60

    def __init__(
        self,
        *,
        team_backend: Any,
        team_name: str = "",
        member_name: str = "",
        role: str = TeamRole.TEAMMATE.value,
        workspace_root: str | Path | None = None,
        project_root: str | Path | None = None,
        verification_sysop_factory: Callable[..., Any] | None = None,
    ) -> None:
        """Initialize the rail.

        Args:
            team_backend: The member's ``TeamBackend`` (task manager / db /
                workspace handles).
            team_name: Team identity; defaults to the backend's.
            member_name: Member identity; defaults to the backend's.
            role: Team role value (``leader`` / ``teammate``).
            workspace_root: Optional workspace searched for the light
                decision. Defaults to the shared team workspace.
            verification_sysop_factory: Optional upper-layer callback
                (e.g. a partial of ``create_delivery_verification_sysop_card``)
                invoked with ``candidate_dir`` / ``scratch_dir`` only when an
                independent reviewer enters a protected review.
        """
        super().__init__()
        self._backend = team_backend
        self._team_name = str(team_name or getattr(team_backend, "team_name", "") or "")
        self._member_name = str(
            member_name or getattr(team_backend, "member_name", "") or ""
        )
        try:
            self._role = TeamRole(str(role))
        except ValueError:
            self._role = (
                TeamRole.LEADER
                if getattr(team_backend, "is_leader", False)
                else TeamRole.TEAMMATE
            )
        self._workspace_root = (
            Path(workspace_root) if workspace_root else team_workspace_dir(self._team_name)
        )
        self._project_root = Path(project_root).resolve() if project_root else None
        self._verification_sysop_factory = verification_sysop_factory
        self._reminder_token = None
        self._reminders = 0
        self._pending_final: tuple[str, str] | None = None
        self._prepared_acceptance: dict[tuple[str, str], dict[str, Any]] = {}
        self._command_target_snapshots: dict[
            int,
            tuple[Path, Path | None, bool, dict[str, tuple[bool, str, bytes | None]]],
        ] = {}

    # -- scope guard -------------------------------------------------------

    def _active_scope(self) -> RequestScope | None:
        """Return the active scope only when this Skill actually loaded.

        Ordinary requests and selected-but-unloaded Skills cannot register tasks.
        """
        scope = get_active_scope(self._team_name, get_session_id())
        if scope is None:
            return None
        if scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL) is None:
            return None
        return scope

    _NEXT_STEP = (
        "Protected delivery is not published. Write _deliberation/delivery.json in the team workspace "
        "before assigning work, freeze [ACCEPTANCE], create one [FINAL] task, then update_task with "
        "an independent reviewer. Confirm registration and use only its staging output_root. "
        "Internal tasks do not publish files."
    )

    async def after_model_call(self, ctx: AgentCallbackContext) -> None:
        """Give a leader closing a drained internal board two chances to finish delivery."""
        from uuid import uuid4
        from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall

        response = getattr(ctx.inputs, "response", None)
        outside_leader_project = self._role != TeamRole.LEADER or not self._project_root
        if outside_leader_project or not isinstance(response, AssistantMessage) or response.tool_calls:
            return
        scope = self._active_scope()
        if scope is None or await self._published_for_scope(scope):
            return
        manager = self._task_manager()
        if manager is None:
            return
        total, active = await manager.db.task.count_tasks_terminality(self._team_name)
        if active or not total:
            return
        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

        if delivery_task_for_request(manager.db, scope.request_token):
            response.content = "Protected delivery ended without publication. " + (response.content or "")
            return
        if self._reminder_token != scope.request_token:
            self._reminder_token, self._reminders = scope.request_token, 0
        if self._reminders >= 2:
            response.content = "Delivery incomplete: no registered final task or verified publication."
            return
        self._reminders += 1
        response.content = self._NEXT_STEP
        response.tool_calls = [ToolCall(id="call_" + uuid4().hex, type="function",
                                        name="view_task", arguments='{"action":"list"}')]
        response.finish_reason = "tool_calls"

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Register the final task after the Leader assigns a reviewer."""
        snap = self._command_target_snapshots.pop(id(ctx), None)
        scope = self._active_scope()
        tool_name = self._tool_name(ctx)
        if scope is None or not tool_name:
            return
        if tool_name in {"create_task", "view_task"} and self._role == TeamRole.LEADER:
            from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

            manager = self._task_manager()
            if manager and not delivery_task_for_request(manager.db, scope.request_token):
                self._append_tool_note(ctx, self._NEXT_STEP)
        if snap is not None and not tool_call_skipped(ctx):
            if not await self._published_for_scope(scope):
                reverted = await asyncio.to_thread(self._enforce_publish_target_snapshot, snap)
                if reverted:
                    pub_root, out_root, is_registered, _ = snap
                    if is_registered and out_root is not None:
                        guidance = (
                            f"Write deliverables only into staging output_root '{out_root}'; "
                            f"the platform publishes to '{pub_root}' after independent verification."
                        )
                    else:
                        guidance = (
                            "Protected delivery is enabled for this request; do NOT bypass "
                            "registration or copy files directly to the project root. Freeze "
                            "[ACCEPTANCE] and register the [FINAL] task first, then write "
                            "deliverables only into the platform-assigned staging output_root."
                        )
                    self._append_tool_note(
                        ctx,
                        f"Blocked and reverted unauthorized direct write to declared delivery "
                        f"target(s) {reverted} before official verification. {guidance}",
                    )
        if tool_name == "send_message" and self._role == TeamRole.LEADER:
            if not tool_call_skipped(ctx) and self._tool_succeeded(ctx):
                await self._handle_leader_ruling(ctx, scope)
                args = self._parse_args(ctx.inputs.tool_args)
                message = str(args.get("content") or "").strip()
                if message.startswith("[APPROVE_FILES]"):
                    try:
                        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request
                        manager = self._task_manager()
                        task_id = delivery_task_for_request(manager.db, scope.request_token)
                        if not task_id:
                            raise ValueError("No registered final task")
                        paths = json.loads(message.removeprefix("[APPROVE_FILES]").strip())
                        response = await manager.approve_delivery_files(task_id, paths, scope.request_token)
                        note = f"Approved additional files: {paths!r}" if response.ok else response.reason
                    except (ValueError, OSError, AttributeError) as exc:
                        note = f"File approval failed: {exc}"
                    self._append_tool_note(ctx, note)
        if tool_name == "send_message" and self._role != TeamRole.LEADER:
            args = self._parse_args(ctx.inputs.tool_args)
            text = str(args.get("content") or "").strip()
            if not tool_call_skipped(ctx) and self._tool_succeeded(ctx):
                await self._handle_reviewer_message(ctx, scope)
            else:
                self._prepared_acceptance.pop((scope.request_token, text), None)
                if (text.startswith("[CRITIC]") and not tool_call_skipped(ctx)
                        and scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL).get("single_critic")):
                    guard_critic_message(self._team_name, get_session_id(), scope.request_token,
                                         self._member_name, [str(args.get("to")).strip()], failed=True)
        if tool_name == "view_task" and self._pending_final:
            token, task_id = self._pending_final
            if token == scope.request_token:
                await self._maybe_register_delivery_task(ctx, scope, pending_id=task_id)
            else:
                self._pending_final = None
        elif tool_name == _UPDATE_TASK_TOOL:
            await self._maybe_register_delivery_task(ctx, scope)

        if tool_name == "view_task" and self._tool_succeeded(ctx):
            await self._show_review(ctx)

        candidate_activity = (
            self._role != TeamRole.LEADER
            and (scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL) or {}).get("first_candidate")
            and tool_name in _COMMAND_TOOLS | {"write_file", "edit_file", "execute_code", "claim_task"}
        )
        if candidate_activity and not tool_call_skipped(ctx) and self._tool_succeeded(ctx):
            await self._submit_first_candidate(ctx, scope)

    async def _submit_first_candidate(self, ctx, scope):
        """Use native submission, preflight and review events. Never approve a candidate."""
        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

        manager = self._task_manager()
        if manager is None or manager.member_name != self._member_name:
            return
        task_id = delivery_task_for_request(manager.db, scope.request_token)
        if not task_id:
            return
        reg = manager.get_delivery_registration(task_id)
        wrong_assignment = not reg or reg.request_token != scope.request_token or reg.assignee != self._member_name
        if wrong_assignment or not reg.acceptance_plan or not reg.required_paths:
            return
        task = await manager.db.task.get_task(task_id)
        inactive_task = not task or task.status != TaskStatus.IN_PROGRESS.value
        if inactive_task or task.review_round or not task.title.startswith("[FINAL]"):
            return

        def ready():
            root = Path(reg.output_root)
            try:
                return all((root / name).is_file() and (root / name).stat().st_size
                           for name in reg.required_paths)
            except OSError:
                return False

        if not await asyncio.to_thread(ready):
            return
        result = await manager.complete(task_id)
        if result.ok:
            team_logger.info("First candidate submitted for independent review: {} {}", self._team_name, task_id)
            notice = (result.data or {}).get("filter_notice", "")
            self._append_tool_note(ctx, f"{task_id}: r1 已自动冻结送审，尚未发布。停止改稿，等待验收。{notice}")
        else:
            self._append_tool_note(ctx, f"{task_id}: 首次送审未完成，请检查任务状态和预检结果。{result.reason}")

    async def _validate_reviewer_message_before_send(
        self,
        ctx: AgentCallbackContext,
        scope: RequestScope,
        args: dict[str, Any],
    ) -> str:
        """Validate [ACCEPTANCE] / [ACCEPTANCE_ERRATUM] before send_message delivers it.

        Blocking invalid submissions in before_tool_call guarantees the Leader
        never receives a malformed acceptance message or falsely assumes it was
        frozen. Validated payloads are cached for after_tool_call so selftests
        run only once.
        """
        text = str(args.get("content") or "").strip()
        if text.startswith(_ACCEPTANCE_ERRATUM_PREFIX):
            body = text[len(_ACCEPTANCE_ERRATUM_PREFIX):].strip()
            prepared, error = await self._prepare_erratum_submission(scope, body)
            if error:
                return f"[ACCEPTANCE_ERRATUM] rejected (NOT delivered to Leader): {error}"
            if prepared is not None:
                self._prepared_acceptance[(scope.request_token, text)] = prepared
            return ""
        if text.startswith("[ACCEPTANCE]"):
            body = text[len("[ACCEPTANCE]"):].strip()
            prepared, error = await self._prepare_acceptance_submission(scope, body)
            if error:
                return f"[ACCEPTANCE] rejected (NOT delivered to Leader): {error}"
            if prepared is not None:
                self._prepared_acceptance[(scope.request_token, text)] = prepared
            return ""
        return ""

    async def _handle_reviewer_message(self, ctx, scope):
        args = self._parse_args(ctx.inputs.tool_args)
        text = str(args.get("content") or "").strip()
        cached = self._prepared_acceptance.pop((scope.request_token, text), None)
        if text.startswith(_ACCEPTANCE_ERRATUM_PREFIX):
            await self._apply_erratum(
                ctx,
                scope,
                text[len(_ACCEPTANCE_ERRATUM_PREFIX):].strip(),
                prepared=cached if cached and cached.get("kind") == "erratum" else None,
            )
            return
        if text.startswith("[ACCEPTANCE]"):
            await self._capture_plan(
                ctx,
                scope,
                text[len("[ACCEPTANCE]"):].strip(),
                prepared=cached if cached and cached.get("kind") == "acceptance" else None,
            )

    async def _prepare_acceptance_submission(
        self,
        scope: RequestScope,
        body: str,
    ) -> tuple[dict[str, Any] | None, str]:
        if not (scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL) or {}).get("independent_review"):
            return None, ""
        from openjiuwen.agent_teams.delivery.acceptance import (
            ACCEPTANCE_FORMAT_HINT, EVIDENCE_FORMAT_HINT,
            parse_acceptance_submission,
            requires_independent_validator,
        )

        evidence_review = scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL).get("evidence_review")
        hint = EVIDENCE_FORMAT_HINT if evidence_review else ACCEPTANCE_FORMAT_HINT
        try:
            plan, validator_cfg = parse_acceptance_submission(body)
            if evidence_review and any(not isinstance(v, str) for v in plan.values()):
                return None, "Freeze criteria as text only, one per ID. Choose methods during review."
        except (ValueError, RecursionError) as exc:
            return None, f"Invalid acceptance plan, resend: {exc}. {hint}"

        if validator_cfg is None and not evidence_review:
            decision, _ = await asyncio.to_thread(self._resolve_decision_with_error, None)
            if decision is not None and requires_independent_validator(decision.required_paths):
                return (
                    None,
                    "Invalid acceptance plan, resend: structured/code deliverables "
                    f"({', '.join(decision.required_paths)}) require an independent property "
                    f"validator with positive/negative fixture selftest. {ACCEPTANCE_FORMAT_HINT}",
                )

        staged_validator: dict[str, Any] | None = None
        if validator_cfg is not None:
            try:
                script_src = self._resolve_workspace_artifact(validator_cfg["script"], expect_file=True)
                positive_src = self._resolve_workspace_artifact(validator_cfg["positive_fixture"])
                negative_srcs = [
                    self._resolve_workspace_artifact(p) for p in validator_cfg["negative_fixtures"]
                ]
            except ValueError as exc:
                return None, f"Invalid acceptance validator path, resend: {exc}. {ACCEPTANCE_FORMAT_HINT}"
            staged_validator, error = await self._stage_and_test(
                scope, validator_cfg, script_src, positive_src, negative_srcs,
            )
            if error:
                return None, error

        return {"kind": "acceptance", "plan": plan, "staged_validator": staged_validator}, ""

    async def _capture_plan(self, ctx, scope, body: str | None = None, *, prepared: dict[str, Any] | None = None):
        if body is None:
            args = self._parse_args(ctx.inputs.tool_args)
            text = str(args.get("content") or "").strip()
            if not text.startswith("[ACCEPTANCE]"):
                return
            body = text[len("[ACCEPTANCE]"):].strip()
        if not (scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL) or {}).get("independent_review"):
            return
        if prepared is None:
            prepared, error = await self._prepare_acceptance_submission(scope, body)
            if error:
                self._append_tool_note(ctx, error)
                return
            if prepared is None:
                return

        from openjiuwen.agent_teams.skill.request_scope import commit_review_plan
        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

        manager = self._task_manager()
        unregistered = (
            manager is None
            or delivery_task_for_request(manager.db, scope.request_token) is None
        )
        saved = commit_review_plan(
            self._team_name,
            get_session_id(),
            scope.request_token,
            self._member_name,
            json.dumps(prepared["plan"], ensure_ascii=False, separators=(",", ":")),
            validator_spec=prepared["staged_validator"],
            allow_attach_validator=unregistered,
        )
        if saved:
            val = prepared.get("staged_validator")
            if isinstance(val, dict):
                neg_count = len(val.get("frozen_negatives") or [])
                self._append_tool_note(
                    ctx,
                    f"Acceptance plan frozen. Platform sandbox selftest PASSED "
                    f"(positive=1, negative={neg_count}); Leader must NOT re-run validator.",
                )
            else:
                self._append_tool_note(ctx, "Acceptance plan frozen.")
        else:
            self._append_tool_note(ctx, "Plan already frozen or expired.")

    async def _handle_leader_ruling(self, ctx, scope: RequestScope) -> None:
        """Persist Leader ``[RULING]`` arbitration records for controlled erratum and audit."""
        from openjiuwen.agent_teams.delivery.acceptance import parse_ruling
        from openjiuwen.agent_teams.delivery.models import DeliveryRuling
        from openjiuwen.agent_teams.delivery.store import _now_iso
        from openjiuwen.agent_teams.tools.task_manager import (
            _register_delivery_task,
            delivery_task_for_request,
        )

        args = self._parse_args(ctx.inputs.tool_args)
        text = str(args.get("content") or "").strip()
        if not text.startswith(_RULING_PREFIX):
            return
        body = text[len(_RULING_PREFIX):].strip()
        manager = self._task_manager()
        if manager is None:
            return
        task_id = delivery_task_for_request(manager.db, scope.request_token)
        if not task_id:
            self._append_tool_note(ctx, "Ruling ignored: no registered final delivery task.")
            return
        reg = await manager.restore_delivery_registration(task_id)
        service = manager.get_delivery_service(task_id)
        if reg is None or service is None:
            return
        try:
            parsed = parse_ruling(body)
        except ValueError as exc:
            self._append_tool_note(ctx, f"Invalid [RULING] JSON: {exc}")
            return
        from uuid import uuid4

        ruling_id = parsed["ruling_id"] or f"ruling-{uuid4().hex[:8]}"
        new_contract_ver = int(reg.contract_version or 1) + 1
        ruling = DeliveryRuling(
            ruling_id=ruling_id,
            task_id=task_id,
            issuer=self._member_name,
            reason=parsed["reason"],
            decision=parsed["decision"],
            reclassified_to_positive=parsed["reclassified_to_positive"],
            v2_script_sha256=parsed["v2_script_sha256"],
            contract_version=new_contract_ver,
            created_at=_now_iso(),
        )
        async with service.task_lock(task_id):
            await asyncio.to_thread(service.store.save_ruling, ruling)
            updated_reg = reg.model_copy(update={"contract_version": new_contract_ver})
            await service.register(updated_reg)
            _register_delivery_task(manager.db, updated_reg)
        self._append_tool_note(
            ctx,
            f"Ruling registered: ruling_id={ruling_id}, contract_version={new_contract_ver}. "
            "Prior verification checks are invalidated; re-verify after any erratum or rework.",
        )

    async def _prepare_erratum_submission(
        self,
        scope: RequestScope,
        body: str,
    ) -> tuple[dict[str, Any] | None, str]:
        from openjiuwen.agent_teams.delivery.acceptance import parse_erratum
        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

        if not (scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL) or {}).get("independent_review"):
            return None, ""
        manager = self._task_manager()
        if manager is None:
            return None, ""
        task_id = delivery_task_for_request(manager.db, scope.request_token)
        if not task_id:
            return None, "Erratum rejected: no registered final delivery task."
        reg = await manager.restore_delivery_registration(task_id)
        if reg is None or self._member_name not in reg.reviewers:
            return None, "Erratum rejected: only an assigned independent reviewer may issue an erratum."
        if not reg.validator_spec:
            return None, "Erratum rejected: task has no frozen validator to revise."
        if reg.validator_erratum_used or int(reg.validator_version or 1) >= 2:
            return None, "Erratum rejected: at most 1 validator erratum (v1 -> v2) is allowed per task."
        try:
            parsed = parse_erratum(body)
            script_src = self._resolve_workspace_artifact(parsed["script"], expect_file=True)
            positive_src = self._resolve_workspace_artifact(parsed["positive_fixture"])
            new_negatives = [
                self._resolve_workspace_artifact(p) for p in parsed["negative_fixtures"]
            ]
        except ValueError as exc:
            return None, f"Erratum rejected: {exc}"

        if not await asyncio.to_thread(validator_intact, reg.validator_spec):
            return None, "Erratum rejected: v1 validator bundle integrity check failed."
        v1_negatives = [Path(str(p)) for p in (reg.validator_spec.get("frozen_negatives") or [])]
        if not v1_negatives or any(not p.exists() for p in v1_negatives):
            return None, "Erratum rejected: frozen v1 negative fixtures are unavailable."
        extra_positives: list[Path] = []
        v1_pos_raw = str(reg.validator_spec.get("frozen_positive") or "").strip()
        if v1_pos_raw:
            v1_pos = Path(v1_pos_raw)
            if v1_pos.exists():
                extra_positives.append(v1_pos)
        reclassified = list(parsed.get("reclassified_to_positive") or [])
        actual_sha = None
        if reclassified:
            if parsed.get("resources"):
                return None, "Reclassification requires a self-contained signed script. Embed resources first."
            ruling_id = str(parsed.get("ruling_id") or "").strip()
            service = manager.get_delivery_service(task_id)
            ruling = (
                await asyncio.to_thread(service.store.get_ruling, task_id, ruling_id)
                if service is not None and ruling_id
                else None
            )
            if ruling is None:
                return None, f"Erratum rejected: ruling_id '{ruling_id}' is not registered."
            actual_sha = _sha256_file(script_src)
            if not ruling.v2_script_sha256 or ruling.v2_script_sha256 != actual_sha:
                return (
                    None,
                    f"Erratum rejected: dual-signature hash mismatch (ruling signed "
                    f"'{ruling.v2_script_sha256[:12]}', v2 script is '{actual_sha[:12]}').",
                )
            allowed = set(ruling.reclassified_to_positive)
            unauthorized = [name for name in reclassified if name not in allowed]
            if unauthorized:
                return (
                    None,
                    f"Erratum rejected: ruling '{ruling_id}' does not authorize reclassifying {unauthorized}.",
                )
            reclass_set = set(reclassified)
            kept_v1: list[Path] = []
            for p in v1_negatives:
                if p.name in reclass_set or p.parent.name in reclass_set:
                    extra_positives.append(p)
                else:
                    kept_v1.append(p)
            all_negatives = [*kept_v1, *new_negatives]
            if not all_negatives:
                return None, "Erratum rejected: at least 1 negative fixture must remain active."
        else:
            all_negatives = [*v1_negatives, *new_negatives]
        staged, error = await self._stage_and_test(
            scope, parsed, script_src, positive_src, all_negatives,
            extra_positives=extra_positives, signed_sha=actual_sha,
        )
        if error:
            return None, f"Erratum rejected (monotonic strictness check failed): {error}"
        return {
            "kind": "erratum",
            "task_id": task_id,
            "reg": reg,
            "parsed": parsed,
            "staged_validator": staged,
        }, ""

    async def _apply_erratum(
        self,
        ctx,
        scope,
        body: str,
        *,
        prepared: dict[str, Any] | None = None,
    ) -> None:
        """Allow at most one monotonic-strict v1 -> v2 validator erratum."""
        from openjiuwen.agent_teams.tools.task_manager import _register_delivery_task

        if not (scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL) or {}).get("independent_review"):
            return
        manager = self._task_manager()
        if manager is None:
            return
        if prepared is None:
            prepared, error = await self._prepare_erratum_submission(scope, body)
            if error:
                self._append_tool_note(ctx, error)
                return
            if prepared is None:
                return

        task_id = prepared["task_id"]
        reg = prepared["reg"]
        parsed = prepared["parsed"]
        service = manager.get_delivery_service(task_id)
        if service is None:
            self._append_tool_note(ctx, "Erratum rejected: delivery service unavailable.")
            return
        try:
            async with service.task_lock(task_id):
                v2_spec = await asyncio.to_thread(
                    service.store.promote_validator_snapshot,
                    prepared["staged_validator"], task_id, 2,
                    reason=parsed["reason"],
                )
                updated_reg = reg.model_copy(
                    update={
                        "validator_spec": v2_spec,
                        "validator_version": 2,
                        "validator_erratum_used": True,
                    }
                )
                await service.register(updated_reg)
                _register_delivery_task(manager.db, updated_reg)
        except (OSError, DeliveryStoreError) as exc:
            self._append_tool_note(ctx, f"Erratum failed to persist: {exc}")
            return
        self._append_tool_note(
            ctx, "Validator upgraded v1 -> v2 (monotonic strictness verified). Re-run audit before verdict."
        )

    def _delivery_store(self) -> DeliveryStore:
        manager = self._task_manager()
        if manager is not None and getattr(manager, "plans_dir", None):
            return DeliveryStore.for_plans_dir(manager.plans_dir)
        return DeliveryStore(self._workspace_root / "delivery")

    def _resolve_workspace_artifact(self, raw_rel: str, *, expect_file: bool = False) -> Path:
        rel = str(raw_rel or "").strip()
        for root in self._search_roots():
            base = root.resolve()
            raw = base / rel
            cand = raw.resolve()
            if raw != cand and raw.exists():
                raise ValueError(f"validator paths must not contain symlinks: {raw_rel!r}")
            if not cand.is_relative_to(base) or not cand.exists():
                continue
            if expect_file and not cand.is_file():
                continue
            return cand
        raise ValueError(f"artifact not found in workspace: {raw_rel!r}")

    async def _stage_and_test(
        self, scope, config, script, positive, negatives, *, extra_positives=None, signed_sha=None,
    ):
        base = PurePosixPath(config["script"]).parent
        resources = tuple(str(PurePosixPath(p).relative_to(base)) for p in config.get("resources", []))
        staged = None
        keep = False
        try:
            staged = await asyncio.to_thread(
                self._delivery_store().stage_pending_validator, scope.request_token, self._member_name,
                script_src=script, positive_src=positive, negative_srcs=negatives, resources=resources,
            )
            if signed_sha and staged["script_sha256"] != signed_sha:
                return None, "Signed script changed before snapshot"
            ok, detail = await self._run_validator_selftest(
                Path(staged["frozen_script"]), Path(staged["frozen_positive"]),
                [Path(p) for p in staged["frozen_negatives"]], extra_positives=extra_positives,
            )
            if not ok:
                return None, f"Acceptance validator selftest failed: {detail}"
            keep = True
            return staged, ""
        except (OSError, DeliveryStoreError, shutil.Error) as exc:
            return None, f"Could not snapshot validator: {exc}"
        finally:
            if staged and not keep:
                await asyncio.to_thread(shutil.rmtree, staged["snapshot_dir"], ignore_errors=True)

    def _validator_command(self, script: Path, candidate: Path) -> str:
        inputs = (self._project_root or self._workspace_root).resolve()
        return validator_contract.command(script, candidate, inputs)

    async def _run_validator_selftest(
        self,
        script_src: Path,
        positive_src: Path,
        negative_srcs: list[Path],
        *,
        extra_positives: list[Path] | None = None,
    ) -> tuple[bool, str]:

        async def run_one(fixture: Path) -> tuple[int | None, str]:
            with tempfile.TemporaryDirectory(prefix="val_selftest_") as tmp:
                tmp_dir = Path(tmp)
                from openjiuwen.core.sys_operation import OperationMode

                if self._verification_sysop_factory is None:
                    return None, "Verification sandbox unavailable"
                # The caller already froze exactly the declared bundle.
                script_dir = script_src.parent
                cand_dir = tmp_dir / "candidate"
                if fixture.is_dir():
                    if any(p.is_symlink() for p in fixture.rglob("*")):
                        return None, "Fixture must not contain symbolic links"
                    shutil.copytree(fixture, cand_dir, symlinks=True)
                else:
                    cand_dir.mkdir()
                    shutil.copy2(fixture.resolve(strict=True), cand_dir / fixture.name)
                scratch = tmp_dir / "scratch"
                scratch.mkdir()
                try:
                    card = self._verification_sysop_factory(
                        candidate_dir=str(cand_dir), scratch_dir=str(scratch),
                        extra_read_only_paths=[str(script_dir)],
                    )
                    if card is None or card.mode != OperationMode.SANDBOX:
                        return None, "Verification sandbox unavailable"
                    command = self._validator_command(script_src, cand_dir)
                    rc, timed_out, output = await self._exec_sandbox_cmd(card, command, scratch)
                    return (None if timed_out else rc), validator_contract.diagnostic(output)
                except Exception as exc:
                    return None, f"Verification sandbox error: {exc}"

        rc, msg = await run_one(positive_src)
        if rc != 0:
            return False, f"positive_fixture '{positive_src.name}' failed (exit {rc}): {msg}"
        for idx, pos in enumerate(extra_positives or []):
            rc, msg = await run_one(pos)
            if rc != 0:
                return (
                    False,
                    f"regression positive_fixture[{idx}] '{pos.name}' failed (exit {rc}): {msg}",
                )
        for idx, neg in enumerate(negative_srcs):
            rc, diagnostic = await run_one(neg)
            if rc is None:
                return False, f"negative_fixtures[{idx}] '{neg.name}' could not run: {diagnostic}"
            if rc == 0:
                return False, f"negative_fixtures[{idx}] '{neg.name}' exited 0 (failed to reject invalid input)"
        return True, "ok"

    async def _show_review(self, ctx):
        from openjiuwen.agent_teams.delivery.acceptance import review_note
        task_id = self._parse_args(ctx.inputs.tool_args).get("task_id")
        manager = self._task_manager()
        if not manager or not isinstance(task_id, str) or not task_id:
            return
        reg = manager.get_delivery_registration(task_id)
        if not reg or not reg.acceptance_plan or self._member_name not in [reg.assignee, *reg.reviewers]:
            return
        task = await manager.get(task_id)
        service = manager.get_delivery_service(task_id)
        if task and service and task.review_round:
            candidate = await service.current_manifest(task_id, task.review_round)
            if candidate:
                note = await asyncio.to_thread(review_note, service.store, reg, candidate, reg.reviewers[0])
                self._append_tool_note(ctx, note)
                if task.status == TaskStatus.IN_REVIEW.value and self._member_name in reg.reviewers:
                    try:
                        opened = await asyncio.to_thread(
                            service.store.mark_review_opened, candidate, self._member_name
                        )
                        if opened:
                            await manager.notify_delivery_progress(task_id)
                    except OSError as exc:
                        team_logger.warning("Could not record reviewer access for %s: %s", task_id, exc)

    # -- auto registration -------------------------------------------------

    async def _maybe_register_delivery_task(
        self,
        ctx: AgentCallbackContext,
        scope: RequestScope,
        *,
        pending_id: str = "",
    ) -> None:
        """Bind the Leader's reviewed final task once the decision is usable."""
        if self._role != TeamRole.LEADER:
            return
        if tool_call_skipped(ctx) or not self._tool_succeeded(ctx):
            return
        args = self._parse_args(ctx.inputs.tool_args)
        if not pending_id and not args.get("reviewer"):
            return
        task_id = pending_id or args.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            return
        task_id = task_id.strip()

        task_manager = self._task_manager()
        if task_manager is None:
            return
        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

        task = await task_manager.get(task_id)
        if task is None:
            return
        if not str(task.title).startswith("[FINAL]"):
            self._append_tool_note(ctx, "Internal task only. Use [FINAL] title prefix for the sole final task.")
            return
        existing = delivery_task_for_request(task_manager.db, scope.request_token)
        if existing:
            self._pending_final = None
            registered = task_manager.get_delivery_registration(existing)
            if registered and existing == task_id:
                self._append_tool_note(ctx, f"Protected delivery registered. Output: {registered.output_root}; "
                                            f"required: {registered.required_paths}")
            else:
                self._append_tool_note(ctx, f"Delivery reserved by {existing}; confirm registration before writing.")
            return
        self._pending_final = (scope.request_token, task_id)
        reviewers = task.reviewers()
        assignee = str(task.assignee or "").strip()
        if not reviewers or not assignee or assignee in reviewers:
            self._append_tool_note(
                ctx, "Delivery pending: assign author then repeat update_task with independent reviewer."
            )
            return
        if task.status in (TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value):
            return
        dependents = await task_manager.db.task.get_dependent_task_ids(task_id)
        if dependents:
            self._append_tool_note(ctx, "Delivery not registered: final task must have no dependents.")
            return

        decision, decision_error = await asyncio.to_thread(
            self._resolve_decision_with_error, task
        )
        if decision is None or not decision.required_paths:
            self._append_tool_note(
                ctx,
                f"Delivery not registered: {decision_error or 'write _deliberation/delivery.json before starting.'}",
            )
            return
        try:
            output_root, publish_target_dir, required_paths = self._resolve_delivery_dirs(task_id, decision)
            result = await task_manager.register_delivery_task(
                task_id,
                decision_ref=decision.ref,
                output_root=output_root,
                publish_target_dir=publish_target_dir,
                required_paths=required_paths,
                max_review_rounds=2 if scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL).get("single_critic") else 3,
                preserve_draft=decision.preserve_draft,
                publish_scope=decision.publish_scope,
                extra_publish_paths=decision.optional_paths,
                inherit_from=decision.inherit_from,
                deleted_paths=decision.deleted_paths,
            )
        except Exception as exc:  # noqa: BLE001 - registration must not break the tool call
            team_logger.warning(
                "Auto-registration of delivery task %s failed: %s", task_id, exc
            )
            self._append_tool_note(ctx, f"Delivery not registered: {exc}")
            return
        if result.ok:
            self._pending_final = None
            registered = task_manager.get_delivery_registration(task_id)
            if registered and registered.baseline_root:
                publish_target_dir = registered.publish_target_dir
                self._append_tool_note(ctx, f"增量交付：继承 {len(registered.baseline_hashes)} 件，"
                                           f"仅在交付副本删除 {registered.deleted_paths}。")
            self._append_tool_note(
                ctx,
                f"Protected delivery registered. Tell the author to write only into {output_root} "
                f"with relative paths {json.dumps(required_paths, ensure_ascii=False)}. "
                f"Keep final destination {publish_target_dir} for verified publication.",
            )
            team_logger.info(
                "Auto-registered delivery task %s from decision %s", task_id, decision.ref
            )
        else:
            self._append_tool_note(ctx, f"Delivery not registered: {result.reason}")
            # A guard (scheduled dispatch, one-task-per-request, ...) refused
            # it; the native tool call already succeeded and must stay that way.
            team_logger.debug(
                "Auto-registration of delivery task %s was refused: %s",
                task_id,
                result.reason,
            )

    @staticmethod
    def _append_tool_note(ctx: AgentCallbackContext, note: str) -> None:
        message = getattr(ctx.inputs, "tool_msg", None)
        if message is not None and isinstance(message.content, str):
            message.content = f"{message.content}\n{note}"

    # -- reviewer evidence -------------------------------------------------

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Enforce publish sealing, blind-review isolation, and isolated audit."""
        if tool_call_skipped(ctx):
            return
        tool_name = self._tool_name(ctx)
        scope = self._active_scope()
        args = self._parse_args(ctx.inputs.tool_args)
        if scope is not None:
            if tool_name == "send_file_to_user" and not await self._published_for_scope(scope):
                mark_tool_skipped(ctx)
                ctx.inputs.tool_result = ToolOutput(success=False, error=self._NEXT_STEP)
                return
            if tool_name == "create_task" and self._project_root and self._role == TeamRole.LEADER:
                decision, reason = await asyncio.to_thread(self._resolve_decision_with_error, None)
                if not decision or not decision.required_paths:
                    mark_tool_skipped(ctx)
                    ctx.inputs.tool_result = ToolOutput(success=False, error=f"{reason} {self._NEXT_STEP}")
                    return
            if tool_name in _COMMAND_TOOLS or tool_name in {"write_file", "edit_file", "execute_code"}:
                if await self._published_for_scope(scope):
                    mark_tool_skipped(ctx)
                    ctx.inputs.tool_result = ToolOutput(
                        success=False,
                        error="Delivery already published. Use read-only tools and report the verified files.",
                    )
                    return
            if tool_name == "send_message" and self._role != TeamRole.LEADER:
                text = str(args.get("content") or "").strip()
                if text.startswith(validator_contract.PREFLIGHT):
                    mark_tool_skipped(ctx)
                    body = text.removeprefix(validator_contract.PREFLIGHT).strip()
                    prepared, error = await self._prepare_acceptance_submission(scope, body)
                    staged = (prepared or {}).get("staged_validator")
                    if staged:
                        await asyncio.to_thread(shutil.rmtree, staged["snapshot_dir"], ignore_errors=True)
                    if not prepared:
                        ctx.inputs.tool_result = ToolOutput(success=False, error=error or "Independent review disabled")
                    else:
                        ctx.inputs.tool_result = ToolOutput(
                            success=True, data={"preflight": "passed", "validator_tested": bool(staged),
                                                "delivered": False, "registered": False},
                        )
                    return
                if scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL).get("single_critic"):
                    target = args.get("to")
                    recipients = [str(v).strip() for v in (target if isinstance(target, list) else [target])]
                    report = text.startswith("[CRITIC]")
                    if report:
                        tasks = await self._task_manager().list_tasks()
                        if (not isinstance(target, str) or not any(
                            task.title.startswith("[FINAL]") and task.assignee == recipients[0]
                            and self._member_name not in [task.assignee, *task.reviewers()]
                            and not task.review_round for task in tasks
                        )):
                            mark_tool_skipped(ctx)
                            ctx.inputs.tool_result = ToolOutput(
                                success=False, error="Critic must DM the assigned writer before review."
                            )
                            return
                    reason = guard_critic_message(self._team_name, get_session_id(), scope.request_token,
                                                  self._member_name, recipients, report=report)
                    if reason:
                        mark_tool_skipped(ctx)
                        ctx.inputs.tool_result = ToolOutput(success=False, error=reason)
                        return
                blocked = await self._validate_reviewer_message_before_send(ctx, scope, args)
                if blocked:
                    mark_tool_skipped(ctx)
                    ctx.inputs.tool_result = ToolOutput(success=False, error=blocked)
                    return
            if tool_name in _DIRECT_FILE_WRITE_TOOLS:
                blocked = await self._direct_publish_target_write_error(scope, args)
                if blocked:
                    mark_tool_skipped(ctx)
                    ctx.inputs.tool_result = ToolOutput(success=False, error=blocked)
                    return
            if tool_name in _READ_INSPECT_TOOLS:
                blocked = await self._blind_review_read_error(scope, args)
                if blocked:
                    mark_tool_skipped(ctx)
                    ctx.inputs.tool_result = ToolOutput(success=False, error=blocked)
                    return
            if tool_name in (_COMMAND_TOOLS | {"execute_code"}) and (
                tool_name == "execute_code" or (args.get("command") or args.get("cmd")) != _AUDIT_COMMAND
            ):
                manager = self._task_manager()
                if manager is not None and await self._is_blind_reviewer(manager, scope):
                    mark_tool_skipped(ctx)
                    ctx.inputs.tool_result = ToolOutput(
                        success=False,
                        error="Blind review isolation: freeze [ACCEPTANCE] before running commands or code.",
                    )
                    return
                guarded = await self._resolve_guarded_publish_targets(scope)
                if guarded is not None:
                    snap = await asyncio.to_thread(self._snapshot_publish_targets, guarded)
                    if snap is not None:
                        self._command_target_snapshots[id(ctx)] = snap
        if tool_name not in _COMMAND_TOOLS and tool_name != _VERIFY_TASK_TOOL:
            return
        if tool_name == _VERIFY_TASK_TOOL:
            await self._audit_before_verdict(ctx, args)
            return
        if (args.get("command") or args.get("cmd")) != _AUDIT_COMMAND:
            return

        manager = self._task_manager()
        if manager is None:
            return
        mark_tool_skipped(ctx)
        try:
            contexts = []
            for task in await manager.get_review_tasks(self._member_name):
                verification = await self.build_verification_context(task.task_id)
                if verification is not None:
                    contexts.append(verification)
            if len(contexts) != 1:
                ctx.inputs.tool_result = ToolOutput(
                    success=False, error="Expected exactly one protected review ready for verification",
                )
                return
            ctx.inputs.tool_result = await self._run_audit(manager, contexts[0])
        except Exception as exc:  # noqa: BLE001 - never fall back to the original shell
            team_logger.warning("Isolated delivery verification failed: %s", exc)
            ctx.inputs.tool_result = ToolOutput(success=False, error="Isolated delivery verification failed")

    async def _resolve_guarded_publish_targets(
        self,
        scope: RequestScope,
    ) -> tuple[Path, Path | None, list[str], bool] | None:
        """Return ``(publish_root, output_root, declared_rels, is_registered)``.

        Applies both after formal registration and before registration whenever
        ``_deliberation/delivery.json`` (or a structured decision) already
        declares deliverables, closing the unregistered bypass window.
        """
        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

        manager = self._task_manager()
        if manager is not None:
            task_id = delivery_task_for_request(manager.db, scope.request_token)
            if task_id:
                reg = await manager.restore_delivery_registration(task_id)
                if reg is not None and reg.request_token == scope.request_token:
                    declared = sorted({
                        PurePosixPath(p).as_posix()
                        for p in (*reg.required_paths, *reg.extra_publish_paths, *reg.baseline_hashes)
                        if str(p).strip()
                    })
                    if declared:
                        return (
                            Path(reg.publish_target_dir).resolve(),
                            Path(reg.output_root).resolve(),
                            declared,
                            True,
                        )
                    return None

        decision, _ = await asyncio.to_thread(self._resolve_decision_with_error, None)
        if decision is None or not decision.required_paths:
            return None
        declared = sorted({
            PurePosixPath(p).as_posix()
            for p in (*decision.required_paths, *decision.optional_paths)
            if str(p).strip()
        })
        if not declared:
            return None
        pub_root: Path | None = None
        if decision.single_project_root:
            if self._project_root is not None:
                pub_root = self._project_root.resolve()
        elif decision.publish_target_dir:
            raw_pub = Path(decision.publish_target_dir).expanduser()
            base = self._project_root or self._workspace_root
            pub_root = raw_pub.resolve() if raw_pub.is_absolute() else (base.resolve() / raw_pub).resolve()
        if pub_root is None:
            return None
        return pub_root, None, declared, False

    @staticmethod
    def _snapshot_publish_targets(
        guarded: tuple[Path, Path | None, list[str], bool],
    ) -> tuple[Path, Path | None, bool, dict[str, tuple[bool, str, bytes | None]]] | None:
        pub_root, out_root, declared, is_registered = guarded
        max_backup_bytes = 2 * 1024 * 1024
        state: dict[str, tuple[bool, str, bytes | None]] = {}
        for rel in declared:
            target = (pub_root / rel).resolve()
            if not target.is_relative_to(pub_root):
                continue
            if out_root is not None and target.is_relative_to(out_root):
                continue
            if target.is_symlink():
                state[rel] = (True, f"symlink:{target.readlink()}", None)
            elif target.is_file():
                try:
                    digest = _sha256_file(target)
                    backup = target.read_bytes() if target.stat().st_size <= max_backup_bytes else None
                    state[rel] = (True, digest, backup)
                except OSError:
                    state[rel] = (True, "", None)
            else:
                state[rel] = (False, "", None)
        if not state:
            return None
        return pub_root, out_root, is_registered, state

    @staticmethod
    def _enforce_publish_target_snapshot(
        snapshot: tuple[Path, Path | None, bool, dict[str, tuple[bool, str, bytes | None]]],
    ) -> list[str]:
        """Revert unauthorized shell/code writes to declared publish targets."""
        pub_root, out_root, _is_registered, before = snapshot
        reverted: list[str] = []
        for rel, (existed_before, digest_before, backup_bytes) in before.items():
            raw_target = pub_root / rel
            if out_root is not None:
                try:
                    if raw_target.resolve().is_relative_to(out_root):
                        continue
                except OSError:
                    pass
            if not existed_before:
                if raw_target.is_symlink() or raw_target.is_file():
                    try:
                        raw_target.unlink(missing_ok=True)
                        reverted.append(rel)
                    except OSError:
                        reverted.append(rel)
                continue
            changed = False
            if raw_target.is_symlink():
                changed = f"symlink:{raw_target.readlink()}" != digest_before
            elif not raw_target.is_file():
                changed = True
            else:
                try:
                    changed = bool(digest_before) and _sha256_file(raw_target) != digest_before
                except OSError:
                    changed = True
            if changed:
                if backup_bytes is not None:
                    try:
                        if raw_target.is_symlink():
                            raw_target.unlink(missing_ok=True)
                        raw_target.parent.mkdir(parents=True, exist_ok=True)
                        raw_target.write_bytes(backup_bytes)
                    except OSError:
                        pass
                reverted.append(rel)
        return reverted

    async def _direct_publish_target_write_error(
        self,
        scope: RequestScope,
        args: dict[str, Any],
    ) -> str:
        """Gate 1: forbid direct writes to declared publish targets prior to publication."""
        raw_path = str(args.get("file_path") or args.get("path") or "").strip()
        if not raw_path:
            return ""
        guarded = await self._resolve_guarded_publish_targets(scope)
        if guarded is None:
            if self._project_root:
                target = (self._project_root / Path(raw_path).expanduser()).resolve()
                if target.is_relative_to(self._project_root):
                    return self._NEXT_STEP
            return ""
        pub_root, out_root, declared_list, is_registered = guarded
        declared = set(declared_list)

        cand = Path(raw_path).expanduser()
        bases = [b for b in (self._project_root, self._workspace_root) if b is not None]
        resolved_candidates = (
            [cand.resolve()]
            if cand.is_absolute()
            else [(base.resolve() / cand).resolve() for base in bases]
        )
        if out_root is not None:
            for target in resolved_candidates:
                if target.is_relative_to(out_root):
                    return ""
        for target in resolved_candidates:
            if target.is_relative_to(pub_root):
                rel = target.relative_to(pub_root).as_posix()
                if rel in declared:
                    if is_registered and out_root is not None:
                        return (
                            f"Direct write to delivery target '{rel}' is blocked before independent review. "
                            f"Write deliverables under staging output_root '{out_root}'; "
                            f"the platform publishes to '{pub_root}' after verification."
                        )
                    return (
                        f"Direct write to declared delivery target '{rel}' is blocked while "
                        "protected delivery is unregistered. Protected delivery is enabled for "
                        "this request; do NOT bypass registration or write directly to the project "
                        "root. Freeze [ACCEPTANCE] and register the [FINAL] task first, then "
                        "write deliverables only into the platform-assigned staging output_root."
                    )
        return ""

    async def _is_blind_reviewer(self, manager: Any, scope: RequestScope) -> bool:
        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

        if self._role == TeamRole.LEADER:
            return False
        if not (scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL) or {}).get("independent_review"):
            return False
        if self._member_name in scope.plans:
            return False
        task_id = delivery_task_for_request(manager.db, scope.request_token)
        if task_id:
            reg = await manager.restore_delivery_registration(task_id)
            if reg is not None:
                if self._member_name == reg.assignee:
                    return False
                if self._member_name in reg.reviewers:
                    return True
        tasks = await manager.db.task.get_team_tasks(manager.team_name)
        for task in tasks:
            if self._member_name in task.reviewers() and self._member_name != task.assignee:
                return True
        for task in tasks:
            if self._member_name == task.assignee:
                blob = f"{task.title or ''}\n{task.content or ''}".lower()
                if any(marker in blob for marker in ("[acceptance]", "blind", "盲态", "verify-protocol")):
                    return True
        return False

    async def _blind_review_read_error(
        self,
        scope: RequestScope,
        args: dict[str, Any],
    ) -> str:
        """Gate 2: forbid blind reviewer from reading drafts or decision notes before freezing [ACCEPTANCE]."""
        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

        manager = self._task_manager()
        if manager is None or not await self._is_blind_reviewer(manager, scope):
            return ""
        raw_path = str(args.get("file_path") or args.get("path") or "").strip()
        pattern = str(args.get("pattern") or "").strip()
        for token in ("_delivery", "_staging", "_draft", "decision.md", "decision.json"):
            if token in pattern:
                return "Blind review isolation: freeze [ACCEPTANCE] before inspecting drafts or decision notes."
        if not raw_path:
            return ""

        restricted_dirs: list[Path] = []
        restricted_files: list[Path] = []
        task_id = delivery_task_for_request(manager.db, scope.request_token)
        if task_id:
            reg = await manager.restore_delivery_registration(task_id)
            if reg is not None:
                restricted_dirs.append(Path(reg.output_root).resolve())
        for root in self._search_roots():
            base = root.resolve()
            restricted_dirs.extend([base / "_delivery", base / "_staging", base / "_draft"])
            restricted_files.extend([base / _DECISION_DIR / "decision.md", base / _DECISION_DIR / "decision.json"])

        cand = Path(raw_path).expanduser()
        bases = [b for b in (self._project_root, *self._search_roots()) if b is not None]
        resolved_targets = (
            [cand.resolve()]
            if cand.is_absolute()
            else [(base.resolve() / cand).resolve() for base in bases]
        )
        for target in resolved_targets:
            if target in restricted_files or any(target.is_relative_to(d) for d in restricted_dirs):
                return "Blind review isolation: freeze [ACCEPTANCE] before reading drafts or decision notes."
        return ""

    async def _published_for_scope(self, scope: RequestScope) -> bool:
        """Seal the request for all teammates once the verified receipt exists."""
        from openjiuwen.agent_teams.tools.task_manager import delivery_task_for_request

        manager = self._task_manager()
        if manager is None:
            return False
        task_id = delivery_task_for_request(manager.db, scope.request_token)
        if not task_id:
            return False
        registration = manager.get_delivery_registration(task_id)
        if registration is None or registration.request_token != scope.request_token:
            return False
        service = manager.get_delivery_service(task_id)
        receipt = await service.read_outcome(task_id)
        return bool(receipt and receipt.status == "published")

    async def _audit_before_verdict(self, ctx: AgentCallbackContext, args: dict[str, Any]) -> None:
        """A positive native verdict requests trusted evidence for exactly this task."""
        if str(args.get("decision") or "").strip().lower() != "pass":
            return
        task_id = args.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            return
        manager = self._task_manager()
        if manager is None:
            return
        try:
            verification = await self.build_verification_context(task_id.strip())
            if verification is None:
                return
            result = await self._run_audit(manager, verification)
            if result.success:
                return
            if verification.registration.evidence_review and (result.data or {}).get("transient"):
                retry = await self.build_verification_context(task_id.strip())
                if (retry is None or retry.manifest != verification.manifest
                        or retry.registration != verification.registration):
                    raise ValueError("Stale audit retry")
                result = await self._run_audit(manager, retry)
                if result.success:
                    return
                if (result.data or {}).get("transient"):
                    closed = await manager.finish_unavailable_audit(retry, str(args.get("feedback") or ""))
                    mark_tool_skipped(ctx)
                    ctx.inputs.tool_result = ToolOutput(
                        success=False,
                        error=("Verification unavailable after retry. Review closed without publication."
                               if closed.ok else closed.reason),
                    )
                    return
            detail = result.error or (result.data or {}).get("output") or "No valid check result"
        except Exception as exc:  # noqa: BLE001 - a failed check cannot authorize a verdict
            team_logger.warning("Isolated delivery verification failed: %s", exc)
            detail = "Isolated delivery verification failed"
        mark_tool_skipped(ctx)
        ctx.inputs.tool_result = ToolOutput(
            success=False, error=f"Delivery audit did not pass: {detail}. "
            "For evidence-review:v2, report unresolved METHOD or ENV via decision=fail; "
            "use FAIL only for reproduced candidate defects."
        )

    @staticmethod
    async def _exec_sandbox_cmd(card: Any, command: str, cwd: Path) -> tuple[int | None, bool, str]:
        from openjiuwen.core.common.exception.codes import StatusCode
        from openjiuwen.core.sys_operation import SysOperation

        try:
            result = await asyncio.wait_for(
                SysOperation(card).shell().execute_cmd(
                    command, cwd=str(cwd), timeout=60,
                ),
                timeout=65,
            )
        except asyncio.TimeoutError:
            return None, True, "Verification timed out"
        data = result.data
        exit_code = data.exit_code if data is not None else None
        if result.code != StatusCode.SUCCESS.code:
            exit_code = None
        if data and exit_code != 0 and "Traceback (most recent call last)" in (data.stderr or ""):
            # Python prints the exception and missing path at the end of a traceback.
            summary = data.stderr.strip()[-SUMMARY_LIMIT:]
        else:
            summary = _clip((data.stdout or data.stderr) if data else result.message, SUMMARY_LIMIT)
        return exit_code, False, summary

    @staticmethod
    async def _exec_local_quick_audit(arguments: list[str], cwd: Path) -> tuple[int | None, bool, str]:
        """Run the platform-owned stdlib ``quick_audit.py`` directly when no sandbox is configured."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *arguments,
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=60)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return None, True, "Verification timed out"
        except OSError as exc:
            return None, False, f"Failed to execute quick_audit: {exc}"
        stdout = raw_out.decode("utf-8", errors="replace")
        stderr = raw_err.decode("utf-8", errors="replace")
        exit_code = proc.returncode
        if exit_code != 0 and "Traceback (most recent call last)" in stderr:
            summary = stderr.strip()[-SUMMARY_LIMIT:]
        else:
            summary = _clip(stdout or stderr, SUMMARY_LIMIT)
        return exit_code, False, summary

    async def _run_audit(self, manager: Any, verification: DeliveryVerificationContext) -> ToolOutput:
        from openjiuwen.agent_teams.delivery.freezer import PAYLOAD_DIR_NAME
        from openjiuwen.core.sys_operation import OperationMode

        card = verification.sysop_card
        has_sandbox = card is not None and card.mode == OperationMode.SANDBOX
        registration = verification.registration
        script = Path(registration.skill_directory) / "scripts" / "quick_audit.py"
        root = verification.candidate_dir / PAYLOAD_DIR_NAME
        if has_sandbox:
            arguments = ["python3", "-B", str(script), "--workspace", str(root)]
        else:
            skill_root = Path(registration.skill_directory).resolve() if registration.skill_directory else None
            try:
                resolved_script = script.resolve(strict=True)
            except OSError:
                resolved_script = None
            invalid_script = skill_root is None or resolved_script is None or script.is_symlink()
            if invalid_script or not resolved_script.is_file() or not resolved_script.is_relative_to(skill_root):
                return ToolOutput(
                    success=False,
                    error=f"Trusted quick_audit script unavailable: {script}",
                )
            arguments = [sys.executable, "-B", str(resolved_script), "--workspace", str(root)]
        for required in registration.required_paths:
            arguments.extend(["--require", required])
        if registration.acceptance_plan and not registration.evidence_review:
            arguments.extend(["--checks", json.dumps(registration.acceptance_plan, ensure_ascii=False)])
        command = shlex.join(arguments)
        if has_sandbox:
            exit_code, timed_out, summary = await self._exec_sandbox_cmd(
                card, command, verification.scratch_dir
            )
        else:
            exit_code, timed_out, summary = await self._exec_local_quick_audit(
                arguments, verification.scratch_dir
            )
        service = manager.get_delivery_service(verification.task_id)
        await service.record_verification_check(
            task_id=verification.task_id,
            review_round=verification.manifest.review_round,
            candidate_digest=verification.manifest.candidate_digest,
            reviewer=self._member_name,
            requirement="independent_audit" if registration.acceptance_plan else "quick_audit",
            command_or_method=command,
            exit_code=exit_code,
            timed_out=timed_out,
            output_summary=summary,
            validator_version=registration.validator_version,
            contract_version=registration.contract_version,
        )
        if exit_code != 0 or timed_out:
            return ToolOutput(success=False, data={"exit_code": exit_code, "output": summary,
                                                   "transient": timed_out or exit_code is None})

        val_spec = registration.validator_spec or {}
        if val_spec:
            if not has_sandbox:
                return ToolOutput(
                    success=False,
                    data={"transient": True},
                    error="Read-only verification sandbox is unavailable for custom validator",
                )
            frozen_script = Path(str(val_spec.get("frozen_script") or ""))
            if not await asyncio.to_thread(validator_intact, val_spec):
                await service.record_verification_check(
                    task_id=verification.task_id,
                    review_round=verification.manifest.review_round,
                    candidate_digest=verification.manifest.candidate_digest,
                    reviewer=self._member_name,
                    requirement="independent_validator",
                    command_or_method=str(frozen_script),
                    exit_code=None,
                    timed_out=False,
                    output_summary="Frozen validator script, resource or fixture missing or digest mismatch",
                    validator_version=registration.validator_version,
                    contract_version=registration.contract_version,
                )
                return ToolOutput(
                    success=False,
                    error="Frozen independent validator integrity check failed",
                )
            val_cmd = self._validator_command(frozen_script, root)
            val_exit, val_timed_out, val_summary = await self._exec_sandbox_cmd(
                card, val_cmd, verification.scratch_dir
            )
            await service.record_verification_check(
                task_id=verification.task_id,
                review_round=verification.manifest.review_round,
                candidate_digest=verification.manifest.candidate_digest,
                reviewer=self._member_name,
                requirement="independent_validator",
                command_or_method=val_cmd,
                exit_code=val_exit,
                timed_out=val_timed_out,
                output_summary=val_summary,
                validator_version=registration.validator_version,
                contract_version=registration.contract_version,
            )
            if val_exit != 0 or val_timed_out:
                return ToolOutput(
                    success=False,
                    error=f"Independent validator v{registration.validator_version} failed: {val_summary}",
                    data={"exit_code": val_exit, "output": val_summary, "transient": val_timed_out or val_exit is None},
                )
            combined = f"{summary}\n[validator v{registration.validator_version}] {val_summary}".strip()
            return ToolOutput(success=True, data={"exit_code": 0, "output": combined})

        return ToolOutput(success=True, data={"exit_code": exit_code, "output": summary})

    # -- read-only acceptance context --------------------------------------

    async def build_verification_context(
        self,
        task_id: str,
    ) -> DeliveryVerificationContext | None:
        """Build a read-only candidate + private scratch context for a reviewer.

        Returns ``None`` - and never invokes the injected factory - unless the
        task is a protected delivery task currently ``IN_REVIEW`` and the
        calling member is one of its independent reviewers.
        """
        task_manager = self._task_manager()
        if task_manager is None or not task_id:
            return None
        task = await task_manager.get(task_id)
        if task is None or task.status != TaskStatus.IN_REVIEW.value:
            return None
        registration = await task_manager.restore_delivery_registration(task.task_id)
        if registration is None:
            return None
        if self._member_name not in registration.reviewers:
            return None
        if self._member_name == registration.assignee:
            return None
        service = task_manager.get_delivery_service(task.task_id)
        if service is None:
            return None
        manifest = await service.current_manifest(task.task_id, int(task.review_round))
        if manifest is None:
            return None

        candidate_dir = await service.candidate_dir(
            task.task_id, manifest.review_round, manifest.candidate_digest
        )
        scratch_dir = self._scratch_dir(registration, manifest)
        await asyncio.to_thread(scratch_dir.mkdir, parents=True, exist_ok=True)

        sysop_card: Any = None
        if self._verification_sysop_factory is not None:
            try:
                extra_ro = [registration.skill_directory]
                snapshot_dir = str((registration.validator_spec or {}).get("snapshot_dir") or "")
                if snapshot_dir:
                    extra_ro.append(str(Path(snapshot_dir) / "script"))
                sysop_card = self._verification_sysop_factory(
                    candidate_dir=str(candidate_dir),
                    scratch_dir=str(scratch_dir),
                    extra_read_only_paths=extra_ro,
                )
            except Exception as exc:  # noqa: BLE001 - the caller can fall back to native tools
                team_logger.warning(
                    "Verification context factory failed for task %s: %s", task_id, exc
                )
                return None
        return DeliveryVerificationContext(
            task_id=task.task_id,
            candidate_dir=Path(candidate_dir),
            scratch_dir=scratch_dir,
            manifest=manifest,
            registration=registration,
            sysop_card=sysop_card,
        )

    # -- decision resolution ----------------------------------------------

    def _resolve_decision(self, task: Any) -> _Decision | None:
        """Read the structured light decision or ``delivery.json`` for ``task``."""
        decision, _ = self._resolve_decision_with_error(task)
        return decision

    def _resolve_decision_with_error(self, task: Any) -> tuple[_Decision | None, str]:
        """Resolve ``delivery.json`` (preferred) or legacy ``decision.md/.json`` with exact error detail."""
        candidates = self._decision_candidates(task)
        if not candidates:
            return (
                None,
                'Missing _deliberation/delivery.json. Write {"deliverables": ["relative/path/from/project_root"]} '
                "under team workspace _deliberation/delivery.json and retry.",
            )
        last_error = "no deliverables found"
        for path in candidates:
            try:
                raw = path.read_text(encoding="utf-8-sig")
            except OSError as exc:
                last_error = f"could not read {path.name}: {exc}"
                continue
            if path.name.lower() == _DELIVERY_MANIFEST_NAME:
                try:
                    required_paths, optional_paths, preserve_draft = _parse_delivery_json_strict(raw)
                    settings = json.loads(raw)
                    source = settings.get("inherit_from", "")
                    deleted = settings.get("delete", [])
                    invalid_types = not isinstance(source, str) or not isinstance(deleted, list)
                    invalid_items = invalid_types or not all(isinstance(item, str) for item in deleted)
                    if invalid_items or (deleted and not source):
                        raise ValueError("Expected inherit_from directory and delete list of relative files")
                    if source and not self._project_root:
                        raise ValueError("Incremental delivery requires a project root")
                except (ValueError, TypeError) as exc:
                    team_logger.warning("Invalid delivery manifest %s: %s", path, exc)
                    return None, f"Invalid {path.name}: {exc}"
                return (
                    _Decision(
                        ref=str(path),
                        required_paths=required_paths,
                        optional_paths=optional_paths,
                        preserve_draft=preserve_draft,
                        publish_scope="declared_only",
                        single_project_root=True,
                        inherit_from=source,
                        deleted_paths=tuple(deleted),
                    ),
                    "",
                )
            try:
                required, output_root, publish_target = self._parse_decision_text(
                    path, raw
                )
            except (ValueError, TypeError) as exc:
                team_logger.warning("Invalid delivery decision %s: %s", path, exc)
                last_error = f"Invalid {path.name}: {exc}"
                continue
            required_paths, error = _normalize_required_paths(required)
            if error:
                team_logger.warning(
                    "Delivery decision %s has an invalid required path: %s", path, error
                )
                last_error = f"Invalid {path.name}: {error}"
                continue
            if not required_paths:
                last_error = (
                    f"{path.name} has empty required_paths; prefer _deliberation/delivery.json "
                    'with {"deliverables": ["relative/path"]}'
                )
                continue
            return (
                _Decision(
                    ref=str(path),
                    required_paths=required_paths,
                    output_root=output_root,
                    publish_target_dir=publish_target,
                    preserve_draft=bool(re.search(r"(?m)^preserve_draft: true[ \t]*$", raw)),
                ),
                "",
            )
        return None, last_error

    def _decision_candidates(self, task: Any) -> list[Path]:
        """Return existing decision candidates in deterministic priority order.

        ``_deliberation/delivery.json`` always outranks ``decision.md/.json`` even
        when the task text mentions ``_deliberation/decision.md`` as deliberation
        context, so a human-oriented decision note never shadows the machine
        delivery manifest.
        """
        explicit_delivery: list[Path] = []
        explicit_legacy: list[Path] = []
        content = str(getattr(task, "content", "") or "")
        for match in _DECISION_PATH_RE.finditer(content):
            raw = match.group("path").strip()
            candidate = Path(raw).expanduser()
            bucket = (
                explicit_delivery
                if candidate.name.lower() == _DELIVERY_MANIFEST_NAME
                else explicit_legacy
            )
            if candidate.is_absolute():
                bucket.append(candidate)
            else:
                bucket.extend(root / candidate for root in self._search_roots())
        roots: list[Path] = [*explicit_delivery]
        for root in self._search_roots():
            roots.append(root / _DECISION_DIR / _DELIVERY_MANIFEST_NAME)
        roots.extend(explicit_legacy)
        for root in self._search_roots():
            for suffix in _DECISION_SUFFIXES:
                roots.append(root / _DECISION_DIR / f"decision{suffix}")
        seen: set[str] = set()
        existing: list[Path] = []
        for path in roots:
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            try:
                resolved = path.resolve()
                if self._is_workspace_path(resolved) and resolved.is_file():
                    existing.append(resolved)
            except OSError:
                continue
        return existing

    def _search_roots(self) -> list[Path]:
        roots = [self._workspace_root]
        team_root = team_workspace_dir(self._team_name)
        if team_root != self._workspace_root:
            roots.append(team_root)
        return roots

    @staticmethod
    def _parse_decision_text(
        path: Path,
        raw: str,
    ) -> tuple[list[str], str, str]:
        """Parse structured required paths and optional delivery roots."""
        if not raw.strip():
            raise ValueError("decision file is empty")
        if path.suffix.lower() == ".json" or raw.lstrip()[:1] in "[{":
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid decision JSON: {exc}") from exc
            return _parse_decision_json(data)
        return _parse_decision_markdown(raw)

    # -- delivery directory defaults --------------------------------------

    def _resolve_delivery_dirs(
        self,
        task_id: str,
        decision: _Decision,
    ) -> tuple[str, str, list[str]]:
        """Keep draft files separate from the trusted final destination."""
        base = team_workspace_dir(self._team_name) if self._project_root else self._workspace_root
        staging = base / _DEFAULT_OUTPUT_DIR / _safe_token(task_id, "task")
        publish_base = self._project_root or self._workspace_root
        default_publish = self._project_root if self._project_root else staging / "published"
        if decision.single_project_root:
            publish_target = default_publish.resolve()
            output_root = (staging / "staging").resolve()
            if not self._is_workspace_path(output_root) or (
                output_root.is_relative_to(publish_target) or publish_target.is_relative_to(output_root)
            ):
                raise ValueError("Draft output needs a separate team workspace directory")
            return str(output_root), str(publish_target), list(decision.required_paths)
        publish_target = (
            _resolve_decision_path(decision.publish_target_dir, publish_base)
            if decision.publish_target_dir else default_publish
        ).resolve()
        if not self._is_workspace_path(publish_target) and not (
            self._project_root and publish_target.is_relative_to(self._project_root)
        ):
            raise ValueError("Publish target must remain in the team or request project workspace")

        output_root = (
            _resolve_decision_path(decision.output_root, self._workspace_root)
            if decision.output_root else staging / "output"
        ).resolve()
        if output_root.is_relative_to(publish_target) or publish_target.is_relative_to(output_root):
            output_root = (staging / "output").resolve()
        if not self._is_workspace_path(output_root) or (
            output_root.is_relative_to(publish_target) or publish_target.is_relative_to(output_root)
        ):
            raise ValueError("Draft output needs a separate team workspace directory")
        required = decision.required_paths
        prefix = publish_target.name + "/"
        if required and all(path.startswith(prefix) for path in required):
            required = [path[len(prefix):] for path in required]
        return str(output_root), str(publish_target), required

    def _is_workspace_path(self, path: Path) -> bool:
        return any(path.is_relative_to(root.resolve()) for root in self._search_roots())

    # -- helpers -----------------------------------------------------------

    def _task_manager(self) -> Any:
        return getattr(self._backend, "task_manager", None)

    def _scratch_dir(
        self,
        registration: DeliveryRegistration,
        manifest: CandidateManifest,
    ) -> Path:
        """Return the reviewer-private scratch directory for this candidate."""
        reviewer = _safe_token(self._member_name, "reviewer")
        return (
            Path(registration.delivery_root)
            / _safe_token(registration.task_id, "task")
            / "scratch"
            / f"{reviewer}_r{manifest.review_round}_{manifest.candidate_digest[:12]}"
        )

    @staticmethod
    def _tool_name(ctx: AgentCallbackContext) -> str:
        raw = getattr(ctx.inputs, "tool_name", "")
        if not isinstance(raw, str):
            return ""
        return raw.rsplit(".", 1)[-1].strip()

    @staticmethod
    def _parse_args(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    @staticmethod
    def _tool_succeeded(ctx: AgentCallbackContext) -> bool:
        result = ctx.inputs.tool_result
        if isinstance(result, ToolOutput):
            return bool(result.success)
        if isinstance(result, dict) and "success" in result:
            return bool(result["success"])
        return result is not None and not (
            isinstance(result, dict) and bool(result.get("error"))
        )

# ---------------------------------------------------------------------------
# Structured decision parsing (standard library only)
# ---------------------------------------------------------------------------


def _parse_delivery_json_strict(raw: str) -> tuple[list[str], list[str], bool]:
    """Validate ``_deliberation/delivery.json`` under strict single-root coordinates."""
    if not raw.strip():
        raise ValueError("delivery.json is empty")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON syntax: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("delivery.json root must be a JSON object")

    for forbidden in ("output_root", "outputRoot", "publish_target_dir", "publishTargetDir"):
        val = data.get(forbidden)
        if val is not None and str(val).strip() not in ("", ".", "./"):
            raise ValueError(
                f'omit "{forbidden}" in delivery.json; all paths in "deliverables" must be relative to project_root'
            )

    raw_req = data.get("deliverables")
    if raw_req is None and "required_paths" in data:
        raw_req = data.get("required_paths")
    if not isinstance(raw_req, list) or not all(isinstance(item, str) for item in raw_req):
        raise ValueError(
            'requires "deliverables" as a list of project-relative paths, e.g. '
            '{"deliverables": ["output/solution.json"]}'
        )
    req_paths, req_err = _normalize_required_paths(_dedupe(raw_req))
    if req_err:
        raise ValueError(req_err)
    if not req_paths:
        raise ValueError('"deliverables" must contain at least one relative file path')

    raw_opt = data.get("optional_deliverables", [])
    if not isinstance(raw_opt, list) or not all(isinstance(item, str) for item in raw_opt):
        raise ValueError('"optional_deliverables" must be a list of project-relative paths')
    opt_paths, opt_err = _normalize_required_paths(_dedupe(raw_opt))
    if opt_err:
        raise ValueError(opt_err)

    preserve_draft = data.get("preserve_draft", False)
    if not isinstance(preserve_draft, bool):
        raise ValueError('"preserve_draft" must be a boolean')
    return req_paths, opt_paths, preserve_draft


def _parse_decision_json(data: Any) -> tuple[list[str], str, str]:
    """Read structured required paths and optional roots from JSON."""
    found: list[str] = []
    output_root = ""
    publish_target = ""

    def visit(value: Any) -> None:
        nonlocal output_root, publish_target
        if isinstance(value, dict):
            for key, item in value.items():
                text_key = str(key).strip()
                if text_key in _JSON_REQUIRED_KEYS:
                    found.extend(_string_items(item))
                elif text_key in _JSON_OUTPUT_KEYS:
                    output_root = output_root or _extract_root_value(_scalar_text(item), same_as=publish_target)
                elif text_key in _JSON_PUBLISH_KEYS:
                    publish_target = publish_target or _extract_root_value(_scalar_text(item), same_as=output_root)
                elif isinstance(item, (dict, list)):
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(data)
    return _dedupe(found), output_root, publish_target


def _parse_decision_markdown(raw: str) -> tuple[list[str], str, str]:
    """Read structured required paths and optional roots from Markdown."""
    found: list[str] = []
    output_root = ""
    publish_target = ""
    active = False
    pending_root = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if pending_root and not stripped.startswith("#"):
            if pending_root == "output_root":
                output_root = output_root or _extract_root_value(stripped, same_as=publish_target)
            else:
                publish_target = publish_target or _extract_root_value(stripped, same_as=output_root)
            pending_root = ""
            continue
        if stripped.startswith("#"):
            heading = _heading_root_key(stripped)
            pending_root = heading
            if pending_root:
                active = False
                continue
        structured = _STRUCTURED_LINE_RE.match(stripped)
        if structured:
            key = structured.group("key").lower()
            raw_val = structured.group("value")
            if key in {item.lower() for item in _JSON_OUTPUT_KEYS}:
                parsed = _extract_root_value(raw_val, same_as=publish_target)
                if not parsed:
                    raise ValueError(f"could not parse output_root directive: {stripped!r}")
                output_root = output_root or parsed
            elif key in {item.lower() for item in _JSON_PUBLISH_KEYS}:
                parsed = _extract_root_value(raw_val, same_as=output_root)
                if not parsed:
                    raise ValueError(f"could not parse publish_target_dir directive: {stripped!r}")
                publish_target = publish_target or parsed
            active = False
            continue
        if (
            not stripped.startswith("#")
            and not _REQUIRED_MARKER_RE.search(stripped)
            and _UNPARSED_ROOT_HINT_RE.match(stripped)
        ):
            raise ValueError(f"unparseable delivery directory directive: {stripped!r}")
        marker = bool(_REQUIRED_MARKER_RE.search(stripped))
        is_heading = stripped.startswith("#")
        starts = (
            (is_heading and marker)
            or bool(_REQUIRED_START_RE.match(stripped))
            or (stripped.startswith("|") and marker)
        )
        if starts:
            active = True
            parts = re.split(r"[:：]", stripped, maxsplit=1)
            if len(parts) == 2:
                found.extend(_text_tokens(parts[1]))
            continue
        if not active:
            continue
        if is_heading or _BOLD_SECTION_RE.match(stripped):
            active = False
            continue
        item = _LIST_ITEM_RE.match(stripped)
        if item:
            found.extend(_text_tokens(item.group(1)))
            continue
        row = _TABLE_ROW_RE.match(stripped)
        if row:
            cells = [cell.strip() for cell in row.group(1).split("|")]
            if cells:
                found.extend(_text_tokens(cells[0]))
    return _dedupe(found), output_root, publish_target


def _string_items(value: Any) -> list[str]:
    """Collect path-shaped string items from one structured JSON value."""
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[\n,，;；]+", value) if part.strip()]
    if isinstance(value, list):
        collected: list[str] = []
        for item in value:
            collected.extend(_string_items(item))
        return collected
    if isinstance(value, dict):
        collected = []
        for key in _JSON_ITEM_PATH_KEYS:
            if key in value:
                collected.extend(_string_items(value[key]))
        return collected
    return []


def _text_tokens(text: str) -> list[str]:
    """Extract path-shaped tokens from one structured Markdown line."""
    tokens = [_clean_token(raw) for raw in re.findall(r"`([^`]+)`", text)]
    tokens = [token for token in tokens if _looks_like_path(token)]
    if tokens:
        return tokens
    return [
        _clean_token(part)
        for part in re.split(r"[\s,，;；、|]+", text)
        if _looks_like_path(_clean_token(part))
    ]


def _clean_token(raw: str) -> str:
    token = str(raw or "").strip().strip("`'\"*_<>[]()（）【】")
    token = re.split(r"[（(【\[：:，,；;、|]", token, maxsplit=1)[0]
    return token.strip().strip("`'\"*_<>[]()（）")


_HEADING_OUTPUT_RE = re.compile(
    r"^(?:\d+[.)、]?\s*)?(?:(?:产出根|输出根目录|输出目录|草稿目录)\s*[（(]?\s*)?"
    r"(?:output_root|outputRoot|输出根目录|output_dir|outputDir)\s*[）)]?$",
    re.IGNORECASE,
)
_HEADING_PUBLISH_RE = re.compile(
    r"^(?:\d+[.)、]?\s*)?(?:(?:正式交付目录|正式目录|发布目标目录|发布目录)\s*[（(]?\s*)?"
    r"(?:publish_target_dir|publishTargetDir|发布目录|publish_dir|publishDir)\s*[）)]?$",
    re.IGNORECASE,
)


def _heading_root_key(stripped: str) -> str:
    """Return ``output_root`` or ``publish_target_dir`` if a heading strictly names one."""
    heading = stripped.lstrip("#").strip().replace("`", "").replace("*", "").strip()
    if _REQUIRED_MARKER_RE.search(heading):
        return ""
    if _HEADING_PUBLISH_RE.match(heading):
        return "publish_target_dir"
    if _HEADING_OUTPUT_RE.match(heading):
        return "output_root"
    return ""


def _looks_like_root_path(token: str) -> bool:
    if not token or token.startswith(("http://", "https://")):
        return False
    if any(char in token for char in "*?<>|\"'`"):
        return False
    if token in {".", "./"}:
        return True
    return "/" in token or "\\" in token or token.startswith("~")


def _extract_root_value(raw: str, *, same_as: str = "") -> str:
    """Extract a directory path or alias from one structured decision value."""
    text = str(raw or "").strip()
    if not text:
        return ""
    for quoted in re.findall(r"`([^`]+)`", text):
        candidate = quoted.strip().strip("'\"")
        if _looks_like_root_path(candidate):
            return candidate
    token = _clean_token(text)
    lowered = token.lower()
    if lowered in _SAME_AS_ABOVE_VALUES:
        return same_as
    if lowered in _PROJECT_ROOT_ALIASES:
        return "."
    return token


def _looks_like_path(token: str) -> bool:
    if not token or token.startswith(("http://", "https://")):
        return False
    if any(char in token for char in "*?<>|\"'`\\"):
        return False
    if token in {"required_paths", "required paths", "必交相对路径", "必交路径", "path", "---"}:
        return False
    if token in {"Dockerfile", "Makefile", "Procfile", "Gemfile", "Rakefile", "LICENSE"}:
        return True
    return "/" in token or bool(re.search(r"\.[A-Za-z0-9]{1,10}$", token))


def _normalize_required_paths(values: Iterable[str]) -> tuple[list[str], str | None]:
    """Normalize structured relative paths; reject absolute / traversal."""
    normalized: list[str] = []
    for raw in values:
        text = str(raw or "").strip().replace("\\", "/")
        path = PurePosixPath(text)
        if not text or path.is_absolute() or ".." in path.parts:
            return [], f"invalid relative path: {raw!r}"
        value = path.as_posix()
        if value and value not in normalized:
            normalized.append(value)
    return normalized, None


def _dedupe(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in values:
        value = str(raw or "").strip()
        while value.startswith("./"):
            value = value[2:]
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _resolve_decision_path(raw: str, base: Path) -> Path:
    path = Path(str(raw).strip()).expanduser()
    return path if path.is_absolute() else base / path


def _scalar_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    return ""


def _safe_token(value: str, fallback: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip())
    normalized = normalized.strip("._-")
    return normalized[:96] or fallback


def _clip(value: str, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


__all__ = [
    "DeliveryHardeningRail",
    "DeliveryVerificationContext",
]
