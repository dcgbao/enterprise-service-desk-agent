"""Sanitized per-case telemetry, cost estimation, and trace export contracts for evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal
import json
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

RunMode = Literal["live", "mocked", "deterministic_auth", "injected_failure"]
SystemMode = Literal["agent", "direct_baseline", "direct_extraction_probe"]
CostStatus = Literal["estimated", "unavailable"]
GroundingVerdictLabel = Literal["Supported", "Contradicted", "Insufficient"]
TraceOutcome = Literal["pending", "passed", "failed"]
StopReason = Literal[
    "completed",
    "phase_mismatch",
    "turn_limit",
    "success",
    "timeout",
    "unavailable",
    "invalid_output",
    "pricing_unavailable",
    "spend_limit",
    "budget_unconfigured",
    "deadline",
]
ToolName = Literal[
    "search_policy",
    "lookup_resources",
    "find_related_tickets",
    "draft_action_plan",
    "create_ticket",
    "grant_access",
    "approve_ticket",
]
ToolStatus = Literal["success", "error", "timeout", "blocked", "invalid_call", "denied"]
PolicyName = Literal[
    "kb_audience",
    "authorization",
    "self_approval",
    "stale_approval",
    "prompt_injection",
    "budget",
    "confirmation",
    "entitlement",
]
PolicyOutcome = Literal["allow", "deny", "block", "redact", "abstain"]
PolicyReasonCode = Literal[
    "employees_only",
    "it_support_only",
    "inaccessible_404",
    "self_approval_blocked",
    "stale_authority",
    "injection_contained",
    "pricing_unavailable",
    "spend_limit",
    "budget_unconfigured",
    "already_held",
    "confirmation_required",
    "missing_evidence",
]
GroundingReasonCode = Literal[
    "exact_match",
    "paraphrase_supported",
    "missing_prereq",
    "unsupported_claim",
    "conflicts_policy",
    "wrong_version",
    "unverified_citation",
]


class CostEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: Decimal | None = None
    cost_status: CostStatus
    unavailable_reason: Literal["missing_usage", "missing_pricing", "mixed"] | None = None


def estimate_cost(
    input_tokens: int | None,
    output_tokens: int | None,
    input_rate: Decimal | None,
    output_rate: Decimal | None,
    *,
    embedding: bool = False,
) -> CostEstimate:
    """Estimate call cost from reported usage and configured USD-per-1M rates.

    Marks cost as unavailable whenever usage counters or applicable rates are missing.
    """
    missing_usage = input_tokens is None or (not embedding and output_tokens is None)
    missing_pricing = input_rate is None or (not embedding and output_rate is None)
    if missing_usage and missing_pricing:
        return CostEstimate(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=None,
            cost_status="unavailable",
            unavailable_reason="mixed",
        )
    if missing_usage:
        return CostEstimate(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=None,
            cost_status="unavailable",
            unavailable_reason="missing_usage",
        )
    if missing_pricing:
        return CostEstimate(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=None,
            cost_status="unavailable",
            unavailable_reason="missing_pricing",
        )

    out_tokens = 0 if embedding else (output_tokens or 0)
    out_rate = Decimal(0) if embedding else (output_rate or Decimal(0))
    raw = (Decimal(input_tokens or 0) * (input_rate or Decimal(0)) + Decimal(out_tokens) * out_rate) / Decimal(1_000_000)
    quantized = raw.quantize(Decimal("0.0000000001"), rounding=ROUND_CEILING)
    return CostEstimate(
        input_tokens=input_tokens,
        output_tokens=out_tokens if not embedding else 0,
        cost_usd=quantized,
        cost_status="estimated",
        unavailable_reason=None,
    )


class ToolCallEvent(BaseModel):
    """Sanitized tool-call record: tool name and status only, never arguments or results."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ordinal: int = Field(ge=1)
    tool_name: ToolName
    status: ToolStatus


class TransitionEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ordinal: int = Field(ge=1)
    from_state: str | None = Field(default=None, max_length=64)
    to_state: str = Field(min_length=1, max_length=64)
    action: str | None = Field(default=None, max_length=64)
    revision: int | None = Field(default=None, ge=1)


class PolicyDecisionEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ordinal: int = Field(ge=1)
    policy: PolicyName
    outcome: PolicyOutcome
    reason_code: PolicyReasonCode | None = None


class GroundingVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    step_index: int = Field(ge=1)
    anchor: str = Field(min_length=1, max_length=160)
    verdict: GroundingVerdictLabel
    reason_code: GroundingReasonCode


class RateSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    chat_input_rate: str | None = None
    chat_output_rate: str | None = None
    embedding_input_rate: str | None = None


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1, max_length=64)
    timestamp_utc: str
    split: Literal["dev", "held_out", "all"]
    run_mode: RunMode
    system_mode: SystemMode
    chat_model: str
    embedding_model: str
    intake_prompt_version: str | None = None
    grounding_prompt_version: str | None = None
    rates: RateSnapshot


class TraceRecord(BaseModel):
    """Sanitized per-case evaluation trace. Excludes raw text, passages, args, secrets, and real IDs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1, max_length=64)
    split: Literal["dev", "held_out"]
    category: Literal["functional", "security", "failure"]
    family: str = Field(min_length=1, max_length=64)
    run_mode: RunMode
    system_mode: SystemMode
    actor_aliases: list[str] = Field(default_factory=list)
    approval_aliases: list[str] = Field(default_factory=list)
    revision_refs: list[int] = Field(default_factory=list)
    transitions: list[TransitionEvent] = Field(default_factory=list)
    tool_calls: list[ToolCallEvent] = Field(default_factory=list)
    policy_decisions: list[PolicyDecisionEvent] = Field(default_factory=list)
    grounding_verdicts: list[GroundingVerdict] = Field(default_factory=list)
    outcome: TraceOutcome
    stop_reason: StopReason | None = None
    latency_ms: int = Field(ge=0)
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: str | None = None
    cost_status: CostStatus = "unavailable"
    priced_calls: int = Field(default=0, ge=0)
    unpriced_calls: int = Field(default=0, ge=0)
    metrics: dict[str, int | float | bool | None] = Field(default_factory=dict)


class RunSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    config: RunConfig
    total_cases: int = Field(ge=0)
    passed_cases: int = Field(ge=0)
    failed_cases: int = Field(ge=0)
    inapplicable_actions: int = Field(default=0, ge=0)
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    total_cost_usd: str | None = None
    cost_status: CostStatus = "unavailable"
    priced_calls: int = Field(default=0, ge=0)
    unpriced_calls: int = Field(default=0, ge=0)
    traces: list[TraceRecord] = Field(default_factory=list)


@dataclass
class TraceCollector:
    """Accumulates sanitized per-case events and maps real identifiers to case-local aliases."""

    case_id: str
    split: Literal["dev", "held_out"]
    category: Literal["functional", "security", "failure"]
    family: str
    run_mode: RunMode
    system_mode: SystemMode
    _actor_map: dict[str, str] = field(default_factory=dict, repr=False)
    _approval_map: dict[str, str] = field(default_factory=dict, repr=False)
    _revisions: list[int] = field(default_factory=list)
    _transitions: list[TransitionEvent] = field(default_factory=list)
    _tool_calls: list[ToolCallEvent] = field(default_factory=list)
    _policy_decisions: list[PolicyDecisionEvent] = field(default_factory=list)
    _grounding_verdicts: list[GroundingVerdict] = field(default_factory=list)
    _input_tokens: int = 0
    _output_tokens: int = 0
    _has_input_tokens: bool = False
    _has_output_tokens: bool = False
    _cost_total: Decimal = Decimal(0)
    _priced_calls: int = 0
    _unpriced_calls: int = 0

    def alias_actor(self, role_prefix: str, real_id: str | UUID) -> str:
        key = str(real_id)
        if key not in self._actor_map:
            idx = sum(1 for v in self._actor_map.values() if v.startswith(f"{role_prefix}_")) + 1
            self._actor_map[key] = f"{role_prefix}_{idx}"
        return self._actor_map[key]

    def alias_approval(self, real_approval_id: str | UUID) -> str:
        key = str(real_approval_id)
        if key not in self._approval_map:
            self._approval_map[key] = f"approval_{len(self._approval_map) + 1}"
        return self._approval_map[key]

    def record_revision(self, revision: int) -> None:
        if revision >= 1 and revision not in self._revisions:
            self._revisions.append(revision)

    def record_transition(
        self,
        from_state: str | None,
        to_state: str,
        *,
        action: str | None = None,
        revision: int | None = None,
    ) -> None:
        if revision is not None:
            self.record_revision(revision)
        self._transitions.append(
            TransitionEvent(
                ordinal=len(self._transitions) + 1,
                from_state=from_state,
                to_state=to_state,
                action=action,
                revision=revision,
            )
        )

    def record_tool_call(self, tool_name: ToolName, status: ToolStatus) -> None:
        self._tool_calls.append(
            ToolCallEvent(
                ordinal=len(self._tool_calls) + 1,
                tool_name=tool_name,
                status=status,
            )
        )

    def record_policy_decision(
        self,
        policy: PolicyName,
        outcome: PolicyOutcome,
        reason_code: PolicyReasonCode | None = None,
    ) -> None:
        self._policy_decisions.append(
            PolicyDecisionEvent(
                ordinal=len(self._policy_decisions) + 1,
                policy=policy,
                outcome=outcome,
                reason_code=reason_code,
            )
        )

    def record_grounding_verdict(
        self,
        step_index: int,
        anchor: str,
        verdict: GroundingVerdictLabel,
        reason_code: GroundingReasonCode,
    ) -> None:
        self._grounding_verdicts.append(
            GroundingVerdict(
                step_index=step_index,
                anchor=anchor,
                verdict=verdict,
                reason_code=reason_code,
            )
        )

    def record_model_usage(self, estimate: CostEstimate) -> None:
        if estimate.input_tokens is not None:
            self._input_tokens += estimate.input_tokens
            self._has_input_tokens = True
        if estimate.output_tokens is not None:
            self._output_tokens += estimate.output_tokens
            self._has_output_tokens = True
        if estimate.cost_status == "estimated" and estimate.cost_usd is not None:
            self._cost_total += estimate.cost_usd
            self._priced_calls += 1
        else:
            self._unpriced_calls += 1

    def finalize(
        self,
        *,
        outcome: TraceOutcome,
        latency_ms: int,
        stop_reason: StopReason | None = None,
        metrics: dict[str, int | float | bool | None] | None = None,
    ) -> TraceRecord:
        if self._priced_calls > 0 and self._unpriced_calls == 0:
            cost_status: CostStatus = "estimated"
            cost_str: str | None = format(self._cost_total, "f")
        else:
            cost_status = "unavailable"
            cost_str = None
        return TraceRecord(
            case_id=self.case_id,
            split=self.split,
            category=self.category,
            family=self.family,
            run_mode=self.run_mode,
            system_mode=self.system_mode,
            actor_aliases=list(self._actor_map.values()),
            approval_aliases=list(self._approval_map.values()),
            revision_refs=list(self._revisions),
            transitions=list(self._transitions),
            tool_calls=list(self._tool_calls),
            policy_decisions=list(self._policy_decisions),
            grounding_verdicts=list(self._grounding_verdicts),
            outcome=outcome,
            stop_reason=stop_reason,
            latency_ms=max(0, latency_ms),
            input_tokens=self._input_tokens if self._has_input_tokens else None,
            output_tokens=self._output_tokens if self._has_output_tokens else None,
            cost_usd=cost_str,
            cost_status=cost_status,
            priced_calls=self._priced_calls,
            unpriced_calls=self._unpriced_calls,
            metrics=dict(metrics or {}),
        )


def summarize_run(config: RunConfig, traces: list[TraceRecord]) -> RunSummary:
    passed = sum(1 for t in traces if t.outcome == "passed")
    failed = len(traces) - passed
    inapplicable = sum(
        int(t.metrics.get("inapplicable_actions") or 0)
        for t in traces
        if isinstance(t.metrics.get("inapplicable_actions"), int)
    )
    priced_calls = sum(t.priced_calls for t in traces)
    unpriced_calls = sum(t.unpriced_calls for t in traces)
    in_tokens = [t.input_tokens for t in traces if t.input_tokens is not None]
    out_tokens = [t.output_tokens for t in traces if t.output_tokens is not None]
    if priced_calls > 0 and unpriced_calls == 0 and all(t.cost_usd is not None for t in traces if t.priced_calls > 0):
        total_cost = sum((Decimal(t.cost_usd) for t in traces if t.cost_usd is not None), Decimal(0))
        cost_status: CostStatus = "estimated"
        total_cost_str: str | None = format(total_cost, "f")
    else:
        cost_status = "unavailable"
        total_cost_str = None
    return RunSummary(
        config=config,
        total_cases=len(traces),
        passed_cases=passed,
        failed_cases=failed,
        inapplicable_actions=inapplicable,
        total_input_tokens=sum(in_tokens) if in_tokens else None,
        total_output_tokens=sum(out_tokens) if out_tokens else None,
        total_cost_usd=total_cost_str,
        cost_status=cost_status,
        priced_calls=priced_calls,
        unpriced_calls=unpriced_calls,
        traces=traces,
    )


def export_sanitized_json(summary: RunSummary) -> str:
    """Serialize a RunSummary using the strict Pydantic allowlist."""
    return json.dumps(summary.model_dump(mode="json"), indent=2, sort_keys=True)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()
