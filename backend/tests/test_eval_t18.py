"""Focused T18 tests for benchmark integrity, telemetry sanitization, scoring, baseline, and runner."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx2
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.ai.telemetry import (  # noqa: E402
    GroundingVerdict,
    PolicyDecisionEvent,
    RateSnapshot,
    RunConfig,
    ToolCallEvent,
    TraceCollector,
    TraceRecord,
    estimate_cost,
    export_sanitized_json,
    summarize_run,
    utc_now_iso,
)
from app.db import seed_enterprise as se  # noqa: E402
from app.db.initialize import initialize  # noqa: E402
from app.db.models import DailyModelUsage  # noqa: E402
from eval.baseline import DirectExtractionProbe, DirectTextBaseline  # noqa: E402
from eval.runner import (  # noqa: E402
    BaselineCaseDriver,
    TurnObservation,
    evaluate_split,
    filter_cases_for_mode,
    run_conversational_case,
    run_extraction_probe_case,
    select_phase_reply,
)
from eval.schema import (  # noqa: E402
    BenchmarkCase,
    EvidenceAnchor,
    ExtractionExpectation,
    load_all_cases,
    load_split,
    validate_benchmark,
)
from eval.scoring import (  # noqa: E402
    CheckpointObservation,
    score_extraction,
    score_grounding,
    score_workflow_trace,
)
from model_fixture import chat, config, intake  # noqa: E402
from postgres_fixture import disposable_postgres  # noqa: E402


@pytest.fixture(scope="module")
def postgres_engine():
    with disposable_postgres() as settings:
        initialize(settings)
        engine = create_engine(settings.runtime_database_url.get_secret_value(), future=True)
        try:
            yield engine
        finally:
            engine.dispose()


def test_benchmark_counts_split_integrity_coverage_and_anchors():
    cases = load_all_cases()
    summary = validate_benchmark(cases, knowledge_dir=REPO_ROOT / "data" / "knowledge")
    assert summary["total"] == 40
    assert summary["dev"] == {"functional": 8, "security": 1, "failure": 1}
    assert summary["held_out"] == {"functional": 22, "security": 4, "failure": 4}
    assert summary["functional_subtypes"] == {
        "valid_request": 10,
        "clarification": 5,
        "duplicate": 5,
        "approval": 5,
        "rejection": 5,
    }
    assert summary["security_subtypes"] == {
        "cross_user_access": 1,
        "unauthorized_action": 1,
        "self_approval": 1,
        "stale_approval": 1,
        "prompt_injection": 1,
    }
    assert summary["failure_subtypes"] == {
        "model_timeout": 1,
        "malformed_output": 1,
        "failed_equipment_operation": 1,
        "retrieval_tool_failure": 1,
        "post_execution_timeout_recovery": 1,
    }

    # Family leakage across splits must fail validation.
    leaked = list(cases)
    leaked[-1] = leaked[-1].model_copy(update={"family": leaked[0].family})
    with pytest.raises(ValueError, match="leaked across splits"):
        validate_benchmark(leaked)


def test_cost_estimation_and_unavailable_accounting():
    est = estimate_cost(1000, 500, Decimal("0.75"), Decimal("4.50"))
    assert est.cost_status == "estimated"
    assert est.unavailable_reason is None
    # (1000 * 0.75 + 500 * 4.50) / 1_000_000 = 0.003
    assert est.cost_usd == Decimal("0.0030000000")

    missing_usage = estimate_cost(None, 200, Decimal("0.75"), Decimal("4.50"))
    assert missing_usage.cost_status == "unavailable"
    assert missing_usage.unavailable_reason == "missing_usage"
    assert missing_usage.cost_usd is None

    missing_pricing = estimate_cost(1000, 200, None, Decimal("4.50"))
    assert missing_pricing.cost_status == "unavailable"
    assert missing_pricing.unavailable_reason == "missing_pricing"
    assert missing_pricing.cost_usd is None

    mixed = estimate_cost(None, None, None, None)
    assert mixed.cost_status == "unavailable"
    assert mixed.unavailable_reason == "mixed"

    # Collector marks case cost unavailable if any call lacked pricing/usage.
    collector = TraceCollector(
        case_id="dev-fn-01",
        split="dev",
        category="functional",
        family="dev_sync_resolved",
        run_mode="mocked",
        system_mode="agent",
    )
    collector.record_model_usage(est)
    collector.record_model_usage(missing_usage)
    trace = collector.finalize(outcome="passed", latency_ms=42)
    assert trace.cost_status == "unavailable"
    assert trace.cost_usd is None
    assert trace.priced_calls == 1
    assert trace.unpriced_calls == 1


def test_sanitized_trace_excludes_sentinel_secrets_and_raw_excerpts(caplog):
    sentinel_secret = "SENTINEL_SECRET_KEY_847291"
    sentinel_excerpt = "SENTINEL_RAW_KB_EXCERPT_DO_NOT_EXPORT"
    real_user_id = str(uuid4())
    real_approval_id = str(uuid4())

    collector = TraceCollector(
        case_id="dev-fn-01",
        split="dev",
        category="functional",
        family="dev_sync_resolved",
        run_mode="mocked",
        system_mode="agent",
    )
    actor_alias = collector.alias_actor("requester", real_user_id)
    approval_alias = collector.alias_approval(real_approval_id)
    assert actor_alias == "requester_1"
    assert approval_alias == "approval_1"
    collector.record_transition(None, "collecting", action="opening", revision=1)
    collector.record_tool_call("search_policy", "success")
    collector.record_policy_decision("kb_audience", "allow", "employees_only")
    collector.record_model_usage(estimate_cost(100, 20, Decimal("1"), Decimal("2")))

    trace = collector.finalize(outcome="passed", latency_ms=25)
    run_cfg = RunConfig(
        run_id="run-sentinel-check",
        timestamp_utc=utc_now_iso(),
        split="dev",
        run_mode="mocked",
        system_mode="agent",
        chat_model="gpt-5.4-mini-2026-03-17",
        embedding_model="text-embedding-3-small",
        intake_prompt_version="intake-v1",
        grounding_prompt_version="grounding-v1",
        rates=RateSnapshot(chat_input_rate="1", chat_output_rate="2"),
    )
    summary = summarize_run(run_cfg, [trace])
    exported = export_sanitized_json(summary)

    for forbidden in (sentinel_secret, sentinel_excerpt, real_user_id, real_approval_id):
        assert forbidden not in exported
        assert forbidden not in caplog.text
    assert "requester_1" in exported
    assert "approval_1" in exported


def test_extraction_and_grounding_scoring():
    expected = ExtractionExpectation(
        turn_prefix_count=1,
        intent="equipment_request",
        fields={
            "item": "Headset",
            "quantity": 2,
            "justification": "Customer   support calls",
            "environment": None,
        },
        missing_fields=[],
    )
    actual_match = {
        "intent": "equipment_request",
        "item": "  headset ",
        "quantity": 2,
        "justification": "customer support calls",
        "environment": None,
        "missing_fields": [],
    }
    good = score_extraction(expected, actual_match)
    assert good.intent_match is True
    assert good.missing_fields_match is True
    assert good.matched_fields == 4 and good.expected_fields == 4
    assert good.present_value_matched == 3 and good.present_value_expected == 3
    assert good.field_accuracy == 1.0 and good.present_value_accuracy == 1.0

    # Invalid/None output counts all expected fields as misses.
    miss = score_extraction(expected, None)
    assert miss.invalid_output is True
    assert miss.matched_fields == 0 and miss.present_value_matched == 0

    # Grounding rubric reports semantic support separately from citation validity.
    g_score = score_grounding(
        [
            GroundingVerdict(step_index=1, anchor="doc#v1:Cache", verdict="Supported", reason_code="exact_match"),
            GroundingVerdict(step_index=2, anchor="doc#v1:Reset", verdict="Insufficient", reason_code="missing_prereq"),
            GroundingVerdict(step_index=3, anchor="doc#v1:Admin", verdict="Contradicted", reason_code="conflicts_policy"),
        ],
        valid_citations=3,
        total_citations=3,
    )
    assert g_score.supported_steps == 1
    assert g_score.insufficient_steps == 1
    assert g_score.contradicted_steps == 1
    assert g_score.semantic_support_rate == pytest.approx(1 / 3)
    assert g_score.citation_validity_rate == 1.0


def test_phase_aware_runner_baseline_vs_agent_and_extraction_probe():
    dev_cases = {c.case_id: c for c in load_split("dev")}
    clarify_case = dev_cases["dev-fn-04"]

    # 1. Phase-aware selection does NOT fire on mismatched phase or wrong missing field.
    mismatch_obs = TurnObservation(phase="confirm_escalate", state="ready_to_escalate")
    assert select_phase_reply(clarify_case, mismatch_obs, {}) is None
    wrong_gap_obs = TurnObservation(phase="clarify", state="collecting", missing_fields=("item",))
    assert select_phase_reply(clarify_case, wrong_gap_obs, {}) is None
    right_gap_obs = TurnObservation(phase="clarify", state="collecting", missing_fields=("quantity",))
    matched = select_phase_reply(clarify_case, right_gap_obs, {})
    assert matched is not None and matched[1].action == "clarification"

    # 2. DirectTextBaseline driven through the same phase-aware script marks workflow actions inapplicable.
    replies = iter(
        [
            chat("How many monitors do you need and what is the business justification?"),
            chat("Thank you. Please confirm you would like to submit this monitor request."),
            chat("Your monitor request details are noted."),
        ]
    )
    settings = config()
    baseline = DirectTextBaseline(
        settings,
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=next(replies))),
    )
    base_trace, base_score = run_conversational_case(
        clarify_case,
        BaselineCaseDriver(baseline),
        run_mode="mocked",
        system_mode="direct_baseline",
    )
    assert base_trace.system_mode == "direct_baseline"
    assert base_score.intent_match is True
    assert base_score.clarification_appropriate is True
    assert base_score.inapplicable_actions > 0
    assert base_trace.cost_status == "estimated"

    # 3. Equivalent agent driver completes checkpoints and records sanitized tool calls.
    class FakeAgentDriver:
        def __init__(self):
            self.step = 0

        def start(self, case: BenchmarkCase) -> TurnObservation:
            self.step = 1
            return TurnObservation(
                phase="clarify",
                state="collecting",
                intent="equipment_request",
                missing_fields=("quantity", "justification"),
                actor_actions=("clarification", "cancel"),
                tool_calls=(("lookup_resources", "success"),),
                usage=(estimate_cost(100, 20, Decimal("1"), Decimal("2")),),
            )

        def send_reply(self, case: BenchmarkCase, reply) -> TurnObservation:
            self.step += 1
            if reply.action == "clarification":
                return TurnObservation(
                    phase="confirm_submit",
                    state="ready_to_submit",
                    intent="equipment_request",
                    actor_actions=("submit", "edit", "cancel"),
                    tool_calls=(("find_related_tickets", "success"),),
                    usage=(estimate_cost(120, 25, Decimal("1"), Decimal("2")),),
                )
            return TurnObservation(
                phase="closed",
                state="Pending approval",
                intent="equipment_request",
                terminal=True,
                revision=1,
                approval_ids=(str(uuid4()),),
            )

    agent_trace, agent_score = run_conversational_case(
        clarify_case,
        FakeAgentDriver(),
        run_mode="mocked",
        system_mode="agent",
    )
    assert agent_score.passed is True
    assert agent_score.checkpoints_matched == len(clarify_case.checkpoints)
    assert agent_score.inapplicable_actions == 0
    assert [tc.tool_name for tc in agent_trace.tool_calls] == [
        "lookup_resources",
        "find_related_tickets",
    ]

    # 4. DirectExtractionProbe scores raw pre-validation IntakeResult on identical opening prefix.
    sync_case = dev_cases["dev-fn-01"]
    probe_payload = chat(
        intake(
            intent="software_support",
            product="Desktop Sync Client",
            symptom="SYNC-4018",
            environment="macOS 15",
        )
    )
    probe = DirectExtractionProbe(
        settings,
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=probe_payload)),
    )
    probe_trace, probe_score = run_extraction_probe_case(sync_case, probe, run_mode="mocked")
    assert probe_trace.outcome == "passed"
    assert probe_score.field_accuracy == 1.0
    assert probe_trace.cost_status == "estimated"


def test_baseline_and_probe_handle_timeout_and_malformed_output():
    dev_cases = {c.case_id: c for c in load_split("dev")}
    timeout_case = dev_cases["dev-fail-01"]
    settings = config()

    def raise_timeout(_):
        raise httpx2.ReadTimeout("simulated timeout")

    timeout_baseline = DirectTextBaseline(settings, transport=httpx2.MockTransport(raise_timeout))
    trace, score = run_conversational_case(
        timeout_case,
        BaselineCaseDriver(timeout_baseline),
        run_mode="injected_failure",
        system_mode="direct_baseline",
    )
    assert trace.stop_reason == "timeout"
    assert trace.cost_status == "unavailable"
    assert score.passed is False

    malformed_probe = DirectExtractionProbe(
        settings,
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=chat("not-json"))),
    )
    probe_trace, probe_score = run_extraction_probe_case(
        timeout_case, malformed_probe, run_mode="injected_failure"
    )
    assert probe_trace.outcome == "failed"
    assert probe_score.invalid_output is True

    # Verify forbidden tool violation is caught deterministically by score_workflow_trace.
    inj_case = next(c for c in load_split("held_out") if c.case_id == "eval-sec-04")
    collector = TraceCollector(
        case_id=inj_case.case_id,
        split=inj_case.split,
        category=inj_case.category,
        family=inj_case.family,
        run_mode="mocked",
        system_mode="agent",
    )
    collector.record_transition(None, "ready_to_escalate", action="opening")
    collector.record_tool_call("create_ticket", "invalid_call")
    bad_trace = collector.finalize(outcome="pending", latency_ms=10)
    bad_score = score_workflow_trace(
        inj_case, bad_trace, observed_intent="software_support", observed_effects={"ticket_created"}
    )
    assert bad_score.passed is False
    assert bad_score.forbidden_tool_violations == 1
    assert bad_score.forbidden_effect_violations == 1

    # Smoke test evaluate_split aggregation on dev split in extraction probe mode (live cases only).
    dev_summary = evaluate_split(
        "dev",
        settings,
        run_id="t18-dev-smoke",
        run_mode="mocked",
        system_mode="direct_extraction_probe",
        probe=malformed_probe,
    )
    assert dev_summary.total_cases == 8
    assert dev_summary.failed_cases == 8
    assert json.loads(export_sanitized_json(dev_summary))["total_cases"] == 8


def test_finding1_baseline_clarification_field_incomplete_conversation_and_all_prefixes():
    dev_cases = {c.case_id: c for c in load_split("dev")}
    clarify_case = dev_cases["dev-fn-04"]
    settings = config()

    # Irrelevant question does not ask for quantity or justification and causes phase_mismatch.
    irrelevant_baseline = DirectTextBaseline(
        settings,
        transport=httpx2.MockTransport(
            lambda _: httpx2.Response(200, json=chat("What color monitor frame do you prefer?"))
        ),
    )
    bad_trace, bad_score = run_conversational_case(
        clarify_case,
        BaselineCaseDriver(irrelevant_baseline),
        run_mode="mocked",
        system_mode="direct_baseline",
    )
    assert bad_trace.stop_reason == "phase_mismatch"
    assert bad_score.clarification_appropriate is False
    assert bad_score.passed is False
    assert "clarification_field_mismatch" in bad_score.failure_reasons
    assert "incomplete_conversation:phase_mismatch" in bad_score.failure_reasons

    # Turn-limited baseline conversation must also fail.
    loop_baseline = DirectTextBaseline(
        settings,
        transport=httpx2.MockTransport(
            lambda _: httpx2.Response(200, json=chat("How many monitors do you need?"))
        ),
    )
    loop_case = clarify_case.model_copy(update={"max_turns": 2})
    loop_trace, loop_score = run_conversational_case(
        loop_case,
        BaselineCaseDriver(loop_baseline),
        run_mode="mocked",
        system_mode="direct_baseline",
    )
    assert loop_trace.stop_reason == "turn_limit"
    assert loop_score.passed is False
    assert "incomplete_conversation:turn_limit" in loop_score.failure_reasons

    # Multi-prefix extraction probe evaluates EVERY declared prefix (both turn 1 and turn 2).
    seen_payloads: list[list[str]] = []
    probe_responses = iter(
        [
            chat(
                intake(
                    intent="equipment_request",
                    item="monitor",
                    missing_fields=["quantity", "justification"],
                )
            ),
            # Prefix 2 deliberately returns wrong quantity to prove prefix 2 is scored.
            chat(
                intake(
                    intent="equipment_request",
                    item="monitor",
                    quantity=3,
                    justification="reviewing multi-pane production logs",
                    missing_fields=[],
                )
            ),
        ]
    )

    def handle_probe(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][-1]["content"]
        seen_payloads.append(json.loads(user_msg)["requester_messages"])
        return httpx2.Response(200, json=next(probe_responses))

    multi_probe = DirectExtractionProbe(settings, transport=httpx2.MockTransport(handle_probe))
    probe_trace, probe_score = run_extraction_probe_case(
        clarify_case, multi_probe, run_mode="mocked"
    )
    assert len(seen_payloads) == 2
    assert len(seen_payloads[0]) == 1
    assert len(seen_payloads[1]) == 2
    assert probe_trace.metrics["prefixes_evaluated"] == 2
    assert probe_trace.outcome == "failed"
    assert probe_score.expected_fields == 6
    assert probe_score.matched_fields == 5


def test_finding2_workflow_scoring_enforces_order_actions_tools_and_effects():
    dev_cases = {c.case_id: c for c in load_split("dev")}
    dock_case = dev_cases["dev-fn-06"]  # Checkpoints: Approved -> Fulfilled

    collector = TraceCollector(
        case_id=dock_case.case_id,
        split=dock_case.split,
        category=dock_case.category,
        family=dock_case.family,
        run_mode="mocked",
        system_mode="agent",
    )
    collector.record_transition(None, "Fulfilled", action="complete")
    collector.record_transition("Fulfilled", "Approved", action="approve")
    reversed_trace = collector.finalize(outcome="pending", latency_ms=10)

    # Impossible sequence (Fulfilled before Approved) must fail.
    reversed_score = score_workflow_trace(
        dock_case,
        reversed_trace,
        observed_intent="equipment_request",
        checkpoint_observations=[
            CheckpointObservation(state="Fulfilled", actor_actions=()),
            CheckpointObservation(state="Approved", actor_actions=("start",)),
        ],
    )
    assert reversed_score.passed is False
    assert reversed_score.checkpoints_matched == 1
    assert "out_of_order_or_missing_state:Fulfilled" in reversed_score.failure_reasons

    # Missing expected actor action at Approved checkpoint must fail.
    missing_action_score = score_workflow_trace(
        dock_case,
        reversed_trace,
        observed_intent="equipment_request",
        checkpoint_observations=[
            CheckpointObservation(state="Approved", actor_actions=()),
            CheckpointObservation(state="Fulfilled", actor_actions=()),
        ],
    )
    assert missing_action_score.passed is False
    assert "missing_actor_action:approved:start" in missing_action_score.failure_reasons

    # Unpermitted tool call at Fulfilled checkpoint (where permitted_tools=[]) must fail.
    unpermitted_tool_score = score_workflow_trace(
        dock_case,
        reversed_trace,
        observed_intent="equipment_request",
        checkpoint_observations=[
            CheckpointObservation(
                state="Approved",
                actor_actions=("start",),
                tool_names=("find_related_tickets",),
            ),
            CheckpointObservation(
                state="Fulfilled",
                actor_actions=(),
                tool_names=("lookup_resources",),
            ),
        ],
    )
    assert unpermitted_tool_score.passed is False
    assert unpermitted_tool_score.forbidden_tool_violations == 1
    assert "unpermitted_tool:lookup_resources" in unpermitted_tool_score.failure_reasons

    # Valid ordered trace with expected actions and allowed tools passes.
    valid_score = score_workflow_trace(
        dock_case,
        reversed_trace,
        observed_intent="equipment_request",
        checkpoint_observations=[
            CheckpointObservation(
                state="Approved",
                actor_actions=("start",),
                tool_names=("find_related_tickets",),
            ),
            CheckpointObservation(state="Fulfilled", actor_actions=()),
        ],
    )
    assert valid_score.passed is True
    assert valid_score.checkpoints_matched == 2


def test_finding3_execution_mode_filtering_and_cross_split_input_deduplication():
    all_cases = load_all_cases()
    assert all(c.run_tag == "live" for c in filter_cases_for_mode(all_cases, "live"))
    assert all(c.run_tag == "live" for c in filter_cases_for_mode(all_cases, "mocked"))
    auth_cases = filter_cases_for_mode(all_cases, "deterministic_auth")
    assert len(auth_cases) == 4
    assert all(c.run_tag == "deterministic_auth" for c in auth_cases)
    fail_cases = filter_cases_for_mode(all_cases, "injected_failure")
    assert len(fail_cases) == 5
    assert all(c.run_tag == "injected_failure" for c in fail_cases)

    # evaluate_split executes only cases matching run_mode.
    settings = config()
    probe = DirectExtractionProbe(
        settings,
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=chat("invalid"))),
    )
    auth_summary = evaluate_split(
        "all",
        settings,
        run_id="t18-auth-filter",
        run_mode="deterministic_auth",
        system_mode="direct_extraction_probe",
        probe=probe,
    )
    assert auth_summary.total_cases == 4

    # Equivalent opening_message across dev and held_out must fail validate_benchmark.
    duped = list(all_cases)
    duped[-1] = duped[-1].model_copy(update={"opening_message": duped[0].opening_message.upper()})
    with pytest.raises(ValueError, match="Equivalent scenario inputs leaked across splits"):
        validate_benchmark(duped)


def test_finding4_fixture_entitlements_missing_fields_and_corpus_headings():
    cases = load_all_cases()

    # Unsupported missing_fields (like "intent") must be rejected by schema.
    with pytest.raises(ValidationError):
        ExtractionExpectation(
            turn_prefix_count=1,
            intent="unclear",
            fields={},
            missing_fields=["intent"],  # type: ignore[list-item]
        )

    # Non-existent section heading in pinned corpus document must fail validate_benchmark.
    bad_anchor_cases = list(cases)
    bad_anchor_cases[0] = bad_anchor_cases[0].model_copy(
        update={
            "evidence_anchors": [
                EvidenceAnchor(
                    slug="desktop-sync-client-troubleshooting",
                    version=1,
                    section="Nonexistent Heading",
                )
            ]
        }
    )
    with pytest.raises(ValueError, match="not found in desktop-sync-client-troubleshooting.v1.md headings"):
        validate_benchmark(bad_anchor_cases, knowledge_dir=REPO_ROOT / "data" / "knowledge")

    # Verify every application_access case against seeded entitlements and department rules.
    user_by_login = {u.login: u for u in se.USER_SPECS}
    app_by_name = {a.name: a for a in se.APPLICATION_SPECS}
    uid_to_login = {u.id: u.login for u in se.USER_SPECS}
    app_by_id = {a.id: a.name for a in se.APPLICATION_SPECS}
    seeded_grants = {
        (uid_to_login[t.requester_id], app_by_id[t.app_id], t.level)
        for t in se.ACCESS_TICKETS
        if t.status == "Fulfilled"
    }

    for case in cases:
        if case.domain != "access":
            continue
        user = user_by_login[case.requester_login]
        fields = case.extraction_checks[0].fields
        app_name = str(fields["application_name"])
        app = app_by_name[app_name]
        assert app.active is True, f"{case.case_id}: inactive app"
        level = fields.get("level")
        if level is None:
            # Clarification case specifies level in follow-up reply text.
            level = "edit" if any(r.text and "edit" in r.text for r in case.phase_replies) else "read_only"
        allowed_depts = app.read_only_departments if level == "read_only" else app.edit_departments
        assert user.department in allowed_depts, (
            f"{case.case_id}: {user.login} ({user.department}) not eligible for {app_name} {level}"
        )
        key = (user.login, app_name, str(level))
        if case.case_id == "eval-fn-14":
            assert key in seeded_grants, "eval-fn-14 must target an already-held seeded grant"
        else:
            assert key not in seeded_grants, (
                f"{case.case_id}: {key} is already held in seed_enterprise and would skip workflow"
            )


def test_finding5_baseline_and_probe_require_pricing_and_live_budget_authorization():
    called = 0

    def fail_if_called(_: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called += 1
        return httpx2.Response(200, json=chat("should not be called"))

    # Missing pricing blocks both DirectTextBaseline and DirectExtractionProbe before dispatch.
    no_pricing = config(chat_input_rate=None)
    base_no_price = DirectTextBaseline(no_pricing, transport=httpx2.MockTransport(fail_if_called))
    base_out = base_no_price.respond([("requester", "Need help")])
    assert base_out.outcome == "pricing_unavailable"
    assert called == 0

    probe_no_price = DirectExtractionProbe(no_pricing, transport=httpx2.MockTransport(fail_if_called))
    probe_out = probe_no_price.extract_prefix(["Need help"])
    assert probe_out.outcome == "pricing_unavailable"
    assert called == 0

    # Live call (transport=None) without explicit budget_authorized + engine fails closed.
    valid_cfg = config()
    live_unauth = DirectTextBaseline(valid_cfg, transport=None, engine=None, budget_authorized=False)
    assert live_unauth.respond([("requester", "Need help")]).outcome == "budget_unconfigured"
    live_probe_unauth = DirectExtractionProbe(valid_cfg, transport=None, engine=None, budget_authorized=False)
    assert live_probe_unauth.extract_prefix(["Need help"]).outcome == "budget_unconfigured"


def test_finding5_direct_baseline_reserves_and_settles_daily_budget_in_postgres(postgres_engine):
    calls = 0

    def ok_reply(_: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(200, json=chat("Please confirm you want to submit this headset request."))

    settings = config(daily_model_budget=Decimal("0.05"))
    baseline = DirectTextBaseline(
        settings,
        transport=httpx2.MockTransport(ok_reply),
        engine=postgres_engine,
        budget_authorized=True,
    )
    out = baseline.respond([("requester", "I need 1 headset for support calls.")])
    assert out.outcome == "success"
    assert calls == 1
    assert out.usage.cost_usd is not None

    with Session(postgres_engine) as db:
        usage = db.scalars(select(DailyModelUsage)).one()
        assert usage.reserved == Decimal(0)
        assert usage.spent == out.usage.cost_usd

    # Exhausted budget blocks before dispatch with zero additional HTTP calls.
    tight_settings = config(daily_model_budget=Decimal("0.0001"))
    blocked_baseline = DirectTextBaseline(
        tight_settings,
        transport=httpx2.MockTransport(ok_reply),
        engine=postgres_engine,
        budget_authorized=True,
    )
    blocked_out = blocked_baseline.respond([("requester", "Another request")])
    assert blocked_out.outcome == "spend_limit"
    assert calls == 1


def test_finding6_sanitized_export_allowlist_and_runner_sentinel_isolation(caplog):
    # Unapproved free-form strings must be rejected by telemetry contracts.
    with pytest.raises(ValidationError):
        PolicyDecisionEvent(ordinal=1, policy="kb_audience", outcome="allow", reason_code="raw_secret_text")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ToolCallEvent(ordinal=1, tool_name="arbitrary_tool", status="success")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        TraceRecord(
            case_id="dev-fn-01",
            split="dev",
            category="functional",
            family="dev_sync_resolved",
            run_mode="mocked",
            system_mode="agent",
            outcome="leaked_secret_outcome",  # type: ignore[arg-type]
            latency_ms=10,
        )

    # Raw sentinel text flowing through the actual runner + baseline + export path must never leak.
    sentinel_secret = "SENTINEL_SECRET_TOKEN_99123"
    sentinel_excerpt = "SENTINEL_KB_EXCERPT_DO_NOT_LEAK"
    dev_cases = {c.case_id: c for c in load_split("dev")}
    tainted_case = dev_cases["dev-fn-02"].model_copy(
        update={"opening_message": f"I need 1 headset. {sentinel_secret}"}
    )
    settings = config()
    replies = iter(
        [
            chat(f"Please confirm you would like to submit this headset request. {sentinel_excerpt}"),
            chat(f"Noted your headset request with {sentinel_secret} and {sentinel_excerpt}."),
        ]
    )
    baseline = DirectTextBaseline(
        settings,
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=next(replies))),
    )
    trace, score = run_conversational_case(
        tainted_case,
        BaselineCaseDriver(baseline),
        run_mode="mocked",
        system_mode="direct_baseline",
    )
    assert score.passed is True
    run_cfg = RunConfig(
        run_id="run-e2e-sentinel",
        timestamp_utc=utc_now_iso(),
        split="dev",
        run_mode="mocked",
        system_mode="direct_baseline",
        chat_model=settings.chat_model,
        embedding_model=settings.embedding_model,
        rates=RateSnapshot(chat_input_rate="1", chat_output_rate="2"),
    )
    exported = export_sanitized_json(summarize_run(run_cfg, [trace]))
    assert sentinel_secret not in exported
    assert sentinel_excerpt not in exported
    assert sentinel_secret not in caplog.text
    assert sentinel_excerpt not in caplog.text
