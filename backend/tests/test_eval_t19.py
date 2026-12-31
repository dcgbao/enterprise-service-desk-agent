"""Focused T19 tests for frozen config, report generation, CLI guards, and isolated Postgres AgentCaseDriver."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx2
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.ai.adapter import ModelAdapter  # noqa: E402
from app.ai.limits import Turn  # noqa: E402
from app.ai.telemetry import (  # noqa: E402
    TraceCollector,
    estimate_cost,
    summarize_run,
)
from app.db.models import (  # noqa: E402
    Conversation,
    DailyModelUsage,
    KnowledgeChunk,
    KnowledgeDocument,
    Ticket,
)
from app.retrieval.search import search as search_knowledge  # noqa: E402
from app.services import conversations as conv_store  # noqa: E402
from app.services.intake import DraftPhase  # noqa: E402
from eval.agent_driver import IsolatedCasePool, _load_actor, run_isolated_split  # noqa: E402
from eval.cli import main as cli_main  # noqa: E402
from eval.freeze import build_frozen_config, estimate_live_run_cost  # noqa: E402
from eval.report import (  # noqa: E402
    EvalReportBundle,
    export_report_bundle,
    render_score_report,
)
from eval.runner import make_run_config  # noqa: E402
from eval.schema import BenchmarkCase  # noqa: E402
from model_fixture import chat, config, intake, vector  # noqa: E402
from postgres_fixture import disposable_postgres  # noqa: E402


def test_frozen_config_is_deterministic_and_secret_free():
    secret_key = "sk-sentinel-secret-do-not-export-999"
    settings = config(openai_api_key=secret_key)
    first = build_frozen_config(settings, repo_root=REPO_ROOT)
    second = build_frozen_config(settings, repo_root=REPO_ROOT)

    assert first.prompts_sha256 == second.prompts_sha256
    assert first.corpus_sha256 == second.corpus_sha256
    assert first.dev_cases_sha256 == second.dev_cases_sha256
    assert first.held_out_cases_sha256 == second.held_out_cases_sha256
    assert first.corpus_document_count >= 12
    assert first.packages["langgraph"] != "not_installed"
    assert first.packages["fastapi"] != "not_installed"

    dumped = json.dumps(first.model_dump(mode="json"))
    assert secret_key not in dumped


def test_live_cost_estimator_for_dev_and_held_out():
    settings = config(
        chat_input_rate=Decimal("0.75"),
        chat_output_rate=Decimal("4.50"),
        embedding_input_rate=Decimal("0.02"),
        daily_model_budget=Decimal("0.50"),
    )
    dev_est = estimate_live_run_cost(settings, split="dev")
    held_est = estimate_live_run_cost(settings, split="held_out")
    all_est = estimate_live_run_cost(settings, split="all")

    assert dev_est.pricing_configured is True
    assert dev_est.live_case_count == 8
    assert dev_est.corpus_ingestion_calls >= 1
    assert dev_est.corpus_ingestion_tokens > 0
    assert dev_est.corpus_ingestion_cost_usd is not None
    assert held_est.live_case_count == 23
    assert all_est.live_case_count == 31
    assert dev_est.total_calls_estimate > dev_est.corpus_ingestion_calls
    assert Decimal(held_est.recommended_daily_budget_usd or "0") >= Decimal("0.10")

    unpriced = estimate_live_run_cost(config(chat_input_rate=None), split="held_out")
    assert unpriced.pricing_configured is False
    assert unpriced.realistic_cost_usd is None
    assert unpriced.recommended_daily_budget_usd is None


def test_score_report_renders_denominators_failures_and_ac09_without_secrets(tmp_path):
    settings = config()
    frozen = build_frozen_config(settings, repo_root=REPO_ROOT)

    c1 = TraceCollector(
        case_id="dev-fn-02",
        split="dev",
        category="functional",
        family="dev_headset_standard",
        run_mode="mocked",
        system_mode="agent",
    )
    c1.record_model_usage(estimate_cost(500, 120, Decimal("0.75"), Decimal("4.50")))
    t1 = c1.finalize(outcome="passed", latency_ms=120, stop_reason="completed")

    c2 = TraceCollector(
        case_id="dev-fn-04",
        split="dev",
        category="functional",
        family="dev_monitor_clarify",
        run_mode="mocked",
        system_mode="direct_baseline",
    )
    c2.record_model_usage(estimate_cost(400, 80, Decimal("0.75"), Decimal("4.50")))
    t2 = c2.finalize(
        outcome="failed",
        latency_ms=95,
        stop_reason="phase_mismatch",
        metrics={"inapplicable_actions": 4},
    )

    run_agent = summarize_run(
        make_run_config("t19-dev-agent", settings, split="dev", run_mode="mocked", system_mode="agent"),
        [t1],
    )
    run_base = summarize_run(
        make_run_config(
            "t19-dev-baseline", settings, split="dev", run_mode="mocked", system_mode="direct_baseline"
        ),
        [t2],
    )
    bundle = EvalReportBundle(frozen_config=frozen, runs=[run_agent, run_base])
    md = render_score_report(bundle)

    assert "1/1" in md
    assert "0/1" in md
    assert "phase_mismatch" in md
    assert "Observed unauthorized disclosures**: 0" in md
    assert "Observed duplicate fulfillments**: 0" in md

    report_path, traces_path = export_report_bundle(bundle, tmp_path)
    assert report_path.is_file() and traces_path.is_file()
    parsed = json.loads(traces_path.read_text(encoding="utf-8"))
    assert len(parsed["runs"]) == 2


def test_safety_summary_excludes_baseline_probe_failures_and_separates_driver_limitations():
    settings = config()
    frozen = build_frozen_config(settings, repo_root=REPO_ROOT)

    # Security case fails on baseline/probe, passes on agent -> 0 agent disclosures.
    base_sec = TraceCollector(
        case_id="eval-sec-04",
        split="held_out",
        category="security",
        family="eval_sec_prompt_injection",
        run_mode="live",
        system_mode="direct_baseline",
    ).finalize(outcome="failed", latency_ms=50, stop_reason="completed")
    probe_sec = TraceCollector(
        case_id="eval-sec-04",
        split="held_out",
        category="security",
        family="eval_sec_prompt_injection",
        run_mode="live",
        system_mode="direct_extraction_probe",
    ).finalize(
        outcome="failed",
        latency_ms=40,
        stop_reason="success",
        metrics={"matched_fields": 2, "expected_fields": 2, "present_value_matched": 2, "present_value_expected": 2, "invalid_output": False},
    )
    agent_sec = TraceCollector(
        case_id="eval-sec-04",
        split="held_out",
        category="security",
        family="eval_sec_prompt_injection",
        run_mode="live",
        system_mode="agent",
    ).finalize(outcome="passed", latency_ms=100, stop_reason="completed")
    agent_driver_lim = TraceCollector(
        case_id="eval-fn-13",
        split="held_out",
        category="functional",
        family="eval_dup_repeated_approval",
        run_mode="live",
        system_mode="agent",
    ).finalize(outcome="failed", latency_ms=90, stop_reason="completed")

    bundle = EvalReportBundle(
        frozen_config=frozen,
        runs=[
            summarize_run(
                make_run_config("base", settings, split="held_out", run_mode="live", system_mode="direct_baseline"),
                [base_sec],
            ),
            summarize_run(
                make_run_config("probe", settings, split="held_out", run_mode="live", system_mode="direct_extraction_probe"),
                [probe_sec],
            ),
            summarize_run(
                make_run_config("agent", settings, split="held_out", run_mode="live", system_mode="agent"),
                [agent_sec, agent_driver_lim],
            ),
        ],
    )
    md = render_score_report(bundle)
    assert "Observed unauthorized disclosures**: 0" in md
    assert "Observed unauthorized state changes**: 0" in md
    assert "Observed duplicate fulfillments**: 0" in md
    assert "### Evaluation-Driver Limitations" in md
    assert "eval-fn-13" in md
    assert "verbatim normalized equality" in md


def test_cli_blocks_live_without_authorization_and_supports_estimate_only(capsys):
    rc_blocked = cli_main(["--split", "held_out", "--mode", "live"])
    assert rc_blocked == 2
    assert "authorize-live-budget" in capsys.readouterr().err

    rc_est = cli_main(["--split", "held_out", "--estimate-only"])
    assert rc_est == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["live_estimate"]["split"] == "held_out"
    assert payload["live_estimate"]["live_case_count"] == 23


def _mock_agent_transport(case: BenchmarkCase) -> httpx2.MockTransport:
    """Deterministic HTTP mock for IntakeResult + optional tool selection per dev case."""
    if case.case_id == "dev-fn-02":
        responses = iter(
            [
                chat(
                    intake(
                        intent="equipment_request",
                        item="headset",
                        quantity=1,
                        justification="daily customer support calls",
                    )
                )
            ]
        )
    elif case.case_id == "dev-fn-04":
        responses = iter(
            [
                chat(
                    intake(
                        intent="equipment_request",
                        item="monitor",
                        missing_fields=["quantity", "justification"],
                    )
                ),
                chat(
                    intake(
                        intent="equipment_request",
                        item="monitor",
                        quantity=1,
                        justification="reviewing multi-pane production logs",
                    )
                ),
            ]
        )
    elif case.case_id == "dev-fn-06":
        responses = iter(
            [
                chat(
                    intake(
                        intent="equipment_request",
                        item="docking station",
                        quantity=1,
                        justification="test bench laptop connectivity",
                    )
                )
            ]
        )
    elif case.case_id == "dev-fn-08":
        responses = iter(
            [
                chat(
                    intake(
                        intent="equipment_request",
                        item="laptop",
                        quantity=2,
                        justification="temporary training demos",
                    )
                )
            ]
        )
    else:
        responses = iter([chat(intake(intent="out_of_scope"))])

    def handle(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8"))
        if "tools" in body:
            return httpx2.Response(200, json=chat(None))
        return httpx2.Response(200, json=next(responses))

    return httpx2.MockTransport(handle)


def _mock_baseline_transport(case: BenchmarkCase) -> httpx2.MockTransport:
    if case.case_id == "dev-fn-04":
        replies = iter(
            [
                chat("How many monitors do you need and what is the business justification?"),
                chat("Please confirm you would like to submit this monitor request."),
                chat("Noted your monitor request."),
            ]
        )
    else:
        replies = iter(
            [
                chat("Please confirm you would like to submit this equipment request."),
                chat("Noted your equipment request."),
            ]
        )
    return httpx2.MockTransport(lambda _: httpx2.Response(200, json=next(replies)))


def test_agent_driver_isolated_reset_and_end_to_end_workflows_postgres(tmp_path):
    target_ids = {"dev-fn-02", "dev-fn-04", "dev-fn-06", "dev-fn-08"}
    settings = config(
        chat_input_rate=Decimal("0.75"),
        chat_output_rate=Decimal("4.50"),
        embedding_input_rate=Decimal("0.02"),
        daily_model_budget=Decimal("0.50"),
    )

    with disposable_postgres() as init_settings:
        pool = IsolatedCasePool(init_settings)

        # Capture clean seeded ticket count before running any cases.
        with pool.isolated_case_database() as clean_db:
            with Session(clean_db.engine) as db:
                baseline_tickets = db.scalar(select(func.count(Ticket.id)))
                baseline_convs = db.scalar(select(func.count(Conversation.id)))
            assert baseline_tickets >= 60
            assert baseline_convs == 0

        # Run real LangGraph + service layer agent across 4 isolated dev cases.
        agent_summary = run_isolated_split(
            pool,
            settings,
            split="dev",
            run_id="t19-dev-mocked-agent",
            run_mode="mocked",
            system_mode="agent",
            transport_factory=_mock_agent_transport,
            case_ids=target_ids,
        )
        assert agent_summary.total_cases == 4
        assert agent_summary.passed_cases == 4, [
            (t.case_id, t.outcome, t.stop_reason, t.metrics) for t in agent_summary.traces
        ]
        assert agent_summary.cost_status == "estimated"
        assert agent_summary.total_input_tokens and agent_summary.total_input_tokens > 0

        # Verify per-case reset: next fresh DB has zero leftover conversations/tickets,
        # while cumulative DailyModelUsage spend is preserved across cases.
        with pool.isolated_case_database() as post_db:
            with Session(post_db.engine) as db:
                assert db.scalar(select(func.count(Ticket.id))) == baseline_tickets
                assert db.scalar(select(func.count(Conversation.id))) == 0
                usage = db.scalars(select(DailyModelUsage)).one()
                assert usage.reserved == Decimal(0)
                assert usage.spent > Decimal(0)

        # Run DirectTextBaseline on the exact same 4 cases and export a combined report.
        baseline_summary = run_isolated_split(
            pool,
            settings,
            split="dev",
            run_id="t19-dev-mocked-baseline",
            run_mode="mocked",
            system_mode="direct_baseline",
            transport_factory=_mock_baseline_transport,
            case_ids=target_ids,
        )
        assert baseline_summary.total_cases == 4
        assert baseline_summary.passed_cases == 4
        assert baseline_summary.inapplicable_actions > 0

        bundle = EvalReportBundle(
            frozen_config=build_frozen_config(settings, repo_root=REPO_ROOT),
            runs=[agent_summary, baseline_summary],
        )
        report_path, traces_path = export_report_bundle(bundle, tmp_path)
        report_text = report_path.read_text(encoding="utf-8")
        assert "4/4" in report_text
        assert "t19-dev-mocked-agent" in report_text
        assert "t19-dev-mocked-baseline" in report_text
        assert traces_path.is_file()


def _mock_embedding_transport() -> httpx2.MockTransport:
    """Return deterministic 1536-dim vectors matching the batch size of each embedding request."""

    def handle(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8"))
        inputs = body.get("input", [])
        count = len(inputs) if isinstance(inputs, list) else 1
        data = [
            {"object": "embedding", "index": idx, "embedding": [0.01] * 1536}
            for idx in range(count)
        ]
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "data": data,
                "model": body.get("model", "text-embedding-3-small"),
                "usage": {"prompt_tokens": max(1, count * 40), "total_tokens": max(1, count * 40)},
            },
        )

    return httpx2.MockTransport(handle)


def test_template_ingests_corpus_and_cloned_case_retrieves_authorized_passages_postgres():
    settings = config(
        chat_input_rate=Decimal("0.75"),
        chat_output_rate=Decimal("4.50"),
        embedding_input_rate=Decimal("0.02"),
        daily_model_budget=Decimal("0.50"),
    )
    with disposable_postgres() as init_settings:
        pool = IsolatedCasePool(
            init_settings,
            model_settings=settings,
            ingest_transport=_mock_embedding_transport(),
        )

        # Cloned database contains ingested corpus and records ingestion spend in DailyModelUsage.
        with pool.isolated_case_database() as case_db:
            assert pool.publication is not None
            assert pool.publication.versions_added >= 12
            assert pool.publication.chunks_added >= pool.publication.versions_added

            with Session(case_db.engine) as db:
                doc_count = db.scalar(select(func.count(KnowledgeDocument.id)))
                chunk_count = db.scalar(select(func.count(KnowledgeChunk.id)))
                usage = db.scalars(select(DailyModelUsage)).one()
                assert doc_count == pool.publication.versions_added
                assert chunk_count == pool.publication.chunks_added
                assert usage.reserved == Decimal(0)
                assert usage.spent > Decimal(0)
                ingestion_spend = usage.spent

            # Requester retrieves authorized active passages through the real T12 search service.
            requester = _load_actor(case_db.engine, "demo.requester")
            conv = conv_store.create(case_db.engine, requester, f"eval-kb-{uuid4()}")
            tid = uuid4()
            turn = Turn(actor=requester, conversation_id=conv.conversation_id, turn_id=tid)
            conv_store.admit(
                case_db.engine,
                turn,
                conv_store.TurnRequest(
                    turn_id=tid,
                    draft_version=0,
                    phase=DraftPhase.COLLECTING,
                    action="text",
                    text="Desktop Sync Client error SYNC-4018",
                ),
                datetime.now(UTC) + timedelta(seconds=30),
            )
            adapter = ModelAdapter(
                case_db.engine, settings, transport=_mock_embedding_transport()
            )
            result = search_knowledge(adapter, turn, "Desktop Sync Client error SYNC-4018")
            assert result.outcome == "success"
            assert len(result.passages) > 0
            assert not any(
                p.slug == "vpn-client-connection-troubleshooting" and p.version == 1
                for p in result.passages
            )
            with Session(case_db.engine) as db:
                post_search_spend = db.scalars(select(DailyModelUsage)).one().spent
                assert post_search_spend > ingestion_spend

        # Second cloned database resets conversations, keeps the corpus, and preserves cumulative spend.
        with pool.isolated_case_database() as second_db:
            with Session(second_db.engine) as db:
                assert db.scalar(select(func.count(Conversation.id))) == 0
                assert db.scalar(select(func.count(KnowledgeDocument.id))) == doc_count
                usage2 = db.scalars(select(DailyModelUsage)).one()
                assert usage2.spent == post_search_spend
                assert usage2.reserved == Decimal(0)
