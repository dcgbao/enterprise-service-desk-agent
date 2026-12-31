"""Deterministic validator for T11 synthetic database fixtures and knowledge corpus."""

import argparse
from pathlib import Path
import re
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.initialize import InitSettings, owner_engine
from app.db.models import (
    AccessGrant,
    AccessRule,
    Application,
    Approval,
    Asset,
    EquipmentAllocation,
    EquipmentItem,
    Revision,
    Ticket,
    TicketEvent,
    User,
    UserRole,
)
from app.db.seed import ASSET, HEADSET, MANAGER, REQUESTER, SUPPORT
from app.db.seed_enterprise import (
    ACCESS_TICKETS,
    APPLICATION_SPECS,
    EQUIPMENT_SPECS,
    EQUIPMENT_TICKETS,
    seed_uuid,
)
from app.retrieval.corpus import KnowledgeDocMetadata, read_corpus
from app.services.priority import Priority, SLA_TARGETS, calculate_priority

MIN_USERS = 6
MIN_TICKETS = 60
MIN_KB_DOCUMENTS = 12
REQUIRED_CATEGORIES = frozenset({"software", "equipment", "access"})
REQUIRED_ROLES = frozenset({"requester", "support", "approver"})
PRIORITY_ROW_PATTERN = re.compile(
    r"^\|\s*(P[1-4])\s*\|[^|]+\|\s*(\d+)\s+hours?\s*\|\s*(\d+)\s+hours?\s*\|$",
    re.MULTILINE,
)

SEEDED_EQUIPMENT_BY_ID = {seed_uuid("ticket", spec.key): spec for spec in EQUIPMENT_TICKETS}
SEEDED_ACCESS_BY_ID = {seed_uuid("ticket", spec.key): spec for spec in ACCESS_TICKETS}


def validate_knowledge_corpus(knowledge_dir: Path) -> list[KnowledgeDocMetadata]:
    """Validate corpus size, metadata and alignment with the synthetic seed."""
    docs = read_corpus(knowledge_dir)
    active_count = sum(doc.active for doc in docs)
    if active_count < MIN_KB_DOCUMENTS:
        raise ValueError(
            f"Expected at least {MIN_KB_DOCUMENTS} active KB documents, found {active_count}"
        )

    docs_by_slug = {doc.slug: doc for doc in docs if doc.active}

    # Verify policy docs align with structured catalog items and access rules.
    eq_policy = docs_by_slug.get("equipment-request-and-fulfillment-policy")
    if eq_policy is None:
        raise ValueError("Missing active equipment-request-and-fulfillment-policy document")
    for item in EQUIPMENT_SPECS:
        if item.normalized_name not in eq_policy.body.lower():
            raise ValueError(
                f"Equipment policy does not mention catalog item {item.normalized_name!r}"
            )

    app_policy = docs_by_slug.get("application-access-and-department-policy")
    if app_policy is None:
        raise ValueError("Missing active application-access-and-department-policy document")
    for app in APPLICATION_SPECS:
        if app.name not in app_policy.body:
            raise ValueError(f"Access policy does not mention application {app.name!r}")
        if app.active:
            ro_list = ", ".join(sorted(app.read_only_departments))
            ed_list = ", ".join(sorted(app.edit_departments))
            expected_row = f"| {app.name} | {ro_list} | {ed_list} |"
            if expected_row not in app_policy.body:
                raise ValueError(
                    f"Access policy table row mismatch for {app.name!r}: expected {expected_row!r}"
                )

    priority_policy = docs_by_slug.get("priority-and-sla-target-policy")
    if priority_policy is None:
        raise ValueError("Missing active priority-and-sla-target-policy document")
    parsed_sla: dict[str, tuple[int, int]] = {}
    for match in PRIORITY_ROW_PATTERN.finditer(priority_policy.body):
        prio_label, resp_hours, disp_hours = match.group(1), int(match.group(2)), int(match.group(3))
        if prio_label in parsed_sla:
            raise ValueError(f"Duplicate SLA row for {prio_label} in priority policy")
        parsed_sla[prio_label] = (resp_hours, disp_hours)
    for priority in (Priority.P1, Priority.P2, Priority.P3, Priority.P4):
        if priority.value not in parsed_sla:
            raise ValueError(f"Priority policy missing SLA table row for {priority.value}")
        resp_td, disp_td = SLA_TARGETS[priority]
        expected_pair = (
            int(resp_td.total_seconds() // 3600),
            int(disp_td.total_seconds() // 3600),
        )
        actual_pair = parsed_sla[priority.value]
        if actual_pair != expected_pair:
            raise ValueError(
                f"Priority policy SLA mismatch for {priority.value}: "
                f"expected {expected_pair[0]}h / {expected_pair[1]}h, "
                f"found {actual_pair[0]}h / {actual_pair[1]}h"
            )

    return docs


def _validate_fulfilled_access_ticket(
    ticket: Ticket,
    current_rev: Revision,
    grant: AccessGrant | None,
    grants_by_ticket: dict,
    ticket_events: list[TicketEvent],
) -> str | None:
    """Require auditable fulfillment/reconciliation evidence for Fulfilled access tickets."""
    outcome_events = [
        ev
        for ev in ticket_events
        if ev.rev == ticket.current_rev
        and ev.action in {"fulfilled", "reconciled"}
        and ev.to_status == "Fulfilled"
    ]
    if not outcome_events:
        return (
            f"Fulfilled access ticket {ticket.id} missing recorded "
            f"'fulfilled' or 'reconciled' outcome event on revision {ticket.current_rev}"
        )

    if grant is not None:
        if (
            grant.rev != ticket.current_rev
            or grant.requester_id != ticket.requester_id
            or grant.app_id != current_rev.app_id
            or grant.level != current_rev.level
        ):
            return f"Fulfilled access ticket {ticket.id} grant does not match current revision"
        return None

    # No direct grant row under this ticket: only an explicitly recorded already-held
    # outcome backed by a verified matching source grant satisfies the contract.
    for ev in outcome_events:
        details = ev.audit_details if isinstance(ev.audit_details, dict) else {}
        outcome = details.get("outcome") or details.get("result_code")
        source_raw = details.get("source_ticket_id")
        if outcome != "already_held" or not isinstance(source_raw, str):
            continue
        try:
            source_ticket_id = UUID(source_raw)
        except ValueError:
            continue
        if source_ticket_id == ticket.id:
            continue
        source_grant = grants_by_ticket.get(source_ticket_id)
        if (
            source_grant is not None
            and source_grant.requester_id == ticket.requester_id
            and source_grant.app_id == current_rev.app_id
            and source_grant.level == current_rev.level
            and source_grant.granted_at <= ev.occurred_at
        ):
            return None

    return (
        f"Fulfilled access ticket {ticket.id} has no direct access_grant and no "
        "verified already_held outcome referencing a matching source grant"
    )


def validate_database_seed(settings: InitSettings) -> dict[str, int]:
    """Validate relational, business, and orchestration invariants on seeded PostgreSQL."""
    errors: list[str] = []

    with owner_engine(settings) as engine, Session(engine) as db:
        users = {u.id: u for u in db.scalars(select(User)).all()}
        roles_by_user: dict = {uid: set() for uid in users}
        for ur in db.scalars(select(UserRole)).all():
            roles_by_user.setdefault(ur.user_id, set()).add(ur.role)

        # 1. Minimum user counts, preserved T03 accounts, roles, and overlapping roles.
        if len(users) < MIN_USERS:
            errors.append(f"Expected >= {MIN_USERS} users, found {len(users)}")
        for preserved_id, expected_login in (
            (REQUESTER, "demo.requester"),
            (MANAGER, "demo.manager"),
            (SUPPORT, "demo.support"),
        ):
            user = users.get(preserved_id)
            if not user or user.login != expected_login:
                errors.append(f"Missing or altered T03 user {expected_login}")
        all_roles = {r for roles in roles_by_user.values() for r in roles}
        if all_roles != REQUIRED_ROLES:
            errors.append(f"Expected roles {sorted(REQUIRED_ROLES)}, found {sorted(all_roles)}")
        if not any(len(roles) >= 2 for roles in roles_by_user.values()):
            errors.append("Expected at least one user with overlapping system roles")

        # 2. Equipment items and assets (including T03 HEADSET & ASSET).
        items = {item.id: item for item in db.scalars(select(EquipmentItem)).all()}
        assets = {asset.id: asset for asset in db.scalars(select(Asset)).all()}
        allocations = db.scalars(select(EquipmentAllocation)).all()
        if HEADSET not in items or ASSET not in assets:
            errors.append("Missing preserved T03 headset item or DEMO-HEADSET-001 asset")
        allocated_asset_ids = {alloc.asset_id for alloc in allocations}
        available_assets = set(assets) - allocated_asset_ids
        if not allocated_asset_ids or not available_assets:
            errors.append("Expected both allocated and available equipment assets")

        # 3. Applications, access rules, and access grants.
        apps = {app.id: app for app in db.scalars(select(Application)).all()}
        rules = {
            (r.app_id, r.level, r.department) for r in db.scalars(select(AccessRule)).all()
        }
        grants = db.scalars(select(AccessGrant)).all()
        if len(apps) < 2 or not rules or not grants:
            errors.append("Expected populated applications, access_rules, and access_grants")

        # 4. Tickets, revisions, approvals, allocations, grants, and events.
        tickets = db.scalars(select(Ticket)).all()
        if len(tickets) < MIN_TICKETS:
            errors.append(f"Expected >= {MIN_TICKETS} tickets, found {len(tickets)}")

        categories = {t.category for t in tickets}
        if categories != REQUIRED_CATEGORIES:
            errors.append(
                f"Expected categories {sorted(REQUIRED_CATEGORIES)}, found {sorted(categories)}"
            )

        revisions_by_ticket: dict = {}
        for rev in db.scalars(select(Revision)).all():
            revisions_by_ticket.setdefault(rev.ticket_id, {})[rev.rev] = rev

        approvals_by_ticket: dict = {}
        for appr in db.scalars(select(Approval)).all():
            approvals_by_ticket.setdefault(appr.ticket_id, []).append(appr)

        allocs_by_ticket: dict = {}
        for alloc in allocations:
            allocs_by_ticket.setdefault(alloc.ticket_id, []).append(alloc)

        grants_by_ticket = {g.ticket_id: g for g in grants}
        events_by_ticket: dict = {}
        for ev in db.scalars(
            select(TicketEvent).order_by(TicketEvent.occurred_at, TicketEvent.id)
        ).all():
            events_by_ticket.setdefault(ev.ticket_id, []).append(ev)

        pending_approval_count = 0
        consumed_approval_count = 0
        multi_rev_count = 0

        for ticket in tickets:
            requester = users[ticket.requester_id]
            ticket_revs = revisions_by_ticket.get(ticket.id, {})
            current_rev = ticket_revs.get(ticket.current_rev)
            if current_rev is None:
                errors.append(f"Ticket {ticket.id} missing current revision {ticket.current_rev}")
                continue
            if len(ticket_revs) > 1:
                multi_rev_count += 1

            # General invariant: deterministic priority & SLA targets match calculate_priority.
            expected_priority = calculate_priority(
                current_rev.reported_impact,
                current_rev.reported_urgency,
                current_rev.priority_evidence,
                created_at=ticket.created_at,
            )
            if (
                current_rev.priority != expected_priority.priority
                or current_rev.response_due_at != expected_priority.response_due_at
                or current_rev.disposition_due_at != expected_priority.disposition_due_at
            ):
                errors.append(f"Ticket {ticket.id} priority/SLA mismatch on rev {ticket.current_rev}")

            # General invariant: no self-assignment; active assignees on non-terminal tickets must be eligible.
            if ticket.support_id is not None:
                if ticket.support_id == ticket.requester_id:
                    errors.append(f"Ticket {ticket.id} violates support non-self-assignment")
                elif ticket.status in {"Open", "Approved", "In progress", "Needs attention"}:
                    sup = users[ticket.support_id]
                    if not sup.active or "support" not in roles_by_user[ticket.support_id]:
                        errors.append(
                            f"Active ticket {ticket.id} has ineligible support_id {ticket.support_id}"
                        )

            # General invariant: timeline starts with a 'created' event.
            ticket_events = events_by_ticket.get(ticket.id, [])
            if not ticket_events or ticket_events[0].action != "created":
                errors.append(f"Ticket {ticket.id} missing initial 'created' event")

            ticket_approvals = approvals_by_ticket.get(ticket.id, [])
            current_approvals = [a for a in ticket_approvals if a.invalidated_at is None]
            invalidated_approvals = [a for a in ticket_approvals if a.invalidated_at is not None]

            if ticket.category == "software":
                if ticket_approvals:
                    errors.append(f"Software ticket {ticket.id} should not have approvals")
                if ticket.support_id is None:
                    errors.append(f"Software ticket {ticket.id} missing assigned support_id")
                continue

            # General invariant: self-approval is always prohibited across all approval rows.
            for appr in ticket_approvals:
                if appr.approver_id == ticket.requester_id:
                    errors.append(f"Ticket {ticket.id} violates self-approval prohibition")

            if len(current_approvals) > 1:
                errors.append(
                    f"Ticket {ticket.id} has {len(current_approvals)} active approvals (max 1)"
                )
                continue

            current_approval = current_approvals[0] if current_approvals else None

            # General invariant: status-dependent approval cardinality and decision coherence.
            if ticket.status == "Pending approval":
                if (
                    current_approval is None
                    or current_approval.decision != "pending"
                    or current_approval.rev != ticket.current_rev
                    or current_approval.workflow_consumed_at is not None
                ):
                    errors.append(
                        f"Pending approval ticket {ticket.id} missing valid unconsumed pending approval"
                    )
                else:
                    pending_approval_count += 1
            elif ticket.status == "Rejected":
                if (
                    current_approval is None
                    or current_approval.decision != "rejected"
                    or current_approval.rev != ticket.current_rev
                    or not (current_approval.reason and current_approval.reason.strip())
                    or current_approval.decided_at is None
                ):
                    errors.append(f"Rejected ticket {ticket.id} missing valid rejected approval")
                elif current_approval.workflow_consumed_at is not None:
                    consumed_approval_count += 1
            elif ticket.status in {"Approved", "In progress", "Fulfilled"}:
                if (
                    current_approval is None
                    or current_approval.decision != "approved"
                    or current_approval.rev != ticket.current_rev
                ):
                    errors.append(
                        f"{ticket.status} ticket {ticket.id} missing valid approved approval"
                    )
                elif current_approval.workflow_consumed_at is not None:
                    consumed_approval_count += 1
                if (
                    ticket.status in {"In progress", "Fulfilled"}
                    and ticket.fulfillment_started_at is None
                ):
                    errors.append(f"{ticket.status} ticket {ticket.id} missing fulfillment_started_at")
            elif ticket.status in {"Needs attention", "Failed"}:
                if ticket.support_id is None:
                    errors.append(f"{ticket.status} ticket {ticket.id} missing assigned support_id")
                if current_approval is None:
                    # Legitimate recovery path: blocked routing invalidated prior approval(s).
                    if not invalidated_approvals:
                        errors.append(
                            f"{ticket.status} ticket {ticket.id} has no current or invalidated approval"
                        )
                else:
                    if (
                        current_approval.decision != "approved"
                        or current_approval.rev != ticket.current_rev
                    ):
                        errors.append(
                            f"{ticket.status} ticket {ticket.id} has invalid current approval state"
                        )
                    if current_approval.workflow_consumed_at is not None:
                        consumed_approval_count += 1

            # General invariant: category-specific fulfillment record consistency.
            if ticket.category == "equipment":
                ticket_allocs = allocs_by_ticket.get(ticket.id, [])
                if ticket.status == "Fulfilled":
                    if len(ticket_allocs) != current_rev.quantity:
                        errors.append(
                            f"Fulfilled equipment ticket {ticket.id} allocation count mismatch"
                        )
                elif ticket_allocs:
                    errors.append(
                        f"Non-fulfilled equipment ticket {ticket.id} has unexpected allocations"
                    )
            else:
                grant = grants_by_ticket.get(ticket.id)
                if ticket.status == "Fulfilled":
                    access_error = _validate_fulfilled_access_ticket(
                        ticket, current_rev, grant, grants_by_ticket, ticket_events
                    )
                    if access_error is not None:
                        errors.append(access_error)
                elif grant is not None:
                    errors.append(f"Non-fulfilled access ticket {ticket.id} has access_grant")

            # Fixture-specific checks apply only to unmodified T11 seeded fixture tickets so
            # valid runtime transitions (e.g. unconsumed new approvals or authority-loss recovery)
            # on mixed databases remain accepted.
            eq_fixture = SEEDED_EQUIPMENT_BY_ID.get(ticket.id)
            if eq_fixture is not None and ticket.status == eq_fixture.status:
                if current_approval is not None:
                    approver_user = users[current_approval.approver_id]
                    if eq_fixture.status == "Pending approval":
                        if (
                            not approver_user.active
                            or "approver" not in roles_by_user[approver_user.id]
                            or requester.manager_id != current_approval.approver_id
                        ):
                            errors.append(
                                f"Seeded pending equipment fixture {eq_fixture.key} has stale/ineligible approver"
                            )
                    else:
                        if current_approval.workflow_consumed_at is None:
                            errors.append(
                                f"Seeded completed equipment fixture {eq_fixture.key} must be consumed"
                            )
                        elif (
                            current_approval.decided_at is not None
                            and current_approval.workflow_consumed_at < current_approval.decided_at
                        ):
                            errors.append(
                                f"Seeded equipment fixture {eq_fixture.key} consumed before decided_at"
                            )
                    if eq_fixture.status == "Rejected":
                        rej_events = [e for e in ticket_events if e.action == "rejected"]
                        if (
                            len(rej_events) != 1
                            or current_approval.decided_at != ticket.updated_at
                            or rej_events[0].occurred_at != current_approval.decided_at
                        ):
                            errors.append(
                                f"Seeded rejected equipment fixture {eq_fixture.key} has incoherent rejection timestamps"
                            )

            ac_fixture = SEEDED_ACCESS_BY_ID.get(ticket.id)
            if ac_fixture is not None and ticket.status == ac_fixture.status:
                if current_approval is not None:
                    approver_user = users[current_approval.approver_id]
                    app = apps[current_rev.app_id]
                    if ac_fixture.status == "Pending approval":
                        if (
                            not approver_user.active
                            or "approver" not in roles_by_user[approver_user.id]
                            or not app.active
                            or app.owner_id != current_approval.approver_id
                            or (current_rev.app_id, current_rev.level, requester.department)
                            not in rules
                        ):
                            errors.append(
                                f"Seeded pending access fixture {ac_fixture.key} has stale/ineligible authority or rule"
                            )
                    elif ac_fixture.status == "Approved":
                        if current_approval.workflow_consumed_at is not None:
                            errors.append(
                                f"Seeded unfinished Approved access fixture {ac_fixture.key} should stay unconsumed"
                            )
                    else:
                        if current_approval.workflow_consumed_at is None:
                            errors.append(
                                f"Seeded completed access fixture {ac_fixture.key} must be consumed"
                            )
                        elif (
                            current_approval.decided_at is not None
                            and current_approval.workflow_consumed_at < current_approval.decided_at
                        ):
                            errors.append(
                                f"Seeded access fixture {ac_fixture.key} consumed before decided_at"
                            )
                    if ac_fixture.status == "Rejected":
                        rej_events = [e for e in ticket_events if e.action == "rejected"]
                        if (
                            len(rej_events) != 1
                            or current_approval.decided_at != ticket.updated_at
                            or rej_events[0].occurred_at != current_approval.decided_at
                        ):
                            errors.append(
                                f"Seeded rejected access fixture {ac_fixture.key} has incoherent rejection timestamps"
                            )

        if multi_rev_count < 2:
            errors.append("Expected multiple multi-revision tickets with invalidated prior approvals")

        event_count = db.scalar(select(func.count()).select_from(TicketEvent)) or 0
        summary = {
            "users": len(users),
            "equipment_items": len(items),
            "assets": len(assets),
            "allocated_assets": len(allocated_asset_ids),
            "available_assets": len(available_assets),
            "applications": len(apps),
            "access_rules": len(rules),
            "access_grants": len(grants),
            "tickets": len(tickets),
            "pending_approvals": pending_approval_count,
            "consumed_approvals": consumed_approval_count,
            "multi_revision_tickets": multi_rev_count,
            "ticket_events": int(event_count),
        }

    if errors:
        raise ValueError("Seed validation failed:\n- " + "\n- ".join(errors))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--knowledge-dir",
        type=Path,
        default=None,
        help="Optional path to data/knowledge directory to validate KB documents.",
    )
    parser.add_argument(
        "--skip-db",
        action="store_true",
        help="Validate only the knowledge corpus without connecting to PostgreSQL.",
    )
    args = parser.parse_args()

    if args.knowledge_dir is not None:
        docs = validate_knowledge_corpus(args.knowledge_dir)
        active_count = sum(1 for d in docs if d.active)
        print(f"Knowledge corpus valid: {active_count} active documents ({len(docs)} total versions).")

    if not args.skip_db:
        summary = validate_database_seed(InitSettings())
        print(
            "Database seed valid: "
            f"{summary['users']} users, {summary['tickets']} tickets, "
            f"{summary['allocated_assets']}/{summary['assets']} assets allocated, "
            f"{summary['access_grants']} access grants."
        )


if __name__ == "__main__":
    main()
