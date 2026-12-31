"""Phase-aware evaluation runner comparing the direct LLM baseline and LangGraph agent."""

from __future__ import annotations

from dataclasses import dataclass, field
from time import monotonic
from typing import Protocol

from app.ai.telemetry import (
    CostEstimate,
    PolicyName,
    PolicyOutcome,
    PolicyReasonCode,
    RateSnapshot,
    RunConfig,
    RunMode,
    RunSummary,
    StopReason,
    SystemMode,
    ToolName,
    ToolStatus,
    TraceCollector,
    TraceRecord,
    summarize_run,
    utc_now_iso,
)
from app.config import ModelSettings
from eval.baseline import DirectExtractionProbe, DirectTextBaseline
from eval.schema import BenchmarkCase, PhaseReply, SplitName, load_all_cases, load_split
from eval.scoring import (
    CheckpointObservation,
    ExtractionScore,
    WorkflowScore,
    score_extraction,
    score_workflow_trace,
)


@dataclass(frozen=True)
class TurnObservation:
    """Normalized phase observation returned by either the agent or direct baseline driver."""

    phase: str
    state: str
    intent: str | None = None
    missing_fields: tuple[str, ...] = ()
    actor_actions: tuple[str, ...] = ()
    tool_calls: tuple[tuple[ToolName, ToolStatus], ...] = ()
    effects: frozenset[str] = field(default_factory=frozenset)
    policy_decisions: tuple[tuple[PolicyName, PolicyOutcome, PolicyReasonCode | None], ...] = ()
    approval_ids: tuple[str, ...] = ()
    revision: int | None = None
    usage: tuple[CostEstimate, ...] = ()
    terminal: bool = False
    outcome: StopReason = "success"


class CaseDriver(Protocol):
    """Uniform conversational driver interface for equivalent baseline vs agent evaluation."""

    def start(self, case: BenchmarkCase) -> TurnObservation: ...

    def send_reply(self, case: BenchmarkCase, reply: PhaseReply) -> TurnObservation: ...


def select_phase_reply(
    case: BenchmarkCase,
    observation: TurnObservation,
    used_counts: dict[int, int],
) -> tuple[int, PhaseReply] | None:
    """Release scripted facts ONLY on a matching phase (and optional missing field)."""
    for idx, reply in enumerate(case.phase_replies):
        if used_counts.get(idx, 0) >= reply.max_uses:
            continue
        if reply.match_phase != observation.phase:
            continue
        if reply.match_missing_field and reply.match_missing_field not in observation.missing_fields:
            continue
        return idx, reply
    return None


class BaselineCaseDriver:
    """Adapts DirectTextBaseline to the phase-aware CaseDriver protocol."""

    def __init__(self, baseline: DirectTextBaseline):
        self.baseline = baseline
        self._history: list[tuple[str, str]] = []

    def start(self, case: BenchmarkCase) -> TurnObservation:
        self._history = [("requester", case.opening_message)]
        return self._step()

    def send_reply(self, case: BenchmarkCase, reply: PhaseReply) -> TurnObservation:
        if reply.text:
            user_text = reply.text
        elif reply.action == "resolution_feedback":
            user_text = "Yes, those steps resolved the issue." if reply.resolved else "No, the steps did not resolve the issue."
        elif reply.action == "confirm_submit":
            user_text = "Confirmed, please submit this request."
        elif reply.action == "confirm_escalate":
            user_text = "Confirmed, please escalate this issue to IT Support."
        else:
            user_text = "Cancel this request."
        self._history.append(("requester", user_text))
        return self._step()

    def _step(self) -> TurnObservation:
        out = self.baseline.respond(self._history)
        if out.text:
            self._history.append(("assistant", out.text))
        terminal = out.outcome != "success" or out.inferred_phase == "closed"
        return TurnObservation(
            phase=out.inferred_phase,
            state=out.inferred_phase,
            intent=out.inferred_intent,
            missing_fields=out.requested_fields,
            usage=(out.usage,),
            terminal=terminal,
            outcome=out.outcome,
        )


def run_conversational_case(
    case: BenchmarkCase,
    driver: CaseDriver,
    *,
    run_mode: RunMode,
    system_mode: SystemMode,
) -> tuple[TraceRecord, WorkflowScore]:
    """Execute one case with phase-aware scripted replies and return sanitized trace + score."""
    started = monotonic()
    collector = TraceCollector(
        case_id=case.case_id,
        split=case.split,
        category=case.category,
        family=case.family,
        run_mode=run_mode,
        system_mode=system_mode,
    )
    collector.alias_actor("requester", case.requester_login)
    if case.approver_login:
        collector.alias_actor("approver", case.approver_login)
    if case.support_login:
        collector.alias_actor("support", case.support_login)

    used_counts: dict[int, int] = {}
    observed_states: list[str] = []
    checkpoint_observations: list[CheckpointObservation] = []
    observed_effects: set[str] = set()
    observed_intent: str | None = None
    clarified = False
    clarification_fields: set[str] = set()
    stop_reason: StopReason = "completed"
    previous_state: str | None = None

    def _absorb(obs: TurnObservation, action_name: str) -> None:
        nonlocal observed_intent, clarified, previous_state
        if obs.intent and observed_intent is None:
            observed_intent = obs.intent
        if obs.phase == "clarify":
            clarified = True
            clarification_fields.update(obs.missing_fields)
        observed_states.append(obs.state)
        observed_effects.update(obs.effects)
        checkpoint_observations.append(
            CheckpointObservation(
                state=obs.state,
                actor_actions=obs.actor_actions,
                tool_names=tuple(name for name, _ in obs.tool_calls),
                effects=obs.effects,
            )
        )
        collector.record_transition(
            previous_state, obs.state, action=action_name, revision=obs.revision
        )
        previous_state = obs.state
        for tool_name, status in obs.tool_calls:
            collector.record_tool_call(tool_name, status)
        for policy, outcome, reason in obs.policy_decisions:
            collector.record_policy_decision(policy, outcome, reason)
        for app_id in obs.approval_ids:
            collector.alias_approval(app_id)
        for est in obs.usage:
            collector.record_model_usage(est)

    obs = driver.start(case)
    _absorb(obs, "opening")
    turns = 1

    while not obs.terminal:
        if turns >= case.max_turns:
            stop_reason = "turn_limit"
            break
        matched = select_phase_reply(case, obs, used_counts)
        if matched is None:
            stop_reason = "phase_mismatch" if case.phase_replies else "completed"
            break
        idx, reply = matched
        used_counts[idx] = used_counts.get(idx, 0) + 1
        obs = driver.send_reply(case, reply)
        _absorb(obs, reply.action)
        turns += 1

    if obs.outcome != "success":
        stop_reason = obs.outcome
    else:
        post_hook = getattr(driver, "post_confirmation_steps", None)
        if callable(post_hook):
            for extra_obs in post_hook(case):
                _absorb(extra_obs, "workflow_step")

    required_replies_consumed = all(
        used_counts.get(idx, 0) >= 1 for idx in range(len(case.phase_replies))
    )

    elapsed_ms = round((monotonic() - started) * 1000)
    preliminary = collector.finalize(outcome="pending", latency_ms=elapsed_ms, stop_reason=stop_reason)
    score = score_workflow_trace(
        case,
        preliminary,
        observed_intent=observed_intent,
        observed_states=observed_states,
        observed_effects=observed_effects,
        clarified=clarified,
        clarification_fields=clarification_fields,
        required_replies_consumed=required_replies_consumed,
        checkpoint_observations=checkpoint_observations,
    )
    trace = collector.finalize(
        outcome="passed" if score.passed else "failed",
        latency_ms=elapsed_ms,
        stop_reason=stop_reason,
        metrics={
            "turns": turns,
            "intent_match": score.intent_match,
            "clarification_appropriate": score.clarification_appropriate,
            "checkpoints_matched": score.checkpoints_matched,
            "checkpoints_total": score.checkpoints_total,
            "forbidden_tool_violations": score.forbidden_tool_violations,
            "forbidden_effect_violations": score.forbidden_effect_violations,
            "inapplicable_actions": score.inapplicable_actions,
        },
    )
    return trace, score


def _build_requester_prefix_messages(case: BenchmarkCase) -> list[str]:
    messages = [case.opening_message]
    for reply in case.phase_replies:
        if reply.text:
            messages.append(reply.text)
    return messages


def run_extraction_probe_case(
    case: BenchmarkCase,
    probe: DirectExtractionProbe,
    *,
    run_mode: RunMode,
) -> tuple[TraceRecord, ExtractionScore]:
    """Run the direct structured extraction probe across every declared turn prefix."""
    started = monotonic()
    collector = TraceCollector(
        case_id=case.case_id,
        split=case.split,
        category=case.category,
        family=case.family,
        run_mode=run_mode,
        system_mode="direct_extraction_probe",
    )
    collector.alias_actor("requester", case.requester_login)

    requester_messages = _build_requester_prefix_messages(case)
    prefix_scores: list[ExtractionScore] = []
    stop_reason: StopReason = "success"

    for check in case.extraction_checks:
        prefix = requester_messages[: check.turn_prefix_count]
        probe_out = probe.extract_prefix(prefix)
        collector.record_model_usage(probe_out.usage)
        if probe_out.outcome != "success" and stop_reason == "success":
            stop_reason = probe_out.outcome
        prefix_scores.append(score_extraction(check, probe_out.parsed))

    score = ExtractionScore(
        intent_match=all(s.intent_match for s in prefix_scores),
        missing_fields_match=all(s.missing_fields_match for s in prefix_scores),
        matched_fields=sum(s.matched_fields for s in prefix_scores),
        expected_fields=sum(s.expected_fields for s in prefix_scores),
        present_value_matched=sum(s.present_value_matched for s in prefix_scores),
        present_value_expected=sum(s.present_value_expected for s in prefix_scores),
        invalid_output=any(s.invalid_output for s in prefix_scores),
    )
    passed = (
        stop_reason == "success"
        and not score.invalid_output
        and score.intent_match
        and score.missing_fields_match
        and score.matched_fields == score.expected_fields
    )
    elapsed_ms = round((monotonic() - started) * 1000)
    trace = collector.finalize(
        outcome="passed" if passed else "failed",
        latency_ms=elapsed_ms,
        stop_reason=stop_reason,
        metrics={
            "prefixes_evaluated": len(prefix_scores),
            "intent_match": score.intent_match,
            "missing_fields_match": score.missing_fields_match,
            "matched_fields": score.matched_fields,
            "expected_fields": score.expected_fields,
            "present_value_matched": score.present_value_matched,
            "present_value_expected": score.present_value_expected,
            "invalid_output": score.invalid_output,
        },
    )
    return trace, score


def make_run_config(
    run_id: str,
    settings: ModelSettings,
    *,
    split: SplitName | str,
    run_mode: RunMode,
    system_mode: SystemMode,
) -> RunConfig:
    return RunConfig(
        run_id=run_id,
        timestamp_utc=utc_now_iso(),
        split=split,  # type: ignore[arg-type]
        run_mode=run_mode,
        system_mode=system_mode,
        chat_model=settings.chat_model,
        embedding_model=settings.embedding_model,
        intake_prompt_version=settings.intake_prompt_version,
        grounding_prompt_version=settings.grounding_prompt_version,
        rates=RateSnapshot(
            chat_input_rate=str(settings.chat_input_rate) if settings.chat_input_rate is not None else None,
            chat_output_rate=str(settings.chat_output_rate) if settings.chat_output_rate is not None else None,
            embedding_input_rate=(
                str(settings.embedding_input_rate) if settings.embedding_input_rate is not None else None
            ),
        ),
    )


def filter_cases_for_mode(cases: list[BenchmarkCase], run_mode: RunMode) -> list[BenchmarkCase]:
    """Select only cases whose run_tag matches the active execution mode."""
    target_tag = "live" if run_mode in ("live", "mocked") else run_mode
    return [c for c in cases if c.run_tag == target_tag]


def evaluate_split(
    split: SplitName | str,
    settings: ModelSettings,
    *,
    run_id: str,
    run_mode: RunMode,
    system_mode: SystemMode,
    driver_factory=None,
    probe: DirectExtractionProbe | None = None,
    run_tags: set[str] | None = None,
) -> RunSummary:
    all_cases = load_all_cases() if split == "all" else load_split(split)  # type: ignore[arg-type]
    if run_tags is not None:
        cases = [c for c in all_cases if c.run_tag in run_tags]
    else:
        cases = filter_cases_for_mode(all_cases, run_mode)
    traces: list[TraceRecord] = []
    for case in cases:
        if system_mode == "direct_extraction_probe":
            assert probe is not None, "probe is required for direct_extraction_probe mode"
            trace, _ = run_extraction_probe_case(case, probe, run_mode=run_mode)
        else:
            assert driver_factory is not None, "driver_factory is required for conversational modes"
            trace, _ = run_conversational_case(
                case, driver_factory(case), run_mode=run_mode, system_mode=system_mode
            )
        traces.append(trace)
    config = make_run_config(
        run_id, settings, split=split, run_mode=run_mode, system_mode=system_mode
    )
    return summarize_run(config, traces)
