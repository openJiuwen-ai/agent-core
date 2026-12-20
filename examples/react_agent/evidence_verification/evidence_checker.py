# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Host-side numeric evidence verification against individual tool calls.

Implements a lightweight, zero-external-dependency ``AgentRail`` and offline
verifier for ``ReActAgent`` workflows where the same tool may be invoked
multiple times within one run (including parallel out-of-order completions).

Key guarantees:
- Successful tool observations are captured per invocation ID in host-controlled
  run state (isolated across runs via ``ContextVar``).
- Failed or blocked tool calls are never recorded as valid evidence sources.
- Each structured claim cites one invocation ID and optional verbatim quote;
  numeric matching is restricted to that quote (or that single observation).
- Integers stay exact; decimals may round higher-precision values under an
  explicit ``ROUND_HALF_UP`` policy; sign and percent units must match.
- Unsupported claims return compact status codes (``unknown_source``,
  ``quote_mismatch``, ``missing_numbers``) and set ``needs_review=True``
  without echoing raw tool observations.
"""

from __future__ import annotations

import contextvars
import json
import re
from dataclasses import asdict, dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentRail,
    ToolCallInputs,
)

_NUMBER_RE = re.compile(r"[+\-\u2212]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?[%\uff05]?")


def _parse_number(token: str) -> Tuple[Decimal, bool]:
    """Parse a numeric token into ``(Decimal_value, is_percent)``."""
    normalized = token.replace(",", "").replace("\u2212", "-")
    is_percent = normalized.endswith(("%", "\uff05"))
    return Decimal(normalized.rstrip("%\uff05")), is_percent


def _matches_observation(
    token: str,
    observation_values: Iterable[Tuple[Decimal, bool]],
    *,
    allow_decimal_rounding: bool = True,
) -> bool:
    """Return True if *token* is supported by *observation_values*."""
    try:
        target, is_percent = _parse_number(token)
    except InvalidOperation:
        return False

    for value, obs_percent in observation_values:
        if obs_percent != is_percent:
            continue
        if target.is_signed() != value.is_signed():
            continue
        if value == target:
            return True
        # Keep integer counts exact; only decimal claims may shorten precision.
        if allow_decimal_rounding and "." in token and target.as_tuple().exponent < 0:
            try:
                if value.quantize(target, rounding=ROUND_HALF_UP) == target:
                    return True
            except InvalidOperation:
                continue
    return False


def find_missing_numbers(
    fact: str,
    observation: str,
    *,
    allowed: Sequence[str] = (),
    allow_decimal_rounding: bool = True,
) -> List[str]:
    """Return numeric tokens in *fact* unsupported by *observation*, in order."""
    allowed_set = set(allowed)
    claim_tokens = [tok for tok in _NUMBER_RE.findall(fact) if tok not in allowed_set]
    if not claim_tokens:
        return []

    observed_values: List[Tuple[Decimal, bool]] = []
    for tok in _NUMBER_RE.findall(observation):
        try:
            observed_values.append(_parse_number(tok))
        except InvalidOperation:
            continue

    return [
        tok
        for tok in claim_tokens
        if not _matches_observation(
            tok,
            observed_values,
            allow_decimal_rounding=allow_decimal_rounding,
        )
    ]


def _serialize_observation(value: Any) -> str:
    """Convert a successful tool result into a non-empty deterministic string."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class EvidenceClaim:
    """A single structured claim citing one tool invocation."""

    source_id: str
    fact: str
    quote: Optional[str] = None


@dataclass(frozen=True)
class ClaimCheckResult:
    """Compact verification outcome for one claim (never embeds raw observations)."""

    index: int
    source_id: str
    status: str  # "ok" | "unknown_source" | "quote_mismatch" | "missing_numbers"
    missing: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to a compact JSON-friendly dictionary."""
        data: Dict[str, Any] = {
            "index": self.index,
            "source_id": self.source_id,
            "status": self.status,
        }
        if self.missing:
            data["missing"] = list(self.missing)
        return data


@dataclass(frozen=True)
class EvidenceVerificationReport:
    """Summary returned to the host/reviewer after checking all claims."""

    needs_review: bool
    checks: Tuple[ClaimCheckResult, ...]

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to a JSON-friendly dictionary without raw observations."""
        return {
            "needs_review": self.needs_review,
            "checks": [item.to_dict() for item in self.checks],
        }


def verify_evidence_claims(
    observations: Mapping[str, str],
    claims: Sequence[Union[EvidenceClaim, Mapping[str, Any]]],
    *,
    allowed: Sequence[str] = (),
    allow_decimal_rounding: bool = True,
) -> EvidenceVerificationReport:
    """Verify *claims* against a host-owned map of ``{source_id: observation}``.

    Each claim is checked strictly against the single observation identified by
    ``source_id``. When ``quote`` is provided, it must appear verbatim in that
    observation and numeric matching is restricted to the quote itself.
    """
    if not isinstance(observations, Mapping):
        raise ValueError("observations must be a mapping of source_id to text")
    if not claims:
        raise ValueError("claims must be a non-empty sequence")

    results: List[ClaimCheckResult] = []
    for index, raw_claim in enumerate(claims):
        if isinstance(raw_claim, EvidenceClaim):
            source_id = raw_claim.source_id
            fact = raw_claim.fact
            quote = raw_claim.quote
        elif isinstance(raw_claim, Mapping):
            source_id = raw_claim.get("source_id") or raw_claim.get("tool") or ""
            fact = raw_claim.get("fact") or ""
            quote = raw_claim.get("quote")
        else:
            raise ValueError(f"claims[{index}] must be an EvidenceClaim or mapping")

        if not _is_nonempty_str(source_id) or not _is_nonempty_str(fact):
            raise ValueError(f"claims[{index}] requires non-empty source_id and fact")
        if quote is not None and not _is_nonempty_str(quote):
            raise ValueError(f"claims[{index}].quote must be non-empty when provided")

        if source_id not in observations:
            results.append(ClaimCheckResult(index=index, source_id=source_id, status="unknown_source"))
            continue

        obs_text = observations[source_id]
        if quote is not None and quote not in obs_text:
            results.append(ClaimCheckResult(index=index, source_id=source_id, status="quote_mismatch"))
            continue

        missing = find_missing_numbers(
            fact,
            quote if quote is not None else obs_text,
            allowed=allowed,
            allow_decimal_rounding=allow_decimal_rounding,
        )
        if missing:
            results.append(
                ClaimCheckResult(
                    index=index,
                    source_id=source_id,
                    status="missing_numbers",
                    missing=tuple(missing),
                )
            )
        else:
            results.append(ClaimCheckResult(index=index, source_id=source_id, status="ok"))

    needs_review = any(item.status != "ok" for item in results)
    return EvidenceVerificationReport(needs_review=needs_review, checks=tuple(results))


@dataclass
class _RunLedger:
    """Per-invocation host ledger isolated across concurrent/sequential runs."""

    observations: Dict[str, str] = field(default_factory=dict)
    per_tool_seq: Dict[str, int] = field(default_factory=dict)
    active_frames: Dict[Tuple[Any, ...], Dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolEvidenceRailConfig:
    """Configuration for :class:`ToolEvidenceRail`."""

    reset_on_invoke: bool = True
    allow_decimal_rounding: bool = True
    extra_key: str = "evidence_ledger"
    priority: int = 85

    def to_dict(self) -> Dict[str, Any]:
        """Serialize configuration to a plain dict."""
        return asdict(self)


class ToolEvidenceRail(AgentRail):
    """AgentRail that captures per-call tool observations for host verification.

    Correlates each successful tool execution with its unique invocation ID
    (preferring ``tool_call.id`` so parallel out-of-order completions remain
    accurately keyed, falling back to ``<tool_name>:<seq>``). Failed or
    blocked calls are excluded from the ledger.
    """

    priority: int = 85

    def __init__(self, config: Optional[ToolEvidenceRailConfig] = None) -> None:
        super().__init__()
        self.config = config or ToolEvidenceRailConfig()
        self.priority = int(self.config.priority)
        self._default_ledger = _RunLedger()
        self._last_ledger = self._default_ledger
        self._ledger_var: contextvars.ContextVar[Optional[_RunLedger]] = contextvars.ContextVar(
            f"tool_evidence_ledger_{id(self)}",
            default=None,
        )

    def _current_ledger(self) -> _RunLedger:
        ledger = self._ledger_var.get()
        return ledger if ledger is not None else self._default_ledger

    @staticmethod
    def _extract_call_id(ctx: AgentCallbackContext) -> Optional[str]:
        inputs = ctx.inputs
        tool_call = getattr(inputs, "tool_call", None)
        call_id = None
        if isinstance(tool_call, Mapping):
            call_id = tool_call.get("id")
        elif tool_call is not None:
            call_id = getattr(tool_call, "id", None)
        if _is_nonempty_str(call_id):
            return str(call_id).strip()
        return None

    def _frame_key(self, ctx: AgentCallbackContext) -> Tuple[Any, ...]:
        call_id = self._extract_call_id(ctx)
        if call_id is not None:
            return ("tool_call_id", call_id, id(ctx))
        return ("ctx_inputs", id(ctx), id(ctx.inputs))

    def _publish_metadata(self, ctx: AgentCallbackContext, ledger: _RunLedger) -> None:
        """Publish only recorded IDs (never raw observation text) to ``ctx.extra``."""
        if isinstance(ctx.extra, dict):
            ctx.extra[self.config.extra_key] = {
                "recorded_source_ids": list(ledger.observations.keys()),
                "recorded_count": len(ledger.observations),
            }

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Start a fresh run-scoped observation ledger."""
        ledger = _RunLedger() if self.config.reset_on_invoke else self._default_ledger
        self._ledger_var.set(ledger)
        self._last_ledger = ledger
        self._publish_metadata(ctx, ledger)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Register an in-flight tool invocation frame before execution."""
        ledger = self._current_ledger()
        self._last_ledger = ledger
        tool_name = str(getattr(ctx.inputs, "tool_name", "") or "tool")
        explicit_id = self._extract_call_id(ctx)
        if explicit_id is None:
            seq = ledger.per_tool_seq.get(tool_name, 0) + 1
            ledger.per_tool_seq[tool_name] = seq
            source_id = f"{tool_name}:{seq}"
        else:
            source_id = explicit_id
        ledger.active_frames[self._frame_key(ctx)] = {
            "source_id": source_id,
            "tool_name": tool_name,
        }

    async def on_tool_exception(self, ctx: AgentCallbackContext) -> None:
        """Discard the in-flight frame so failed tool calls cannot be cited."""
        ledger = self._current_ledger()
        ledger.active_frames.pop(self._frame_key(ctx), None)
        self._publish_metadata(ctx, ledger)

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Record the completed tool observation under its exact invocation ID."""
        ledger = self._current_ledger()
        frame = ledger.active_frames.pop(self._frame_key(ctx), None)
        if frame is None:
            # Call was blocked before execution or already dropped on exception.
            return
        if not isinstance(ctx.inputs, ToolCallInputs):
            raw_result = getattr(ctx.inputs, "tool_result", None)
        else:
            raw_result = ctx.inputs.tool_result
        text = _serialize_observation(raw_result)
        if text.strip():
            ledger.observations[frame["source_id"]] = text
        self._publish_metadata(ctx, ledger)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        """Finalize run metadata and release any orphaned frames."""
        ledger = self._current_ledger()
        ledger.active_frames.clear()
        self._last_ledger = ledger
        self._publish_metadata(ctx, ledger)
        self._ledger_var.set(None)

    def recorded_source_ids(self) -> Tuple[str, ...]:
        """Return invocation IDs captured in the current or most recent run."""
        ledger = self._ledger_var.get() or self._last_ledger
        return tuple(ledger.observations.keys())

    def verify_claims(
        self,
        claims: Sequence[Union[EvidenceClaim, Mapping[str, Any]]],
        *,
        allowed: Sequence[str] = (),
    ) -> EvidenceVerificationReport:
        """Verify structured claims against the current/latest run's ledger."""
        ledger = self._ledger_var.get() or self._last_ledger
        return verify_evidence_claims(
            ledger.observations,
            claims,
            allowed=allowed,
            allow_decimal_rounding=self.config.allow_decimal_rounding,
        )
