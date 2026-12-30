"""Recover approval progress using committed T06 and T07 records."""

from asyncio import to_thread
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from threading import Event, Thread
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.approval import ApprovalState, advance, build_approval_graph
from app.ai.runtime import Busy, graph_lock, report
from app.db.connections import Database
from app.db.models import Approval, Revision, Ticket
from app.services.approvals import (
    repair_stale_route,
    resolve_eligible_approver,
    resolve_support_assignee,
)
from app.services.authorization import Conflict
from app.services.receipts import SYSTEM_PRINCIPAL, compute_input_digest, record_receipt


def _repair(db, ticket, approval, correlation_id):
    replacement = repair_stale_route(db, ticket, approval, correlation_id)
    if approval.invalidated_at:
        # The locked invalidation makes a retry on this approval a no-op.
        operation = "approval.repair"
        key = f"{ticket.id}/{approval.rev}/{approval.id}"
        record_receipt(
            db,
            principal_key=SYSTEM_PRINCIPAL,
            operation=operation,
            idempotency_key=key,
            input_digest=compute_input_digest(operation, {"scope": key}),
            resource_id=ticket.id,
            http_status=200,
            response_snapshot={
                "ticket_id": str(ticket.id),
                "approval_id": str(replacement) if replacement else None,
                "revision": approval.rev,
                "ticket_version": ticket.version,
                "result_code": "rerouted" if replacement else "needs_attention",
            },
        )
    return replacement


def _load(
    engine,
    approval_id: UUID,
    *,
    repair_id: UUID | None = None,
    consume: ApprovalState | None = None,
) -> ApprovalState | UUID | None:
    # Lock in decision order. Only the initial inspection can repair a stale route.
    with Session(engine) as db, db.begin():
        db.connection().exec_driver_sql("SET LOCAL statement_timeout = 3000")
        ticket = db.scalar(
            select(Ticket)
            .join(Approval, Approval.ticket_id == Ticket.id)
            .where(Approval.id == approval_id)
            .with_for_update(of=Ticket)
        )
        if not ticket:
            return None
        approval = db.get(Approval, approval_id, with_for_update=True)
        if (
            not approval
            or approval.ticket_id != ticket.id
            or approval.rev != ticket.current_rev
            or approval.invalidated_at
            or approval.workflow_consumed_at
            or approval.approver_id == ticket.requester_id
        ):
            return None

        if approval.decision == "rejected":
            # Reporting changes never reopen a terminal rejection.
            if ticket.status != "Rejected" or not approval.reason:
                return None
            phase = "rejected"
        elif (
            approval.decision == "approved"
            and ticket.category == "equipment"
            and ticket.fulfillment_started_at is not None
            and ticket.status in {"In progress", "Fulfilled", "Needs attention", "Failed"}
        ):
            # The guarded start proves the committed handoff. Consuming it is
            # bookkeeping even if today's approver, catalog or assignee changed.
            phase = "handed_off"
        else:
            revision = db.get(Revision, (ticket.id, approval.rev))
            if not revision:
                return None
            if resolve_eligible_approver(db, ticket, revision)[0] != approval.approver_id:
                return _repair(db, ticket, approval, repair_id) if repair_id else None
            if approval.decision == "pending":
                if ticket.status != "Pending approval":
                    return None
                phase = "pending"
            elif ticket.category == "access":
                if ticket.status != "Approved":
                    return None
                phase = "access_deferred"
            else:
                if (
                    ticket.category != "equipment"
                    or ticket.status
                    not in {"Approved", "In progress", "Fulfilled", "Needs attention", "Failed"}
                    or not ticket.support_id
                    or resolve_support_assignee(db, ticket)[0] != ticket.support_id
                ):
                    return None
                phase = "handed_off"
        state = ApprovalState(
            approval_id=str(approval.id),
            ticket_id=str(ticket.id),
            revision=approval.rev,
            phase=phase,
        )
        if state == consume and phase in {"rejected", "handed_off"}:
            approval.workflow_consumed_at = datetime.now(UTC)
        return state


class ApprovalRecovery:
    def __init__(self, database: Database):
        self.database = database
        self.cursor = None

    def reconcile(self, approval_id: UUID, correlation_id: UUID | None = None) -> UUID | None:
        engine = self.database.engine
        with graph_lock(self.database, f"approval/{approval_id}") as config:
            current = _load(engine, approval_id, repair_id=correlation_id or uuid4())
            if current is None or isinstance(current, UUID):
                return current
            graph = build_approval_graph(self.database.saver, lambda: _load(engine, approval_id))
            advance(graph, config, current)
            # advance verifies the durable terminal checkpoint before consumption.
            if current["phase"] in {"rejected", "handed_off"}:
                _load(engine, approval_id, consume=current)
            return None

    def handoff(self, approval_id: str | UUID, correlation_id: UUID):
        # The API has already committed. Its receipt survives any handoff failure.
        started = monotonic()
        try:
            replacement = self.reconcile(UUID(str(approval_id)), correlation_id)
            if replacement:
                # Release the original lock and slot before initializing the new wait.
                self.reconcile(replacement, correlation_id)
        except (Busy, Conflict):
            report("approval", "deferred", correlation_id, started)
        except Exception:  # noqa: BLE001 - keep driver and checkpoint payloads private
            report("approval", "handoff_failed", correlation_id, started)

    def scan(self, stop: Event | None = None):
        statement = (
            select(Approval.id)
            .join(Ticket, Ticket.id == Approval.ticket_id)
            .where(
                Approval.invalidated_at.is_(None),
                Approval.workflow_consumed_at.is_(None),
                Approval.rev == Ticket.current_rev,
            )
            .order_by(Approval.id)
            .limit(10)
        )
        if self.cursor:
            statement = statement.where(Approval.id > self.cursor)
        with self.database.engine.begin() as db:
            db.exec_driver_sql("SET LOCAL statement_timeout = 3000")
            ids = db.scalars(statement).all()
        self.cursor = ids[-1] if len(ids) == 10 else None
        for approval_id in ids:
            if stop and stop.is_set():
                break
            self.handoff(approval_id, uuid4())

    @asynccontextmanager
    async def running(self):
        stop, started = Event(), Event()

        def worker():
            while not stop.is_set():
                start = monotonic()
                try:
                    self.scan(stop)
                except Exception:  # noqa: BLE001 - retain API availability
                    report("approval", "scan_failed", uuid4(), start)
                started.set()
                stop.wait(15)

        thread = Thread(target=worker, name="approval-recovery", daemon=True)
        thread.start()
        try:
            await to_thread(started.wait, 3)
            yield
        finally:
            stop.set()
            await to_thread(thread.join)
