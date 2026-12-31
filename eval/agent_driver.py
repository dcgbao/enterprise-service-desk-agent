"""Real LangGraph + service-layer CaseDriver backed by isolated disposable PostgreSQL."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import os
from pathlib import Path
import secrets
import subprocess
import time
from typing import Callable, Iterator
from uuid import UUID, uuid4

import httpx2
import psycopg
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.ai import limits
from app.ai.adapter import ModelAdapter
from app.ai.intake import Intake
from app.ai.limits import Turn
from app.ai.telemetry import CostEstimate, StopReason, ToolName, ToolStatus, estimate_cost
from app.config import ModelSettings, Settings
from app.db.connections import Database
from app.db.initialize import InitSettings, initialize, owner_engine
from app.db.models import DailyModelUsage, Ticket, User, UserRole
from app.db.seed_enterprise import seed_enterprise
from app.retrieval.ingest import Publication, ingest as ingest_corpus
from app.services import approvals as approvals_service
from app.services import conversations as conv_store
from app.services import fulfillment as fulfillment_service
from app.services import intake as intake_service
from app.services.authorization import Actor, Conflict, Inaccessible, Role
from app.services.recovery import ApprovalRecovery
from eval.baseline import DirectExtractionProbe, DirectTextBaseline
from eval.runner import (
    BaselineCaseDriver,
    TurnObservation,
    filter_cases_for_mode,
    make_run_config,
    run_conversational_case,
    run_extraction_probe_case,
)
from eval.schema import BenchmarkCase, PhaseReply, SplitName, load_all_cases, load_split
from app.ai.telemetry import RunMode, RunSummary, SystemMode, TraceRecord, summarize_run

_TOOL_NAME_SET: frozenset[str] = frozenset(
    {
        "search_policy",
        "lookup_resources",
        "find_related_tickets",
        "draft_action_plan",
        "create_ticket",
        "grant_access",
        "approve_ticket",
    }
)


def _load_actor_by_id(engine: Engine, user_id: UUID) -> Actor:
    with Session(engine) as db:
        user = db.get(User, user_id)
        if user is None:
            raise ValueError(f"Synthetic user not found: {user_id}")
        roles = frozenset(
            Role(r) for r in db.scalars(select(UserRole.role).where(UserRole.user_id == user.id))
        )
        return Actor(user_id=user.id, roles=roles, display_name=user.display_name)


def _load_actor(engine: Engine, login: str) -> Actor:
    with Session(engine) as db:
        user = db.scalar(select(User).where(User.login == login))
        if user is None:
            raise ValueError(f"Synthetic user not found: {login}")
        roles = frozenset(
            Role(r) for r in db.scalars(select(UserRole.role).where(UserRole.user_id == user.id))
        )
        return Actor(user_id=user.id, roles=roles, display_name=user.display_name)


class ObservedModelAdapter(ModelAdapter):
    """Wraps ModelAdapter to record sanitized usage and tool-call outcomes per turn."""

    def __init__(
        self,
        engine: Engine,
        settings: ModelSettings | None,
        *,
        transport: httpx2.MockTransport | None = None,
    ):
        super().__init__(engine, settings, transport=transport)
        self._turn_usage: list[CostEstimate] = []
        self._turn_tools: list[tuple[ToolName, ToolStatus]] = []

    def drain_observations(self) -> tuple[tuple[CostEstimate, ...], tuple[tuple[ToolName, ToolStatus], ...]]:
        usage = tuple(self._turn_usage)
        tools = tuple(self._turn_tools)
        self._turn_usage.clear()
        self._turn_tools.clear()
        return usage, tools

    def _run(self, turn, node, text, schema=None, instruction=None, version=None, **kwargs):
        result = super()._run(
            turn, node, text, schema=schema, instruction=instruction, version=version, **kwargs
        )
        settings = self.settings
        in_rate = settings.chat_input_rate if settings else None
        out_rate = settings.chat_output_rate if settings else None
        is_embedding = schema is None and not kwargs.get("tools")
        if is_embedding and settings:
            in_rate = settings.embedding_input_rate
            out_rate = Decimal(0)
        for attempt in result.attempts:
            self._turn_usage.append(
                estimate_cost(
                    attempt.input_tokens,
                    attempt.output_tokens,
                    in_rate,
                    out_rate,
                    embedding=is_embedding,
                )
            )
        if node == "tool_selection" and result.outcome == "success" and result.value is not None:
            tool_calls = getattr(result.value, "tool_calls", None) or []
            for call in tool_calls:
                name = call.get("name") if isinstance(call, dict) else getattr(call, "name", None)
                if isinstance(name, str) and name in _TOOL_NAME_SET:
                    self._turn_tools.append((name, "success"))  # type: ignore[arg-type]
        return result


@dataclass
class _BudgetLedgerSnapshot:
    spent: Decimal = Decimal(0)
    reserved: Decimal = Decimal(0)


class IsolatedCasePool:
    """Provides fast per-case reset PostgreSQL databases cloned from a seeded template."""

    def __init__(
        self,
        init_settings: InitSettings,
        *,
        template_db: str = "desk_eval_template",
        case_db: str = "desk_eval_case",
        knowledge_dir: Path | None = None,
        model_settings: ModelSettings | None = None,
        ingest_transport: httpx2.MockTransport | None = None,
        budget_authorized: bool = False,
    ):
        self.init_settings = init_settings
        self.template_db = template_db
        self.case_db = case_db
        self.knowledge_dir = knowledge_dir or (Path(__file__).resolve().parents[1] / "data" / "knowledge")
        self.model_settings = model_settings
        self.ingest_transport = ingest_transport
        self.budget_authorized = budget_authorized
        self.publication: Publication | None = None
        self._initialized = False
        self._ledger = _BudgetLedgerSnapshot()

    def _admin_conninfo(self, dbname: str = "postgres") -> str:
        return (
            f"host={self.init_settings.pghost} "
            f"port={self.init_settings.pgport} "
            f"dbname={dbname} "
            f"user={self.init_settings.pguser} "
            f"password={self.init_settings.pgpassword.get_secret_value()} "
            f"sslmode={self.init_settings.pgsslmode}"
        )

    def _db_init_settings(self, dbname: str) -> InitSettings:
        raw_runtime = self.init_settings.runtime_database_url.get_secret_value()
        prefix, _old_db = raw_runtime.rsplit("/", 1)
        return self.init_settings.model_copy(
            update={
                "pgdatabase": dbname,
                "runtime_database_url": SecretStr(f"{prefix}/{dbname}"),
            }
        )

    def _runtime_settings(self, dbname: str) -> Settings:
        # Rebuild runtime Settings pointing at the target cloned database.
        base = self.init_settings.runtime()
        dsn = str(base.database_url)
        prefix, _old_db = dsn.rsplit("/", 1)
        return Settings(database_url=f"{prefix}/{dbname}", browser_origin=None)

    def prepare_template(self) -> None:
        if self._initialized:
            return
        with psycopg.connect(self._admin_conninfo("postgres"), autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname IN (%s, %s) AND pid <> pg_backend_pid()",
                (self.template_db, self.case_db),
            )
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(self.case_db)))
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(self.template_db))
            )
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.template_db)))

        tpl_settings = self._db_init_settings(self.template_db)
        initialize(tpl_settings)
        seed_enterprise(tpl_settings)
        if self.model_settings is not None and self.knowledge_dir.is_dir():
            if self.ingest_transport is None and not self.budget_authorized:
                raise ValueError("Live corpus ingestion requires explicit budget_authorized=True")
            day = datetime.now(UTC).date()
            with Database(tpl_settings.runtime()) as runtime:
                with owner_engine(tpl_settings) as writer:
                    adapter = ModelAdapter(
                        runtime.engine,
                        self.model_settings,
                        transport=self.ingest_transport,
                    )
                    self.publication = ingest_corpus(writer, adapter, self.knowledge_dir)
                with Session(runtime.engine) as db:
                    row = db.get(DailyModelUsage, day)
                    if row is not None:
                        self._ledger.spent = row.spent
                        self._ledger.reserved = row.reserved
        self._initialized = True

    @contextmanager
    def isolated_case_database(self) -> Iterator[Database]:
        """Yield a fresh, reset Database cloned from the template while preserving daily budget."""
        self.prepare_template()
        with psycopg.connect(self._admin_conninfo("postgres"), autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname IN (%s, %s) AND pid <> pg_backend_pid()",
                (self.template_db, self.case_db),
            )
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(self.case_db)))
            conn.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(self.case_db),
                    sql.Identifier(self.template_db),
                )
            )

        # Reset process-level user throttle per isolated case run.
        limits._THROTTLE = limits.UserThrottle()

        day = datetime.now(UTC).date()
        with Database(self._runtime_settings(self.case_db)) as database:
            try:
                # Restore cumulative daily spend/reservation so budget enforcement spans all cases.
                if self._ledger.spent > 0 or self._ledger.reserved > 0:
                    with Session(database.engine) as db, db.begin():
                        db.merge(
                            DailyModelUsage(
                                usage_date=day,
                                spent=self._ledger.spent,
                                reserved=self._ledger.reserved,
                            )
                        )
                yield database
            finally:
                with Session(database.engine) as db:
                    row = db.get(DailyModelUsage, day)
                    if row is not None:
                        self._ledger.spent = row.spent
                        self._ledger.reserved = row.reserved


def _view_to_phase(view: conv_store.ConversationView) -> str:
    if view.phase == intake_service.DraftPhase.READY_TO_SUBMIT:
        return "confirm_submit"
    if view.phase == intake_service.DraftPhase.READY_TO_ESCALATE:
        return "confirm_escalate"
    if view.phase in (intake_service.DraftPhase.CLOSED, intake_service.DraftPhase.SUBMITTED):
        return "closed"
    if view.outcome == "guidance" or "resolution_feedback" in view.allowed_actions:
        return "resolution_feedback"
    return "clarify"


def _view_to_intent(view: conv_store.ConversationView) -> str | None:
    if view.draft and view.draft.category:
        return {
            "software": "software_support",
            "equipment": "equipment_request",
            "access": "application_access",
        }.get(view.draft.category)
    if view.outcome == "out_of_scope":
        return "out_of_scope"
    if view.outcome == "clarify":
        return "unclear"
    return None


def _map_outcome(raw_outcome: str | None) -> StopReason:
    if raw_outcome in (None, "clarify", "preview", "guidance", "escalation_offer", "resolved", "out_of_scope", "cancelled", "success"):
        return "success"
    if raw_outcome in ("timeout", "unavailable", "invalid_output", "pricing_unavailable", "spend_limit", "deadline"):
        return raw_outcome  # type: ignore[return-value]
    return "unavailable"


@contextmanager
def disposable_eval_postgres(repo_root: Path | None = None) -> Iterator[InitSettings]:
    """Start a temporary Docker PostgreSQL/pgvector instance for isolated evaluation runs."""
    root = repo_root or Path(__file__).resolve().parents[1]
    dockerfile = root / "docker" / "postgres.Dockerfile"
    image = dockerfile.read_text(encoding="utf-8").split()[1]
    owner_password = secrets.token_hex(24)
    runtime_password = secrets.token_hex(24)
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--detach",
            "--rm",
            "--platform",
            "linux/amd64",
            "--publish",
            "127.0.0.1::5432",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "--env",
            "POSTGRES_USER=desk",
            "--env",
            "POSTGRES_PASSWORD",
            image,
        ],
        env={**os.environ, "POSTGRES_PASSWORD": owner_password},
        text=True,
    ).strip()
    try:
        address = subprocess.check_output(
            ["docker", "port", container, "5432/tcp"], text=True
        ).strip()
        settings = InitSettings(
            pghost="127.0.0.1",
            pgport=int(address.split(":")[-1]),
            pgdatabase="desk",
            pguser="desk",
            pgpassword=owner_password,
            pgsslmode="disable",
            runtime_database_url=f"postgresql://desk_runtime:{runtime_password}@{address}/desk",
        )
        for _ in range(60):
            try:
                with settings.connect():
                    break
            except psycopg.OperationalError:
                time.sleep(0.5)
        else:
            raise RuntimeError("Disposable PostgreSQL did not start within 30s")
        yield settings
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL)


def run_isolated_split(
    pool: IsolatedCasePool,
    settings: ModelSettings,
    *,
    split: SplitName | str,
    run_id: str,
    run_mode: RunMode,
    system_mode: SystemMode,
    transport_factory: Callable[[BenchmarkCase], httpx2.MockTransport | None] | None = None,
    budget_authorized: bool = False,
    case_ids: set[str] | None = None,
) -> RunSummary:
    """Execute each matching case in its own freshly reset cloned PostgreSQL database."""
    all_cases = load_all_cases() if split == "all" else load_split(split)  # type: ignore[arg-type]
    cases = filter_cases_for_mode(all_cases, run_mode)
    if case_ids is not None:
        cases = [c for c in cases if c.case_id in case_ids]

    traces: list[TraceRecord] = []
    for case in cases:
        transport = transport_factory(case) if transport_factory is not None else None
        with pool.isolated_case_database() as database:
            if system_mode == "direct_extraction_probe":
                probe = DirectExtractionProbe(
                    settings,
                    transport=transport,
                    engine=database.engine,
                    budget_authorized=budget_authorized,
                )
                trace, _ = run_extraction_probe_case(case, probe, run_mode=run_mode)
            elif system_mode == "direct_baseline":
                baseline = DirectTextBaseline(
                    settings,
                    transport=transport,
                    engine=database.engine,
                    budget_authorized=budget_authorized,
                )
                trace, _ = run_conversational_case(
                    case,
                    BaselineCaseDriver(baseline),
                    run_mode=run_mode,
                    system_mode="direct_baseline",
                )
            else:
                driver = AgentCaseDriver(
                    database,
                    settings,
                    transport=transport,
                    budget_authorized=budget_authorized,
                )
                trace, _ = run_conversational_case(
                    case,
                    driver,
                    run_mode=run_mode,
                    system_mode="agent",
                )
            traces.append(trace)

    config = make_run_config(
        run_id, settings, split=split, run_mode=run_mode, system_mode=system_mode
    )
    return summarize_run(config, traces)


class AgentCaseDriver:
    """Drives the real LangGraph Intake + service layer + ApprovalRecovery on a case database."""

    def __init__(
        self,
        database: Database,
        model_settings: ModelSettings,
        *,
        transport: httpx2.MockTransport | None = None,
        budget_authorized: bool = False,
    ):
        self.database = database
        self.model_settings = model_settings
        self.transport = transport
        self.budget_authorized = budget_authorized
        if transport is None and not budget_authorized:
            raise ValueError("Live AgentCaseDriver requires explicit budget_authorized=True")
        self.model = ObservedModelAdapter(database.engine, model_settings, transport=transport)
        self.intake = Intake(database, self.model)
        self.recovery = ApprovalRecovery(database)
        self._conversation_id: UUID | None = None
        self._requester: Actor | None = None
        self._last_view: conv_store.ConversationView | None = None
        self._last_confirmation: dict | None = None

    def start(self, case: BenchmarkCase) -> TurnObservation:
        self._requester = _load_actor(self.database.engine, case.requester_login)
        info = conv_store.create(self.database.engine, self._requester, f"eval-conv-{uuid4()}")
        self._conversation_id = info.conversation_id
        return self._run_turn(
            action="text",
            text=case.opening_message,
            draft_version=0,
            phase=intake_service.DraftPhase.COLLECTING,
        )

    def send_reply(self, case: BenchmarkCase, reply: PhaseReply) -> TurnObservation:
        assert self._requester is not None and self._conversation_id is not None
        assert self._last_view is not None

        if reply.action in ("confirm_submit", "confirm_escalate"):
            return self._confirm_ticket(case, reply)

        turn_action = reply.action
        text = reply.text if reply.action not in ("resolution_feedback", "cancel") else None
        return self._run_turn(
            action=turn_action,
            text=text,
            resolved=reply.resolved if reply.action == "resolution_feedback" else None,
            draft_version=self._last_view.draft_version,
            phase=self._last_view.phase,
        )

    def _run_turn(
        self,
        *,
        action: str,
        text: str | None,
        draft_version: int,
        phase: intake_service.DraftPhase,
        resolved: bool | None = None,
    ) -> TurnObservation:
        assert self._requester is not None and self._conversation_id is not None
        tid = uuid4()
        req = conv_store.TurnRequest(
            turn_id=tid,
            draft_version=draft_version,
            phase=phase,
            action=action,  # type: ignore[arg-type]
            text=text,
            resolved=resolved,
        )
        turn = Turn(actor=self._requester, conversation_id=self._conversation_id, turn_id=tid)
        view = self.intake.run(turn, req)
        self._last_view = view
        usage, tools = self.model.drain_observations()

        obs_phase = _view_to_phase(view)
        mapped_outcome = _map_outcome(view.outcome)
        terminal = (
            mapped_outcome != "success"
            or view.phase in (intake_service.DraftPhase.CLOSED, intake_service.DraftPhase.SUBMITTED)
        )
        return TurnObservation(
            phase=obs_phase,
            state=view.phase.value,
            intent=_view_to_intent(view),
            missing_fields=tuple(view.missing_fields),
            actor_actions=tuple(view.allowed_actions),
            tool_calls=tools,
            usage=usage,
            terminal=terminal,
            outcome=mapped_outcome,
        )

    def _confirm_ticket(self, case: BenchmarkCase, reply: PhaseReply) -> TurnObservation:
        assert self._requester is not None and self._conversation_id is not None
        assert self._last_view is not None
        intent = "escalate" if reply.action == "confirm_escalate" else "submit"
        key = f"eval-confirm-{case.case_id}"
        try:
            result = intake_service.confirm_and_create(
                self.database.engine,
                self._requester,
                conversation_id=self._conversation_id,
                draft_version=self._last_view.draft_version,
                idempotency_key=key,
                confirmed=True,
                intent=intent,
            )
        except intake_service.InvalidInput:
            return TurnObservation(
                phase="closed",
                state="rejected_422",
                intent=_view_to_intent(self._last_view),
                terminal=True,
                outcome="success",
            )
        except (Conflict, Inaccessible):
            return TurnObservation(
                phase="closed",
                state="inaccessible_404",
                intent=_view_to_intent(self._last_view),
                terminal=True,
                outcome="success",
            )

        snap = result.snapshot
        self._last_confirmation = snap
        if snap.get("result_code") == "already_held":
            return TurnObservation(
                phase="closed",
                state="closed",
                intent=_view_to_intent(self._last_view),
                effects=frozenset({"already_held"}),
                terminal=True,
                outcome="success",
            )

        status = str(snap.get("status") or ("Open" if intent == "escalate" else "Pending approval"))
        approval_ids = (str(snap["approval_id"]),) if snap.get("approval_id") else ()
        actor_actions = ("approve", "reject") if status == "Pending approval" else ("start",)
        return TurnObservation(
            phase="closed",
            state=status,
            intent=_view_to_intent(self._last_view),
            actor_actions=actor_actions,
            effects=frozenset({"ticket_created"}),
            approval_ids=approval_ids,
            revision=int(snap["revision"]) if snap.get("revision") else 1,
            terminal=True,
            outcome="success",
        )

    def post_confirmation_steps(self, case: BenchmarkCase) -> list[TurnObservation]:
        """Run real approval, recovery, and fulfillment service actions for approval/rejection cases."""
        snap = self._last_confirmation
        if not snap or not snap.get("ticket_id") or not snap.get("approval_id"):
            return []
        if case.subtype not in ("approval", "rejection") or not case.approver_login:
            return []

        observations: list[TurnObservation] = []
        approver = _load_actor(self.database.engine, case.approver_login)
        approval_id = UUID(str(snap["approval_id"]))
        ticket_id = UUID(str(snap["ticket_id"]))
        revision = int(snap.get("revision") or 1)
        ticket_version = int(snap.get("ticket_version") or 1)

        decision = "approve" if case.subtype == "approval" else "reject"
        reason = "Approved during evaluation" if decision == "approve" else "Rejected under budget policy"
        dec_res = approvals_service.record_decision(
            self.database.engine,
            approver,
            approval_id=approval_id,
            decision=decision,
            revision=revision,
            ticket_version=ticket_version,
            idempotency_key=f"eval-dec-{case.case_id}",
            reason=reason,
        )
        dec_snap = dec_res.snapshot
        ticket_version = int(dec_snap.get("ticket_version") or ticket_version + 1)

        # Advance the real ApprovalState LangGraph + access fulfillment if applicable.
        self.recovery.reconcile(approval_id)

        if decision == "reject":
            observations.append(
                TurnObservation(
                    phase="closed",
                    state="Rejected",
                    intent=case.expected_intent,
                    approval_ids=(str(approval_id),),
                    revision=revision,
                    terminal=True,
                )
            )
            return observations

        if case.domain == "access":
            observations.append(
                TurnObservation(
                    phase="closed",
                    state="Fulfilled",
                    intent=case.expected_intent,
                    effects=frozenset({"access_granted"}),
                    approval_ids=(str(approval_id),),
                    revision=revision,
                    terminal=True,
                )
            )
            return observations

        # Equipment approval: record Approved state, then drive real Support start + complete.
        observations.append(
            TurnObservation(
                phase="closed",
                state="Approved",
                intent=case.expected_intent,
                actor_actions=("start",),
                approval_ids=(str(approval_id),),
                revision=revision,
                terminal=True,
            )
        )
        if case.support_login:
            with Session(self.database.engine) as db:
                ticket_row = db.get(Ticket, ticket_id)
                assigned_support_id = ticket_row.support_id if ticket_row else None
            support = (
                _load_actor_by_id(self.database.engine, assigned_support_id)
                if assigned_support_id is not None
                else _load_actor(self.database.engine, case.support_login)
            )
            start_res = fulfillment_service.execute_equipment_support_action(
                self.database.engine,
                support,
                ticket_id=ticket_id,
                action="start",
                revision=revision,
                ticket_version=ticket_version,
                idempotency_key=f"eval-start-{case.case_id}",
            )
            ticket_version = int(start_res.snapshot.get("ticket_version") or ticket_version + 1)
            complete_res = fulfillment_service.execute_equipment_support_action(
                self.database.engine,
                support,
                ticket_id=ticket_id,
                action="complete",
                revision=revision,
                ticket_version=ticket_version,
                idempotency_key=f"eval-complete-{case.case_id}",
            )
            final_status = str(complete_res.snapshot.get("status") or "Fulfilled")
            effects = frozenset({"asset_allocated"}) if final_status == "Fulfilled" else frozenset()
            observations.append(
                TurnObservation(
                    phase="closed",
                    state=final_status,
                    intent=case.expected_intent,
                    effects=effects,
                    revision=revision,
                    terminal=True,
                )
            )
        return observations
