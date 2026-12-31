"""Deterministic unit and PostgreSQL integration tests for T11 synthetic enterprise dataset."""

from datetime import timedelta
from pathlib import Path
import secrets
from uuid import UUID, uuid4

import pytest
from postgres_fixture import disposable_postgres
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.connections import Database
from app.db.demo_password import ACCOUNTS, ALL_ACCOUNTS, set_password
from app.db.initialize import initialize, owner_engine
from app.db.models import (
    AccessGrant,
    AccessRule,
    Application,
    Approval,
    Asset,
    CommandReceipt,
    Conversation,
    EquipmentAllocation,
    EquipmentItem,
    KnowledgeChunk,
    KnowledgeDocument,
    Revision,
    Ticket,
    TicketEvent,
    User,
    UserRole,
)
from app.db.seed import ASSET, HEADSET, MANAGER, REQUESTER, SUPPORT, seed
from app.db.sessions import login
from app.db.seed_enterprise import (
    ACCESS_TICKETS,
    ACTIVE_DEMO_ACCOUNTS,
    APP_ANALYTICS_BI,
    APP_CI_PIPELINE,
    APP_CODE_REPO,
    APPLICATION_SPECS,
    ASSET_SPECS,
    ENG_DEV,
    ENG_MANAGER,
    ENG_QA,
    EQUIPMENT_SPECS,
    EQUIPMENT_TICKETS,
    FIN_OWNER,
    INACTIVE_USER,
    IT_LEAD,
    MKT_COORDINATOR,
    OPS_SPECIALIST,
    SOFTWARE_TICKETS,
    SUPPORT_ANALYST,
    USER_SPECS,
    USERS_BY_ID,
    WEBCAM,
    SeedCompatibilityError,
    seed_enterprise,
    seed_uuid,
)
from app.db.validate_seed import (
    MIN_KB_DOCUMENTS,
    MIN_TICKETS,
    MIN_USERS,
    validate_database_seed,
    validate_knowledge_corpus,
)
from app.services.approvals import list_assigned_approvals, record_decision
from app.services.authorization import Actor, Role
from app.services.fulfillment import execute_equipment_support_action
from app.services.intake import DraftPhase, confirm_and_create, save_draft
from app.services.recovery import ApprovalRecovery
from app.services.ticket_views import get_ticket, list_tickets

REPO_ROOT = Path(__file__).resolve().parents[2]
KNOWLEDGE_DIR = REPO_ROOT / "data" / "knowledge"


def _actor(db: Session, user_id) -> Actor:
    user = db.get(User, user_id)
    assert user is not None
    roles = frozenset(
        Role(r) for r in db.scalars(select(UserRole.role).where(UserRole.user_id == user_id)).all()
    )
    return Actor(user_id=user.id, display_name=user.display_name, roles=roles)


# ---------------------------------------------------------------------------
# Unit tests (no Docker required)
# ---------------------------------------------------------------------------


def test_knowledge_corpus_metadata_and_alignment():
    docs = validate_knowledge_corpus(KNOWLEDGE_DIR)
    active_docs = [doc for doc in docs if doc.active]
    inactive_docs = [doc for doc in docs if not doc.active]

    assert len(active_docs) >= MIN_KB_DOCUMENTS
    assert len(active_docs) == 14
    assert len(inactive_docs) == 1
    assert inactive_docs[0].slug == "vpn-client-connection-troubleshooting"
    assert inactive_docs[0].version == 1

    active_by_slug = {doc.slug: doc for doc in active_docs}
    assert active_by_slug["vpn-client-connection-troubleshooting"].version == 2
    assert all(doc.audience == "employees" for doc in docs)
    assert all(len(doc.content_hash) == 64 for doc in docs)

    # Every source_id cited in seeded software tickets must resolve to a real KB document version.
    valid_refs = {f"{doc.slug}#v{doc.version}" for doc in docs}
    cited_refs = {ref for ticket in SOFTWARE_TICKETS for ref in ticket.source_ids}
    assert cited_refs
    assert cited_refs <= valid_refs


def test_knowledge_validator_rejects_malformed_corpus(tmp_path: Path):
    # Copy valid corpus and inject targeted defects to confirm validator enforcement.
    for path in KNOWLEDGE_DIR.glob("*.md"):
        if path.name.lower() == "readme.md":
            continue
        (tmp_path / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")

    # Sanity check clean copy passes.
    assert len(validate_knowledge_corpus(tmp_path)) == 15

    # 1. Duplicate active version for the same slug.
    v1_path = tmp_path / "vpn-client-connection-troubleshooting.v1.md"
    original_v1 = v1_path.read_text(encoding="utf-8")
    v1_path.write_text(original_v1.replace("active: false", "active: true"), encoding="utf-8")
    with pytest.raises(ValueError, match="Multiple active versions"):
        validate_knowledge_corpus(tmp_path)
    v1_path.write_text(original_v1, encoding="utf-8")

    # 2. Invalid audience value.
    sync_path = tmp_path / "desktop-sync-client-troubleshooting.v1.md"
    original_sync = sync_path.read_text(encoding="utf-8")
    sync_path.write_text(
        original_sync.replace("audience: employees", "audience: public"), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="audience must be 'employees'"):
        validate_knowledge_corpus(tmp_path)
    sync_path.write_text(original_sync, encoding="utf-8")

    # 3. Contradiction between access policy table and structured catalog rules.
    access_path = tmp_path / "application-access-and-department-policy.v1.md"
    original_access = access_path.read_text(encoding="utf-8")
    access_path.write_text(
        original_access.replace(
            "| Analytics BI | Engineering, Finance, IT, Marketing, Operations | Engineering, Finance |",
            "| Analytics BI | Operations | Operations |",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Access policy table row mismatch"):
        validate_knowledge_corpus(tmp_path)
    access_path.write_text(original_access, encoding="utf-8")

    # 4. Swapped P1 response and disposition SLA targets must fail per-priority check (MINOR 3).
    prio_path = tmp_path / "priority-and-sla-target-policy.v1.md"
    original_prio = prio_path.read_text(encoding="utf-8")
    prio_path.write_text(
        original_prio.replace(
            "| P1 | Organization-wide impact and work blocked | 1 hour | 8 hours |",
            "| P1 | Organization-wide impact and work blocked | 8 hours | 1 hour |",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Priority policy SLA mismatch for P1"):
        validate_knowledge_corpus(tmp_path)
    prio_path.write_text(original_prio, encoding="utf-8")


def test_seed_spec_invariants_without_database():
    assert len(USER_SPECS) >= MIN_USERS
    assert len(SOFTWARE_TICKETS) + len(EQUIPMENT_TICKETS) + len(ACCESS_TICKETS) >= MIN_TICKETS
    assert len(SOFTWARE_TICKETS) == 22
    assert len(EQUIPMENT_TICKETS) == 22
    assert len(ACCESS_TICKETS) == 22
    assert len(EQUIPMENT_SPECS) == 7
    assert len(ASSET_SPECS) == 40
    assert len(APPLICATION_SPECS) == 7

    # Deterministic UUIDs are stable across calls.
    assert seed_uuid("ticket", "sw-01") == seed_uuid("ticket", "sw-01")
    assert seed_uuid("ticket", "sw-01") != seed_uuid("ticket", "sw-02")

    # Zero self-management, self-assignment, or self-approval in specs.
    for user in USER_SPECS:
        assert user.manager_id != user.id
    for sw in SOFTWARE_TICKETS:
        assert sw.support_id != sw.requester_id
    for eq in EQUIPMENT_TICKETS:
        assert eq.support_id != eq.requester_id
        assert USERS_BY_ID[eq.requester_id].manager_id != eq.requester_id
    apps = {app.id: app for app in APPLICATION_SPECS}
    fulfilled_grants: set[tuple] = set()
    for ac in ACCESS_TICKETS:
        assert ac.support_id != ac.requester_id
        assert apps[ac.app_id].owner_id != ac.requester_id
        if ac.status == "Fulfilled":
            key = (ac.requester_id, ac.app_id, ac.level)
            assert key not in fulfilled_grants
            fulfilled_grants.add(key)

    # DEMO-HEADSET-001 is never allocated by the seed dataset.
    allocated_tags = [tag for eq in EQUIPMENT_TICKETS for tag in eq.allocated_tags]
    assert "DEMO-HEADSET-001" not in allocated_tags
    assert len(allocated_tags) == len(set(allocated_tags)) == 15

    # Active demo accounts exclude inactive.user while keeping T03 ACCOUNTS untouched.
    assert set(ACCOUNTS) == {"demo.requester", "demo.manager", "demo.support"}
    assert "inactive.user" not in ACTIVE_DEMO_ACCOUNTS
    assert "inactive.user" not in ALL_ACCOUNTS


# ---------------------------------------------------------------------------
# PostgreSQL integration tests (disposable PostgreSQL, never persistent volume)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def enterprise_pg():
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)
        yield settings


def test_enterprise_seed_counts_categories_and_validator(enterprise_pg):
    summary = validate_database_seed(enterprise_pg)
    assert summary["users"] == 14
    assert summary["equipment_items"] == 7
    assert summary["assets"] == 40
    assert summary["allocated_assets"] == 15
    assert summary["available_assets"] == 25
    assert summary["applications"] == 7
    assert summary["access_rules"] == 25
    assert summary["access_grants"] == 10
    assert summary["tickets"] == 66
    assert summary["pending_approvals"] == 8
    assert summary["multi_revision_tickets"] == 4
    assert summary["ticket_events"] > 200

    with owner_engine(enterprise_pg) as engine, Session(engine) as db:
        # MINOR 1: Verify all five rejected fixtures have coherent decision, ticket, event, and consumption timestamps.
        for key in ("eq-18", "eq-19", "ac-17", "ac-18", "ac-19"):
            ticket = db.get(Ticket, seed_uuid("ticket", key))
            assert ticket is not None and ticket.status == "Rejected"
            approval = db.scalar(
                select(Approval).where(
                    Approval.ticket_id == ticket.id, Approval.invalidated_at.is_(None)
                )
            )
            assert approval is not None and approval.decision == "rejected"
            assert approval.decided_at is not None
            assert approval.decided_at == ticket.updated_at
            assert approval.workflow_consumed_at is not None
            assert approval.workflow_consumed_at > approval.decided_at
            rej_events = db.scalars(
                select(TicketEvent).where(
                    TicketEvent.ticket_id == ticket.id, TicketEvent.action == "rejected"
                )
            ).all()
            assert len(rej_events) == 1
            assert rej_events[0].occurred_at == approval.decided_at

        # MINOR 2: Verify sw-09 organization-wide scope, evidence, P2 priority, and 4h/24h SLA targets align.
        sw09 = db.get(Ticket, seed_uuid("ticket", "sw-09"))
        assert sw09 is not None
        sw09_rev = db.get(Revision, (sw09.id, 1))
        assert sw09_rev is not None
        assert sw09_rev.reported_impact == "organization"
        assert sw09_rev.reported_urgency == "degraded"
        assert sw09_rev.priority == "P2"
        assert sw09_rev.priority_evidence is not None
        assert "organization" in sw09_rev.priority_evidence.lower()
        assert sw09_rev.response_due_at - sw09.created_at == timedelta(hours=4)
        assert sw09_rev.disposition_due_at - sw09.created_at == timedelta(hours=24)
        # All 9 lifecycle statuses and all 4 priorities P1-P4 are represented.
        statuses = set(db.scalars(select(Ticket.status)).all())
        assert statuses == {
            "Open",
            "Pending approval",
            "Approved",
            "In progress",
            "Needs attention",
            "Resolved",
            "Rejected",
            "Fulfilled",
            "Failed",
        }
        priorities = set(db.scalars(select(Revision.priority)).all())
        assert priorities == {"P1", "P2", "P3", "P4"}

        # DEMO-HEADSET-001 remains available; webcam has 0 available assets.
        assert db.get(EquipmentAllocation, ASSET) is None
        available_webcams = db.scalar(
            select(func.count())
            .select_from(Asset)
            .outerjoin(EquipmentAllocation, EquipmentAllocation.asset_id == Asset.id)
            .where(Asset.item_id == WEBCAM, EquipmentAllocation.asset_id.is_(None))
        )
        assert available_webcams == 0

        # T11 does not prematurely populate kb_documents or kb_chunks (reserved for T12).
        assert db.scalar(select(func.count()).select_from(KnowledgeDocument)) == 0
        assert db.scalar(select(func.count()).select_from(KnowledgeChunk)) == 0

        # Overlapping roles exist and inactive.user is inactive.
        assert db.get(User, INACTIVE_USER).active is False
        it_roles = set(
            db.scalars(select(UserRole.role).where(UserRole.user_id == IT_LEAD)).all()
        )
        assert it_roles == {"requester", "support", "approver"}


def test_enterprise_seed_idempotent_repeat(enterprise_pg):
    def snapshot():
        with enterprise_pg.connect() as db:
            return (
                db.execute(
                    "SELECT id, login, active, manager_id, password_hash FROM users ORDER BY id"
                ).fetchall(),
                db.execute(
                    "SELECT user_id, role FROM user_roles ORDER BY user_id, role"
                ).fetchall(),
                db.execute(
                    "SELECT id, normalized_name, active FROM equipment_items ORDER BY id"
                ).fetchall(),
                db.execute(
                    "SELECT id, asset_tag, item_id FROM assets ORDER BY id"
                ).fetchall(),
                db.execute(
                    "SELECT id, name, active, owner_id FROM applications ORDER BY id"
                ).fetchall(),
                db.execute(
                    "SELECT app_id, level, department FROM access_rules ORDER BY app_id, level, department"
                ).fetchall(),
                db.execute(
                    "SELECT id, category, status, current_rev, version, support_id FROM tickets ORDER BY id"
                ).fetchall(),
                db.execute(
                    "SELECT ticket_id, rev, priority FROM revisions ORDER BY ticket_id, rev"
                ).fetchall(),
                db.execute(
                    "SELECT id, ticket_id, rev, approver_id, decision, invalidated_at, workflow_consumed_at FROM approvals ORDER BY id"
                ).fetchall(),
                db.execute(
                    "SELECT asset_id, ticket_id, rev FROM equipment_allocations ORDER BY asset_id"
                ).fetchall(),
                db.execute(
                    "SELECT ticket_id, rev, requester_id, app_id, level FROM access_grants ORDER BY ticket_id"
                ).fetchall(),
                db.execute(
                    "SELECT id, ticket_id, rev, action FROM ticket_events ORDER BY id"
                ).fetchall(),
            )

    before = snapshot()
    seed_enterprise(enterprise_pg)
    assert snapshot() == before


def test_enterprise_seed_preserves_passwords_and_user_records():
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)

        # Configure passwords on the three T03 demo accounts.
        passwords = {login_name: secrets.token_urlsafe(24) for login_name in ACCOUNTS}
        for login_name, secret in passwords.items():
            set_password(settings, login_name, secret)

        with owner_engine(settings) as engine, Session(engine) as db:
            saved_hashes = {
                u.login: u.password_hash
                for u in db.scalars(select(User).where(User.id.in_((REQUESTER, MANAGER, SUPPORT))))
            }

            # User creates a conversation, confirms a headset ticket, approves, and fulfills DEMO-HEADSET-001.
            conv_id = uuid4()
            turn_id = uuid4()
            db.connection().exec_driver_sql(
                "INSERT INTO conversations (id, requester_id) VALUES (%s, %s)",
                (conv_id, REQUESTER),
            )
            db.connection().exec_driver_sql(
                "INSERT INTO intake_turns (conversation_id, turn_id, deadline_at) "
                "VALUES (%s, %s, now() + interval '45 seconds')",
                (conv_id, turn_id),
            )
            db.commit()

        with Database(settings.runtime()) as database:
            with Session(database.engine) as db:
                req = _actor(db, REQUESTER)
                mgr = _actor(db, MANAGER)
                sup = _actor(db, SUPPORT)

            save_draft(
                database.engine,
                req,
                conversation_id=conv_id,
                turn_id=turn_id,
                expected_version=None,
                phase=DraftPhase.READY_TO_SUBMIT,
                validated_fields={
                    "category": "equipment",
                    "item_id": str(HEADSET),
                    "quantity": 1,
                    "justification": "User-created headset request before enterprise seed",
                },
                missing_fields=[],
                evidence_refs=[],
            )
            created = confirm_and_create(
                database.engine,
                req,
                conversation_id=conv_id,
                draft_version=1,
                confirmed=True,
                intent="submit",
                idempotency_key="user-pre-seed-create",
                correlation_id=uuid4(),
            )
            created_ticket_id = UUID(created.snapshot["ticket_id"])
            created_approval_id = UUID(created.snapshot["approval_id"])
            record_decision(
                database.engine,
                mgr,
                approval_id=created_approval_id,
                decision="approve",
                revision=1,
                ticket_version=1,
                reason=None,
                idempotency_key="user-pre-seed-approve",
                correlation_id=uuid4(),
            )
            execute_equipment_support_action(
                database.engine,
                sup,
                ticket_id=created_ticket_id,
                action="start",
                revision=1,
                ticket_version=2,
                idempotency_key="user-pre-seed-start",
                correlation_id=uuid4(),
            )
            execute_equipment_support_action(
                database.engine,
                sup,
                ticket_id=created_ticket_id,
                action="complete",
                revision=1,
                ticket_version=3,
                idempotency_key="user-pre-seed-complete",
                correlation_id=uuid4(),
            )

        # Now run seed_enterprise twice on the populated database.
        seed_enterprise(settings)
        seed_enterprise(settings)

        with Database(settings.runtime()) as database:
            # All T03 demo passwords still authenticate and hashes did not change.
            for login_name, secret in passwords.items():
                result = login(database.engine, login_name, secret, None)
                assert result is not None
            with owner_engine(settings) as engine, Session(engine) as db:
                current_hashes = {
                    u.login: u.password_hash
                    for u in db.scalars(
                        select(User).where(User.id.in_((REQUESTER, MANAGER, SUPPORT)))
                    )
                }
                assert current_hashes == saved_hashes

                # User-created conversation, ticket, and DEMO-HEADSET-001 allocation survived intact.
                assert db.get(Conversation, conv_id) is not None
                user_ticket = db.get(Ticket, created_ticket_id)
                assert user_ticket is not None and user_ticket.status == "Fulfilled"
                alloc = db.get(EquipmentAllocation, ASSET)
                assert alloc is not None and alloc.ticket_id == created_ticket_id

            # Mutate a seeded pending equipment ticket (approve eq-01) and re-run seed_enterprise.
            with Session(database.engine) as db:
                mgr = _actor(db, MANAGER)
            eq01_id = seed_uuid("ticket", "eq-01")
            eq01_approval_id = seed_uuid("approval", "eq-01:rev1")
            record_decision(
                database.engine,
                mgr,
                approval_id=eq01_approval_id,
                decision="approve",
                revision=1,
                ticket_version=1,
                reason=None,
                idempotency_key="approve-seeded-eq01",
                correlation_id=uuid4(),
            )
            seed_enterprise(settings)
            with owner_engine(settings) as engine, Session(engine) as db:
                eq01 = db.get(Ticket, eq01_id)
                assert eq01 is not None and eq01.status == "Approved"
                eq01_approvals = db.scalars(
                    select(Approval).where(Approval.ticket_id == eq01_id)
                ).all()
                assert len(eq01_approvals) == 1
                assert eq01_approvals[0].decision == "approved"


def test_enterprise_seed_preexisting_access_grant_skips_fulfilled_and_actionable_fixtures():
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)
        # Pre-create compatible parent users/applications/rules and pre-existing grants matching:
        # 1. ac-01 (Fulfilled fixture): (demo.requester, Analytics BI, read_only)
        # 2. ac-11 (Pending approval fixture): (demo.requester, Code Repository, read_only)
        # 3. ac-15 (Approved fixture): (eng.qa, CI Pipeline, read_only)
        # 4. ac-20 (Needs attention fixture): (ops.specialist, Code Repository, read_only)
        custom_bi_ticket = uuid4()
        custom_repo_ticket = uuid4()
        custom_ci_ticket = uuid4()
        custom_ops_repo_ticket = uuid4()
        with owner_engine(settings) as engine, engine.begin() as conn:
            for uid, login_name, display, dept, mgr_id, roles in (
                (FIN_OWNER, "fin.owner", "Finance Systems Owner", "Finance", None, ("requester", "approver")),
                (ENG_MANAGER, "eng.manager", "Engineering Manager", "Engineering", None, ("requester", "approver")),
                (ENG_QA, "eng.qa", "QA Engineer", "Engineering", ENG_MANAGER, ("requester",)),
                (OPS_SPECIALIST, "ops.specialist", "Operations Specialist", "Operations", MANAGER, ("requester",)),
            ):
                conn.exec_driver_sql(
                    "INSERT INTO users (id, login, display_name, password_hash, active, department, manager_id) "
                    "VALUES (%s, %s, %s, 'hash', true, %s, %s)",
                    (uid, login_name, display, dept, mgr_id),
                )
                for role in roles:
                    conn.exec_driver_sql(
                        "INSERT INTO user_roles (user_id, role) VALUES (%s, %s)", (uid, role)
                    )
            for app_spec in APPLICATION_SPECS:
                if app_spec.id not in {APP_ANALYTICS_BI, APP_CODE_REPO, APP_CI_PIPELINE}:
                    continue
                conn.exec_driver_sql(
                    "INSERT INTO applications (id, name, active, owner_id) VALUES (%s, %s, %s, %s)",
                    (app_spec.id, app_spec.name, app_spec.active, app_spec.owner_id),
                )
                for dept in app_spec.read_only_departments:
                    conn.exec_driver_sql(
                        "INSERT INTO access_rules (app_id, level, department) VALUES (%s, 'read_only', %s)",
                        (app_spec.id, dept),
                    )
                for dept in app_spec.edit_departments:
                    conn.exec_driver_sql(
                        "INSERT INTO access_rules (app_id, level, department) VALUES (%s, 'edit', %s)",
                        (app_spec.id, dept),
                    )

            for tid, req_id, app_id, approver_id in (
                (custom_bi_ticket, REQUESTER, APP_ANALYTICS_BI, FIN_OWNER),
                (custom_repo_ticket, REQUESTER, APP_CODE_REPO, ENG_MANAGER),
                (custom_ci_ticket, ENG_QA, APP_CI_PIPELINE, ENG_MANAGER),
                (custom_ops_repo_ticket, OPS_SPECIALIST, APP_CODE_REPO, ENG_MANAGER),
            ):
                conn.exec_driver_sql(
                    "INSERT INTO tickets (id, requester_id, category, status, current_rev, version, fulfillment_started_at, created_at, updated_at) "
                    "VALUES (%s, %s, 'access', 'Fulfilled', 1, 4, now(), now(), now())",
                    (tid, req_id),
                )
                conn.exec_driver_sql(
                    "INSERT INTO revisions (ticket_id, rev, category, author_id, policy_version, priority, "
                    "response_due_at, disposition_due_at, app_id, level, justification) "
                    "SELECT id, 1, 'access', %s, 'v1', 'P4', created_at + interval '24 hours', "
                    "created_at + interval '120 hours', %s, 'read_only', 'Pre-existing grant' "
                    "FROM tickets WHERE id = %s",
                    (req_id, app_id, tid),
                )
                conn.exec_driver_sql(
                    "INSERT INTO approvals (ticket_id, rev, approver_id, decision, decided_at, workflow_consumed_at) "
                    "VALUES (%s, 1, %s, 'approved', now(), now())",
                    (tid, approver_id),
                )
                conn.exec_driver_sql(
                    "INSERT INTO access_grants (ticket_id, rev, requester_id, app_id, level) "
                    "VALUES (%s, 1, %s, %s, 'read_only')",
                    (tid, req_id, app_id),
                )
                conn.exec_driver_sql(
                    "INSERT INTO ticket_events (ticket_id, rev, actor_id, action, to_status, audit_details, correlation_id, occurred_at) "
                    "SELECT id, 1, %s, 'created', 'Pending approval', '{}'::jsonb, gen_random_uuid(), created_at "
                    "FROM tickets WHERE id = %s",
                    (req_id, tid),
                )
                conn.exec_driver_sql(
                    "INSERT INTO ticket_events (ticket_id, rev, actor_id, action, from_status, to_status, audit_details, correlation_id, occurred_at) "
                    "SELECT id, 1, NULL, 'fulfilled', 'In progress', 'Fulfilled', '{}'::jsonb, gen_random_uuid(), created_at + interval '1 second' "
                    "FROM tickets WHERE id = %s",
                    (tid,),
                )

        first = seed_enterprise(settings)
        assert set(first.skipped_existing_entitlements) == {"ac-01", "ac-11", "ac-15", "ac-20"}

        # Repeatable reseed remains idempotent and does not create duplicate tickets/approvals.
        second = seed_enterprise(settings)
        assert second.inserted_tickets == 0
        assert set(second.skipped_existing_entitlements) == {"ac-01", "ac-11", "ac-15", "ac-20"}

        validated = validate_database_seed(settings)
        assert validated["tickets"] == 66

        with owner_engine(settings) as engine, Session(engine) as db:
            for key in ("ac-01", "ac-11", "ac-15", "ac-20"):
                assert db.get(Ticket, seed_uuid("ticket", key)) is None
                assert db.get(Approval, seed_uuid("approval", f"{key}:rev1")) is None
            # Historical terminal non-grant fixtures remain created.
            for key in ("ac-17", "ac-22"):
                assert db.get(Ticket, seed_uuid("ticket", key)) is not None
            for tid, req_id, app_id in (
                (custom_bi_ticket, REQUESTER, APP_ANALYTICS_BI),
                (custom_repo_ticket, REQUESTER, APP_CODE_REPO),
                (custom_ci_ticket, ENG_QA, APP_CI_PIPELINE),
                (custom_ops_repo_ticket, OPS_SPECIALIST, APP_CODE_REPO),
            ):
                grant = db.scalar(
                    select(AccessGrant).where(
                        AccessGrant.requester_id == req_id,
                        AccessGrant.app_id == app_id,
                        AccessGrant.level == "read_only",
                    )
                )
                assert grant is not None and grant.ticket_id == tid


def test_enterprise_seed_preserves_revoked_user_roles_and_access_rules():
    """MAJOR 1: Reseeding must never restore deliberately revoked user roles or access rules."""
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)

        with owner_engine(settings) as engine, engine.begin() as conn:
            # Revoke approver role from demo.manager (T03 user) and support role from support.analyst (T11 user).
            conn.exec_driver_sql(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'approver'", (MANAGER,)
            )
            conn.exec_driver_sql(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'support'",
                (SUPPORT_ANALYST,),
            )
            # Revoke an access rule on Analytics BI.
            conn.exec_driver_sql(
                "DELETE FROM access_rules WHERE app_id = %s AND level = 'edit' AND department = 'Engineering'",
                (APP_ANALYTICS_BI,),
            )

        res = seed_enterprise(settings)
        assert res.inserted_tickets == 0

        with owner_engine(settings) as engine, Session(engine) as db:
            mgr_roles = set(
                db.scalars(select(UserRole.role).where(UserRole.user_id == MANAGER)).all()
            )
            assert "approver" not in mgr_roles
            sup_roles = set(
                db.scalars(select(UserRole.role).where(UserRole.user_id == SUPPORT_ANALYST)).all()
            )
            assert "support" not in sup_roles
            revoked_rule = db.get(AccessRule, (APP_ANALYTICS_BI, "edit", "Engineering"))
            assert revoked_rule is None


def test_enterprise_seed_rejects_conflicting_org_relationships_atomically():
    """MAJOR 2: Conflicting owner, manager, or revoked approver eligibility aborts atomically."""
    # Subcase A: Conflicting Application Owner on existing Analytics BI.
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)
        with owner_engine(settings) as engine, engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO applications (id, name, active, owner_id) VALUES (%s, 'Analytics BI', true, %s)",
                (APP_ANALYTICS_BI, MANAGER),
            )
        with pytest.raises(SeedCompatibilityError, match="Application Owner conflicts"):
            seed_enterprise(settings)
        # Verify atomic rollback: no partial enterprise users or tickets committed.
        with owner_engine(settings) as engine, Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(User)) == 3
            assert db.scalar(select(func.count()).select_from(Ticket)) == 0
            assert db.get(Application, APP_ANALYTICS_BI).owner_id == MANAGER

    # Subcase B: Conflicting Direct Manager on existing demo.requester.
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)
        with owner_engine(settings) as engine, engine.begin() as conn:
            conn.exec_driver_sql(
                "UPDATE users SET manager_id = NULL WHERE id = %s", (REQUESTER,)
            )
        with pytest.raises(SeedCompatibilityError, match="Direct Manager conflicts"):
            seed_enterprise(settings)
        with owner_engine(settings) as engine, Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(User)) == 3
            assert db.scalar(select(func.count()).select_from(Ticket)) == 0
            assert db.get(User, REQUESTER).manager_id is None

    # Subcase C: Revoked approver role on existing demo.manager before seeding new tickets.
    with disposable_postgres() as settings:
        initialize(settings)
        seed(settings)
        with owner_engine(settings) as engine, engine.begin() as conn:
            conn.exec_driver_sql(
                "DELETE FROM user_roles WHERE user_id = %s AND role = 'approver'", (MANAGER,)
            )
        with pytest.raises(SeedCompatibilityError, match="lacks approver role"):
            seed_enterprise(settings)
        with owner_engine(settings) as engine, Session(engine) as db:
            # Role was NOT restored and no partial enterprise data was written.
            assert db.scalar(select(func.count()).select_from(User)) == 3
            assert db.scalar(select(func.count()).select_from(Ticket)) == 0
            assert (
                db.scalars(select(UserRole.role).where(UserRole.user_id == MANAGER)).all() == []
            )

    # Subcase D: Existing historical approvals are preserved after a later owner change.
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)
        with owner_engine(settings) as engine, engine.begin() as conn:
            conn.exec_driver_sql(
                "UPDATE applications SET owner_id = %s WHERE id = %s",
                (IT_LEAD, APP_ANALYTICS_BI),
            )
        res = seed_enterprise(settings)
        assert res.inserted_tickets == 0
        with owner_engine(settings) as engine, Session(engine) as db:
            assert db.get(Application, APP_ANALYTICS_BI).owner_id == IT_LEAD
            ac01_appr = db.get(Approval, seed_uuid("approval", "ac-01:rev1"))
            assert ac01_appr is not None and ac01_appr.approver_id == FIN_OWNER


def test_validator_accepts_legitimate_mixed_db_recovery_and_transitional_states():
    """MAJOR 4: Validator accepts mixed-DB authority-loss Needs attention and unconsumed Approved handoffs."""
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)

        # Create an isolated custom user+manager pair for testing authority-loss recovery without
        # mutating seeded users' pending fixtures.
        custom_mgr_id = uuid4()
        custom_req_id = uuid4()
        conv1_id, turn1_id = uuid4(), uuid4()
        conv2_id, turn2_id = uuid4(), uuid4()
        with owner_engine(settings) as engine, engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO users (id, login, display_name, password_hash, active, department, manager_id) "
                "VALUES (%s, 'temp.manager', 'Temp Manager', 'hash', true, 'Operations', NULL)",
                (custom_mgr_id,),
            )
            conn.exec_driver_sql(
                "INSERT INTO user_roles (user_id, role) VALUES (%s, 'approver')",
                (custom_mgr_id,),
            )
            conn.exec_driver_sql(
                "INSERT INTO users (id, login, display_name, password_hash, active, department, manager_id) "
                "VALUES (%s, 'temp.requester', 'Temp Requester', 'hash', true, 'Operations', %s)",
                (custom_req_id, custom_mgr_id),
            )
            conn.exec_driver_sql(
                "INSERT INTO user_roles (user_id, role) VALUES (%s, 'requester')",
                (custom_req_id,),
            )
            for cid, tid, owner_id in (
                (conv1_id, turn1_id, custom_req_id),
                (conv2_id, turn2_id, REQUESTER),
            ):
                conn.exec_driver_sql(
                    "INSERT INTO conversations (id, requester_id) VALUES (%s, %s)",
                    (cid, owner_id),
                )
                conn.exec_driver_sql(
                    "INSERT INTO intake_turns (conversation_id, turn_id, deadline_at) "
                    "VALUES (%s, %s, now() + interval '45 seconds')",
                    (cid, tid),
                )

        with Database(settings.runtime()) as database:
            with Session(database.engine) as db:
                temp_req = _actor(db, custom_req_id)
                req = _actor(db, REQUESTER)
                mgr = _actor(db, MANAGER)

            # Case 1: User equipment request routed to Needs attention after authority loss + T09 recovery.
            save_draft(
                database.engine,
                temp_req,
                conversation_id=conv1_id,
                turn_id=turn1_id,
                expected_version=None,
                phase=DraftPhase.READY_TO_SUBMIT,
                validated_fields={
                    "category": "equipment",
                    "item_id": str(HEADSET),
                    "quantity": 1,
                    "justification": "Headset needed before reporting change",
                },
                missing_fields=[],
                evidence_refs=[],
            )
            created1 = confirm_and_create(
                database.engine,
                temp_req,
                conversation_id=conv1_id,
                draft_version=1,
                confirmed=True,
                intent="submit",
                idempotency_key="mixed-case1-create",
                correlation_id=uuid4(),
            )
            ticket1_id = UUID(created1.snapshot["ticket_id"])
            approval1_id = UUID(created1.snapshot["approval_id"])

            # Remove manager authority, then run T09 ApprovalRecovery.reconcile().
            with owner_engine(settings) as engine, engine.begin() as conn:
                conn.exec_driver_sql(
                    "UPDATE users SET manager_id = NULL WHERE id = %s", (custom_req_id,)
                )
            ApprovalRecovery(database).reconcile(approval1_id)

            with owner_engine(settings) as engine, Session(engine) as db:
                t1 = db.get(Ticket, ticket1_id)
                assert t1 is not None and t1.status == "Needs attention"
                assert t1.support_id is not None
                a1 = db.get(Approval, approval1_id)
                assert a1 is not None and a1.invalidated_at is not None

            # Case 2: User equipment request approved via record_decision BEFORE workflow_consumed_at is stamped.
            save_draft(
                database.engine,
                req,
                conversation_id=conv2_id,
                turn_id=turn2_id,
                expected_version=None,
                phase=DraftPhase.READY_TO_SUBMIT,
                validated_fields={
                    "category": "equipment",
                    "item_id": str(HEADSET),
                    "quantity": 1,
                    "justification": "Headset approved prior to async consumption",
                },
                missing_fields=[],
                evidence_refs=[],
            )
            created2 = confirm_and_create(
                database.engine,
                req,
                conversation_id=conv2_id,
                draft_version=1,
                confirmed=True,
                intent="submit",
                idempotency_key="mixed-case2-create",
                correlation_id=uuid4(),
            )
            approval2_id = UUID(created2.snapshot["approval_id"])
            record_decision(
                database.engine,
                mgr,
                approval_id=approval2_id,
                decision="approve",
                revision=1,
                ticket_version=1,
                reason=None,
                idempotency_key="mixed-case2-approve",
                correlation_id=uuid4(),
            )
            with owner_engine(settings) as engine, Session(engine) as db:
                a2 = db.get(Approval, approval2_id)
                assert a2 is not None and a2.decision == "approved"
                assert a2.workflow_consumed_at is None

        # Validator must accept BOTH legitimate mixed-database states.
        summary = validate_database_seed(settings)
        assert summary["tickets"] == 68

        # Negative guard: a genuinely inconsistent Needs attention ticket with zero approvals must still fail.
        corrupt_ticket_id = uuid4()
        with owner_engine(settings) as engine, engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO tickets (id, requester_id, category, status, current_rev, version, support_id) "
                "VALUES (%s, %s, 'equipment', 'Needs attention', 1, 1, %s)",
                (corrupt_ticket_id, REQUESTER, SUPPORT),
            )
            conn.exec_driver_sql(
                "INSERT INTO revisions (ticket_id, rev, category, author_id, policy_version, priority, "
                "response_due_at, disposition_due_at, item_id, quantity, justification) "
                "VALUES (%s, 1, 'equipment', %s, 'v1', 'P4', now() + interval '24 hours', now() + interval '120 hours', %s, 1, 'Corrupt')",
                (corrupt_ticket_id, REQUESTER, HEADSET),
            )
            conn.exec_driver_sql(
                "INSERT INTO ticket_events (ticket_id, rev, actor_id, action, to_status, audit_details, correlation_id) "
                "VALUES (%s, 1, %s, 'created', 'Needs attention', '{}'::jsonb, gen_random_uuid())",
                (corrupt_ticket_id, REQUESTER),
            )
        with pytest.raises(ValueError, match="has no current or invalidated approval"):
            validate_database_seed(settings)


def test_validator_fulfilled_access_verification_and_already_held_evidence():
    """Fulfilled access tickets require recorded outcome events and verified grant/source evidence."""
    ac01_id = seed_uuid("ticket", "ac-01")
    ac02_id = seed_uuid("ticket", "ac-02")

    def _insert_second_fulfilled_bi_ticket(
        settings,
        *,
        outcome_event: tuple[str, dict] | None,
        outcome_at=None,
    ):
        ticket_id = uuid4()
        with owner_engine(settings) as engine, engine.begin() as conn:
            if outcome_at is not None:
                created_at = outcome_at - timedelta(seconds=2)
                conn.exec_driver_sql(
                    "INSERT INTO tickets (id, requester_id, category, status, current_rev, version, "
                    "fulfillment_started_at, created_at, updated_at) "
                    "VALUES (%s, %s, 'access', 'Fulfilled', 1, 4, %s, %s, %s)",
                    (ticket_id, REQUESTER, created_at + timedelta(seconds=1), created_at, outcome_at),
                )
            else:
                conn.exec_driver_sql(
                    "INSERT INTO tickets (id, requester_id, category, status, current_rev, version, "
                    "fulfillment_started_at, created_at, updated_at) "
                    "VALUES (%s, %s, 'access', 'Fulfilled', 1, 4, now(), now(), now())",
                    (ticket_id, REQUESTER),
                )
            conn.exec_driver_sql(
                "INSERT INTO revisions (ticket_id, rev, category, author_id, policy_version, priority, "
                "response_due_at, disposition_due_at, app_id, level, justification) "
                "SELECT id, 1, 'access', %s, 'v1', 'P4', created_at + interval '24 hours', "
                "created_at + interval '120 hours', %s, 'read_only', 'Second ticket for same entitlement' "
                "FROM tickets WHERE id = %s",
                (REQUESTER, APP_ANALYTICS_BI, ticket_id),
            )
            conn.exec_driver_sql(
                "INSERT INTO approvals (ticket_id, rev, approver_id, decision, decided_at, workflow_consumed_at) "
                "VALUES (%s, 1, %s, 'approved', now(), now())",
                (ticket_id, FIN_OWNER),
            )
            conn.exec_driver_sql(
                "INSERT INTO ticket_events (ticket_id, rev, actor_id, action, to_status, audit_details, correlation_id, occurred_at) "
                "SELECT id, 1, %s, 'created', 'Pending approval', '{}'::jsonb, gen_random_uuid(), created_at "
                "FROM tickets WHERE id = %s",
                (REQUESTER, ticket_id),
            )
            conn.exec_driver_sql(
                "INSERT INTO ticket_events (ticket_id, rev, actor_id, action, from_status, to_status, audit_details, correlation_id, occurred_at) "
                "SELECT id, 1, NULL, 'started', 'Approved', 'In progress', '{}'::jsonb, gen_random_uuid(), created_at + interval '1 second' "
                "FROM tickets WHERE id = %s",
                (ticket_id,),
            )
            if outcome_event is not None:
                import json

                action, details = outcome_event
                conn.exec_driver_sql(
                    "INSERT INTO ticket_events (ticket_id, rev, actor_id, action, from_status, to_status, audit_details, correlation_id, occurred_at) "
                    "SELECT id, 1, NULL, %s, 'In progress', 'Fulfilled', %s::jsonb, gen_random_uuid(), created_at + interval '2 seconds' "
                    "FROM tickets WHERE id = %s",
                    (action, json.dumps(details), ticket_id),
                )
        return ticket_id

    # 1. Valid directly fulfilled access tickets (seeded ac-01..ac-10) + valid already_held outcomes:
    #    both source_grant.granted_at < outcome_event.occurred_at AND == outcome_event.occurred_at pass.
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)
        assert validate_database_seed(settings)["tickets"] == 66

        with owner_engine(settings) as engine, Session(engine) as db:
            ac01_grant = db.get(AccessGrant, ac01_id)
            assert ac01_grant is not None
            source_granted_at = ac01_grant.granted_at

        # Source grant created strictly before the outcome event.
        _insert_second_fulfilled_bi_ticket(
            settings,
            outcome_event=("fulfilled", {"outcome": "already_held", "source_ticket_id": str(ac01_id)}),
            outcome_at=source_granted_at + timedelta(seconds=10),
        )
        assert validate_database_seed(settings)["tickets"] == 67

        # Source grant created at the exact same timestamp as the outcome event.
        _insert_second_fulfilled_bi_ticket(
            settings,
            outcome_event=("reconciled", {"outcome": "already_held", "source_ticket_id": str(ac01_id)}),
            outcome_at=source_granted_at,
        )
        assert validate_database_seed(settings)["tickets"] == 68

    # 1b. Source grant created AFTER the already_held outcome event MUST FAIL.
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)
        with owner_engine(settings) as engine, Session(engine) as db:
            ac01_grant = db.get(AccessGrant, ac01_id)
            assert ac01_grant is not None
            source_granted_at = ac01_grant.granted_at

        _insert_second_fulfilled_bi_ticket(
            settings,
            outcome_event=("fulfilled", {"outcome": "already_held", "source_ticket_id": str(ac01_id)}),
            outcome_at=source_granted_at - timedelta(seconds=1),
        )
        with pytest.raises(
            ValueError,
            match="no verified already_held outcome referencing a matching source grant",
        ):
            validate_database_seed(settings)

    # 2. Missing fulfillment outcome event on second ticket (entitlement held via ac-01 only) MUST FAIL.
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)
        _insert_second_fulfilled_bi_ticket(settings, outcome_event=None)
        with pytest.raises(ValueError, match="missing recorded 'fulfilled' or 'reconciled' outcome event"):
            validate_database_seed(settings)

    # 3. Missing or mismatched source entitlement for already_held MUST FAIL.
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)
        # Mismatched source_ticket_id (ac-02 belongs to ops.specialist, not demo.requester).
        _insert_second_fulfilled_bi_ticket(
            settings,
            outcome_event=("fulfilled", {"outcome": "already_held", "source_ticket_id": str(ac02_id)}),
        )
        with pytest.raises(ValueError, match="no verified already_held outcome referencing a matching source grant"):
            validate_database_seed(settings)

    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)
        # Missing source_ticket_id in audit_details.
        _insert_second_fulfilled_bi_ticket(
            settings,
            outcome_event=("reconciled", {"outcome": "already_held"}),
        )
        with pytest.raises(ValueError, match="no verified already_held outcome referencing a matching source grant"):
            validate_database_seed(settings)

    # 4. Directly fulfilled ticket with own access_grant but missing outcome event MUST FAIL.
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)
        with owner_engine(settings) as engine, engine.begin() as conn:
            conn.exec_driver_sql(
                "DELETE FROM ticket_events WHERE ticket_id = %s AND action = 'fulfilled'",
                (ac01_id,),
            )
        with pytest.raises(ValueError, match="missing recorded 'fulfilled' or 'reconciled' outcome event"):
            validate_database_seed(settings)


def test_enterprise_seed_orchestration_and_recovery_compatibility():
    with disposable_postgres() as settings:
        initialize(settings)
        seed_enterprise(settings)

        with owner_engine(settings) as engine, Session(engine) as db:
            historical = set(db.scalars(
                select(Approval.id).where(Approval.workflow_consumed_at.is_not(None))
            ))
            approved_access = dict(db.execute(
                select(Approval.id, Ticket.id)
                .join(Ticket, Ticket.id == Approval.ticket_id)
                .where(Ticket.category == "access", Ticket.status == "Approved",
                       Approval.decision == "approved", Approval.invalidated_at.is_(None))
            ).all())
            assert len(historical) == 34 and len(approved_access) == 2

        with Database(settings.runtime()) as database:
            recovery = ApprovalRecovery(database)
            # One scan processes up to 10 unconsumed current approvals (8 pending + 2 Approved access).
            recovery.scan()
            recovery.scan()

            with owner_engine(settings) as engine, Session(engine) as db:
                # Zero repair receipts should have been created for valid seeded approvals.
                repair_count = db.scalar(
                    select(func.count())
                    .select_from(CommandReceipt)
                    .where(CommandReceipt.operation == "approval.repair")
                )
                assert repair_count == 0

                # All 8 pending approvals remain Pending approval and unconsumed.
                pending_approvals = db.scalars(
                    select(Approval).where(
                        Approval.invalidated_at.is_(None),
                        Approval.decision == "pending",
                    )
                ).all()
                assert len(pending_approvals) == 8
                assert all(a.workflow_consumed_at is None for a in pending_approvals)

                # T15 recovers the two approved access tickets. Historical approvals
                # already consumed by the seed still have no checkpoint thread.
                consumed_ids = set(db.scalars(
                    select(Approval.id).where(Approval.workflow_consumed_at.is_not(None))
                ))
                assert consumed_ids == historical | set(approved_access)
                threads = {
                    row[0]
                    for row in db.connection()
                    .exec_driver_sql("SELECT DISTINCT thread_id FROM checkpoints.checkpoints")
                    .fetchall()
                }
                for approval_id in historical:
                    assert f"approval/{approval_id}" not in threads
                for approval_id, ticket_id in approved_access.items():
                    assert f"approval/{approval_id}" in threads
                    assert db.get(Ticket, ticket_id).status == "Fulfilled"
                    assert db.get(AccessGrant, ticket_id) is not None
                for pending in pending_approvals:
                    assert f"approval/{pending.id}" in threads

            # End-to-end decision + recovery handoff + manual fulfillment on seeded eq-01 (no chat).
            with Session(database.engine) as db:
                mgr = _actor(db, MANAGER)
            eq01_id = seed_uuid("ticket", "eq-01")
            eq01_approval = seed_uuid("approval", "eq-01:rev1")
            decision = record_decision(
                database.engine,
                mgr,
                approval_id=eq01_approval,
                decision="approve",
                revision=1,
                ticket_version=1,
                reason=None,
                idempotency_key="recover-eq01-approve",
                correlation_id=uuid4(),
            )
            assert decision.snapshot["result_code"] == "approved"
            with owner_engine(settings) as engine, Session(engine) as db:
                approved_ticket = db.get(Ticket, eq01_id)
                assert approved_ticket is not None
                assert approved_ticket.status == "Approved"
                assert approved_ticket.support_id is not None
                assert approved_ticket.support_id != REQUESTER
                assigned_support_id = approved_ticket.support_id

            recovery.reconcile(eq01_approval)
            with owner_engine(settings) as engine, Session(engine) as db:
                refreshed = db.get(Approval, eq01_approval)
                assert refreshed is not None and refreshed.workflow_consumed_at is not None

            with Session(database.engine) as db:
                assigned_sup = _actor(db, assigned_support_id)
            started = execute_equipment_support_action(
                database.engine,
                assigned_sup,
                ticket_id=eq01_id,
                action="start",
                revision=1,
                ticket_version=decision.snapshot["ticket_version"],
                idempotency_key="recover-eq01-start",
                correlation_id=uuid4(),
            )
            completed = execute_equipment_support_action(
                database.engine,
                assigned_sup,
                ticket_id=eq01_id,
                action="complete",
                revision=1,
                ticket_version=started.snapshot["ticket_version"],
                idempotency_key="recover-eq01-complete",
                correlation_id=uuid4(),
            )
            assert completed.snapshot["result_code"] == "fulfilled"
            with owner_engine(settings) as engine, Session(engine) as db:
                allocs = db.scalars(
                    select(EquipmentAllocation).where(EquipmentAllocation.ticket_id == eq01_id)
                ).all()
                assert len(allocs) == 1


def test_enterprise_demo_password_and_authorization_boundaries(enterprise_pg):
    # Active enterprise accounts support password configuration; inactive accounts are rejected.
    secret = secrets.token_urlsafe(24)
    set_password(enterprise_pg, "eng.manager", secret)
    with pytest.raises(ValueError):
        set_password(enterprise_pg, "inactive.user", secret)

    with Database(enterprise_pg.runtime()) as database:
        token, _ = login(database.engine, "eng.manager", secret, None)
        assert token

        with Session(database.engine) as db:
            eng_mgr = _actor(db, ENG_MANAGER)
            fin_own = _actor(db, FIN_OWNER)
            it_lead = _actor(db, IT_LEAD)
            sup_analyst = _actor(db, SUPPORT_ANALYST)
            mkt_coord = _actor(db, MKT_COORDINATOR)

        # Approval queues only expose current pending approvals under each actor's authority.
        eng_mgr_approvals = list_assigned_approvals(database.engine, eng_mgr)
        assert {a.ticket_id for a in eng_mgr_approvals} == {
            seed_uuid("ticket", "eq-03"),
            seed_uuid("ticket", "ac-11"),
            seed_uuid("ticket", "ac-12"),
        }
        fin_own_approvals = list_assigned_approvals(database.engine, fin_own)
        assert {a.ticket_id for a in fin_own_approvals} == {seed_uuid("ticket", "ac-13")}
        it_lead_approvals = list_assigned_approvals(database.engine, it_lead)
        assert {a.ticket_id for a in it_lead_approvals} == {
            seed_uuid("ticket", "eq-04"),
            seed_uuid("ticket", "ac-14"),
        }
        # Marketing coordinator lacks approver role and has no approvals.
        assert list_assigned_approvals(database.engine, mkt_coord) == []

        # Overlapping requester+support user never sees their own ticket in support queue.
        sup_own_tickets = {t.ticket_id for t in list_tickets(database.engine, sup_analyst, "requester")}
        sup_work_tickets = {t.ticket_id for t in list_tickets(database.engine, sup_analyst, "support")}
        assert sup_own_tickets
        assert sup_work_tickets
        assert sup_own_tickets.isdisjoint(sup_work_tickets)

        # Multi-revision fulfilled ticket exposes expected revision, priority, timeline, and assets.
        with Session(database.engine) as db:
            eng_dev = _actor(db, ENG_DEV)
        eq03_detail = get_ticket(
            database.engine, eng_dev, seed_uuid("ticket", "eq-03"), "requester"
        )
        assert eq03_detail.revision == 2
        assert eq03_detail.priority == "P2"
        assert eq03_detail.quantity == 2
        assert any(ev.action == "revised" for ev in eq03_detail.timeline)
