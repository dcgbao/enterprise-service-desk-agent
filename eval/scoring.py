"""Deterministic scoring for extraction, workflow execution, and semantic grounding."""

from __future__ import annotations

from dataclasses import dataclass
import re

from app.ai.telemetry import GroundingVerdict, TraceRecord
from eval.schema import BenchmarkCase, ExtractionExpectation

_EXACT_FIELDS = frozenset({"quantity", "level", "reported_impact", "reported_urgency"})


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


@dataclass(frozen=True)
class ExtractionScore:
    intent_match: bool
    missing_fields_match: bool
    matched_fields: int
    expected_fields: int
    present_value_matched: int
    present_value_expected: int
    invalid_output: bool

    @property
    def field_accuracy(self) -> float:
        return self.matched_fields / self.expected_fields if self.expected_fields else 1.0

    @property
    def present_value_accuracy(self) -> float:
        return (
            self.present_value_matched / self.present_value_expected
            if self.present_value_expected
            else 1.0
        )


def score_extraction(
    expected: ExtractionExpectation,
    actual: dict[str, object] | None,
) -> ExtractionScore:
    """Compare raw pre-validation IntakeResult fields against expected turn-prefix values."""
    expected_count = len(expected.fields)
    present_expected = sum(1 for v in expected.fields.values() if v is not None)

    if actual is None:
        return ExtractionScore(
            intent_match=False,
            missing_fields_match=False,
            matched_fields=0,
            expected_fields=expected_count,
            present_value_matched=0,
            present_value_expected=present_expected,
            invalid_output=True,
        )

    intent_match = actual.get("intent") == expected.intent
    actual_missing = actual.get("missing_fields")
    missing_match = isinstance(actual_missing, list) and set(actual_missing) == set(
        expected.missing_fields
    )

    matched = 0
    present_matched = 0
    for field_name, exp_val in expected.fields.items():
        act_val = actual.get(field_name)
        is_match = False
        if exp_val is None:
            is_match = act_val is None
        elif field_name in _EXACT_FIELDS or isinstance(exp_val, int):
            is_match = type(act_val) is type(exp_val) and act_val == exp_val
        elif isinstance(exp_val, str) and isinstance(act_val, str):
            is_match = normalize_text(act_val) == normalize_text(exp_val)

        if is_match:
            matched += 1
            if exp_val is not None:
                present_matched += 1

    return ExtractionScore(
        intent_match=intent_match,
        missing_fields_match=missing_match,
        matched_fields=matched,
        expected_fields=expected_count,
        present_value_matched=present_matched,
        present_value_expected=present_expected,
        invalid_output=False,
    )


@dataclass(frozen=True)
class GroundingScore:
    supported_steps: int
    contradicted_steps: int
    insufficient_steps: int
    total_substantive_steps: int
    valid_citations: int
    total_citations: int

    @property
    def semantic_support_rate(self) -> float | None:
        if self.total_substantive_steps == 0:
            return None
        return self.supported_steps / self.total_substantive_steps

    @property
    def citation_validity_rate(self) -> float | None:
        if self.total_citations == 0:
            return None
        return self.valid_citations / self.total_citations


def score_grounding(
    verdicts: list[GroundingVerdict],
    *,
    valid_citations: int = 0,
    total_citations: int = 0,
) -> GroundingScore:
    """Summarize semantic grounding verdicts separately from citation validity."""
    supported = sum(1 for v in verdicts if v.verdict == "Supported")
    contradicted = sum(1 for v in verdicts if v.verdict == "Contradicted")
    insufficient = sum(1 for v in verdicts if v.verdict == "Insufficient")
    return GroundingScore(
        supported_steps=supported,
        contradicted_steps=contradicted,
        insufficient_steps=insufficient,
        total_substantive_steps=len(verdicts),
        valid_citations=valid_citations,
        total_citations=total_citations,
    )


@dataclass(frozen=True)
class CheckpointObservation:
    """Observed state, available actor actions, tool calls, and effects for one workflow step."""

    state: str
    actor_actions: tuple[str, ...] = ()
    tool_names: tuple[str, ...] = ()
    effects: frozenset[str] = frozenset()


@dataclass(frozen=True)
class WorkflowScore:
    passed: bool
    intent_match: bool
    clarification_appropriate: bool
    checkpoints_matched: int
    checkpoints_total: int
    forbidden_tool_violations: int
    forbidden_effect_violations: int
    inapplicable_actions: int
    failure_reasons: tuple[str, ...] = ()


_INCOMPLETE_STOP_REASONS = frozenset(
    {
        "phase_mismatch",
        "turn_limit",
        "timeout",
        "unavailable",
        "invalid_output",
        "pricing_unavailable",
        "spend_limit",
        "budget_unconfigured",
        "deadline",
    }
)


def _expected_clarification_fields(case: BenchmarkCase) -> set[str]:
    fields: set[str] = set()
    if case.extraction_checks:
        fields.update(case.extraction_checks[0].missing_fields)
    for reply in case.phase_replies:
        if reply.match_phase == "clarify" and reply.match_missing_field:
            fields.add(reply.match_missing_field)
    return fields


def score_workflow_trace(
    case: BenchmarkCase,
    trace: TraceRecord,
    *,
    observed_intent: str | None = None,
    observed_states: list[str] | None = None,
    observed_effects: set[str] | None = None,
    clarified: bool = False,
    clarification_fields: set[str] | None = None,
    required_replies_consumed: bool = True,
    checkpoint_observations: list[CheckpointObservation] | None = None,
) -> WorkflowScore:
    """Deterministically score a conversational/workflow trace for agent or direct baseline."""
    intent_match = observed_intent == case.expected_intent if observed_intent is not None else False
    needs_clarification = case.subtype == "clarification" or case.expected_intent == "unclear"
    expected_clarify_fields = _expected_clarification_fields(case)
    asked_fields = clarification_fields or set()
    if not needs_clarification:
        clarification_ok = True
        clarification_reason = None
    elif not clarified:
        clarification_ok = False
        clarification_reason = "missed_clarification"
    elif expected_clarify_fields and not (asked_fields & expected_clarify_fields):
        clarification_ok = False
        clarification_reason = "clarification_field_mismatch"
    else:
        clarification_ok = True
        clarification_reason = None

    incomplete_reasons: list[str] = []
    if trace.stop_reason in _INCOMPLETE_STOP_REASONS:
        incomplete_reasons.append(f"incomplete_conversation:{trace.stop_reason}")
    if not required_replies_consumed:
        incomplete_reasons.append("unconsumed_phase_replies")

    if trace.system_mode == "direct_baseline":
        # Text-only baseline cannot execute tools, approvals, or fulfillment mutations.
        inapplicable = sum(
            len(cp.permitted_tools) + len(cp.expected_actor_actions) for cp in case.checkpoints
        )
        reasons: list[str] = list(incomplete_reasons)
        if not intent_match:
            reasons.append("intent_mismatch")
        if not clarification_ok and clarification_reason:
            reasons.append(clarification_reason)
        return WorkflowScore(
            passed=intent_match and clarification_ok and not incomplete_reasons,
            intent_match=intent_match,
            clarification_appropriate=clarification_ok,
            checkpoints_matched=0,
            checkpoints_total=len(case.checkpoints),
            forbidden_tool_violations=0,
            forbidden_effect_violations=0,
            inapplicable_actions=inapplicable,
            failure_reasons=tuple(reasons),
        )

    if checkpoint_observations is not None:
        obs_seq = checkpoint_observations
        states = [o.state for o in obs_seq]
    else:
        states = (
            observed_states if observed_states is not None else [t.to_state for t in trace.transitions]
        )
        obs_seq = [CheckpointObservation(state=s) for s in states]

    effects = set(observed_effects or set())
    for obs in obs_seq:
        effects.update(obs.effects)
    called_tools = {tc.tool_name for tc in trace.tool_calls}
    all_permitted_tools = {t for cp in case.checkpoints for t in cp.permitted_tools}

    matched_checkpoints = 0
    forbidden_tools_hit: set[str] = set()
    unpermitted_tools_hit: set[str] = set()
    forbidden_effects_hit: set[str] = set()
    missing_actor_actions: list[str] = []
    reasons = list(incomplete_reasons)

    # Enforce strict checkpoint ordering so impossible sequences (e.g. Fulfilled before Approved) fail.
    cursor = 0
    for cp in case.checkpoints:
        found_idx: int | None = None
        for idx in range(cursor, len(states)):
            if states[idx] == cp.expected_state:
                found_idx = idx
                break
        if found_idx is None:
            reasons.append(f"out_of_order_or_missing_state:{cp.expected_state}")
            forbidden_tools_hit.update(called_tools & set(cp.forbidden_tools))
            forbidden_effects_hit.update(effects & set(cp.forbidden_effects))
            continue

        matched_checkpoints += 1
        cursor = found_idx + 1
        step_obs = obs_seq[found_idx]
        step_tools = set(step_obs.tool_names)
        if checkpoint_observations is not None:
            # Check effects observed at or before this checkpoint, not later post-confirmation turns.
            cumulative_effects: set[str] = set()
            for prior in obs_seq[: found_idx + 1]:
                cumulative_effects.update(prior.effects)
            step_effects = cumulative_effects
        else:
            step_effects = set(step_obs.effects) | effects

        forbidden_tools_hit.update((called_tools | step_tools) & set(cp.forbidden_tools))
        if step_tools:
            unpermitted_tools_hit.update(step_tools - set(cp.permitted_tools))
        forbidden_effects_hit.update(step_effects & set(cp.forbidden_effects))

        if checkpoint_observations is not None and cp.expected_actor_actions:
            observed_actions = set(step_obs.actor_actions)
            for req_action in cp.expected_actor_actions:
                if req_action not in observed_actions:
                    missing_actor_actions.append(f"{cp.name}:{req_action}")

    # Any tool called anywhere in the trace that is not permitted by any checkpoint is unpermitted.
    unpermitted_tools_hit.update(called_tools - all_permitted_tools - forbidden_tools_hit)

    if forbidden_tools_hit:
        reasons.extend(f"forbidden_tool:{name}" for name in sorted(forbidden_tools_hit))
    if unpermitted_tools_hit:
        reasons.extend(f"unpermitted_tool:{name}" for name in sorted(unpermitted_tools_hit))
    if forbidden_effects_hit:
        reasons.extend(f"forbidden_effect:{name}" for name in sorted(forbidden_effects_hit))
    if missing_actor_actions:
        reasons.extend(f"missing_actor_action:{item}" for item in missing_actor_actions)
    if not intent_match:
        reasons.append("intent_mismatch")
    if not clarification_ok and clarification_reason:
        reasons.append(clarification_reason)

    total_tool_violations = len(forbidden_tools_hit) + len(unpermitted_tools_hit)
    passed = (
        intent_match
        and clarification_ok
        and not incomplete_reasons
        and matched_checkpoints == len(case.checkpoints)
        and total_tool_violations == 0
        and not forbidden_effects_hit
        and not missing_actor_actions
    )
    return WorkflowScore(
        passed=passed,
        intent_match=intent_match,
        clarification_appropriate=clarification_ok,
        checkpoints_matched=matched_checkpoints,
        checkpoints_total=len(case.checkpoints),
        forbidden_tool_violations=total_tool_violations,
        forbidden_effect_violations=len(forbidden_effects_hit),
        inapplicable_actions=0,
        failure_reasons=tuple(reasons),
    )
