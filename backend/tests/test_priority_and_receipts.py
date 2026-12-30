"""Deterministic unit tests for priority calculation, command receipts, and ticket DTOs."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.tickets import ConfirmTicketRequest, ConfirmTicketResponse
from app.services.authorization import Conflict
from app.services.priority import (
    PRIORITY_POLICY_VERSION,
    Impact,
    Priority,
    Urgency,
    calculate_priority,
    preview_priority,
)
from app.services.receipts import (
    compute_input_digest,
    require_matching_digest,
    validate_idempotency_key,
    validate_snapshot,
)
from app.db.models import CommandReceipt


@pytest.mark.parametrize(
    ("impact", "urgency", "expected_priority", "response_hours", "disposition_hours"),
    [
        ("organization", "blocked", Priority.P1, 1, 8),
        ("team", "blocked", Priority.P2, 4, 24),
        ("organization", "degraded", Priority.P2, 4, 24),
        ("team", "degraded", Priority.P3, 8, 72),
        ("individual", "blocked", Priority.P3, 8, 72),
        ("individual", "degraded", Priority.P3, 8, 72),
        (None, "blocked", Priority.P3, 8, 72),
        (None, "degraded", Priority.P3, 8, 72),
        ("organization", "routine", Priority.P4, 24, 120),
        ("team", "routine", Priority.P4, 24, 120),
        ("individual", "routine", Priority.P4, 24, 120),
        (None, "routine", Priority.P4, 24, 120),
        ("organization", None, Priority.P4, 24, 120),
        ("team", None, Priority.P4, 24, 120),
        ("individual", None, Priority.P4, 24, 120),
        (None, None, Priority.P4, 24, 120),
    ],
)
def test_priority_policy_matrix(impact, urgency, expected_priority, response_hours, disposition_hours):
    created_at = datetime(2026, 6, 15, 10, 30, 0, tzinfo=UTC)
    assessment = calculate_priority(
        impact,
        urgency,
        "Confirmed outage affecting reported scope",
        created_at=created_at,
    )
    assert assessment.priority == expected_priority
    assert assessment.policy_version == PRIORITY_POLICY_VERSION
    assert assessment.response_target == timedelta(hours=response_hours)
    assert assessment.disposition_target == timedelta(hours=disposition_hours)
    assert assessment.response_due_at == created_at + timedelta(hours=response_hours)
    assert assessment.disposition_due_at == created_at + timedelta(hours=disposition_hours)
    assert assessment.response_due_at.tzinfo == UTC
    assert assessment.disposition_due_at.tzinfo == UTC


@pytest.mark.parametrize(
    "evidence",
    [
        None,
        "",
        "   ",
        "P1",
        "p2",
        "P1!",
        "P1.",
        "P2?",
        "P3:",
        "P1!!!",
        "(P1)",
        "[P1]",
        '"P1"',
        "'P1'",
        ":P1",
        ": P1",
        "- P2",
        "Priority 1",
        "priority  3",
        "Priority: 1",
        "Priority: P1",
        "Priority: P1!",
        "Priority: P1.",
        "Priority: (P1)",
        "priority - p2",
        "priority = 1",
        "P:1",
        "P-2",
    ],
)
def test_missing_or_label_only_evidence_cannot_elevate_priority(evidence):
    created_at = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    assessment = calculate_priority("organization", "blocked", evidence, created_at=created_at)
    assert assessment.priority == Priority.P4
    assert assessment.reported_impact is None
    assert assessment.reported_urgency is None
    assert assessment.priority_evidence is None
    assert assessment.response_due_at == created_at + timedelta(hours=24)
    assert assessment.disposition_due_at == created_at + timedelta(hours=120)


@pytest.mark.parametrize(
    "evidence",
    [
        "P1: All employees are locked out of VPN",
        "Priority: P1 - entire org cannot access email",
        "Priority 2: engineering team blocked on CI",
        "Team blocked on P1 outage",
        "P1 outage affecting all users",
        "P12 server unreachable for org",
    ],
)
def test_factual_evidence_with_priority_prefixes_is_preserved(evidence):
    created_at = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    assessment = calculate_priority("organization", "blocked", evidence, created_at=created_at)
    assert assessment.priority == Priority.P1
    assert assessment.reported_impact == Impact.ORGANIZATION
    assert assessment.reported_urgency == Urgency.BLOCKED
    assert assessment.priority_evidence == evidence
    assert assessment.response_due_at == created_at + timedelta(hours=1)
    assert assessment.disposition_due_at == created_at + timedelta(hours=8)


def test_priority_converts_offset_timestamp_to_utc_and_rejects_naive():
    plus_seven = timezone(timedelta(hours=7))
    local_time = datetime(2026, 6, 15, 17, 0, 0, tzinfo=plus_seven)
    assessment = calculate_priority(
        Impact.ORGANIZATION, Urgency.BLOCKED, "All offices offline", created_at=local_time
    )
    assert assessment.priority == Priority.P1
    assert assessment.response_due_at == datetime(2026, 6, 15, 11, 0, 0, tzinfo=UTC)
    assert assessment.disposition_due_at == datetime(2026, 6, 15, 18, 0, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="timezone-aware"):
        calculate_priority("team", "blocked", "Team blocked", created_at=datetime(2026, 6, 15, 10, 0))


def test_priority_rejects_invalid_inputs():
    for args in [
        ("company", "blocked", "All staff"),
        ("team", "urgent", "Team blocked"),
        ("team", "blocked", 123),
        ("team", "blocked", "x" * 501),
    ]:
        with pytest.raises(ValueError):
            preview_priority(*args)


def test_idempotency_key_validation():
    assert validate_idempotency_key("req-123_abc.456") == "req-123_abc.456"
    assert validate_idempotency_key("a" * 128) == "a" * 128
    for invalid in (None, "", " ", "key with space", " key", "key ", "key\n", "a" * 129, "héllo", 42):
        with pytest.raises(ValueError):
            validate_idempotency_key(invalid)


def test_input_digest_is_canonical_and_sensitive_to_changes():
    cid = str(uuid4())
    first = compute_input_digest("ticket.confirm_and_create", {"conversation_id": cid, "draft_version": 1})
    reordered = compute_input_digest("ticket.confirm_and_create", {"draft_version": 1, "conversation_id": cid})
    assert first == reordered
    assert first != compute_input_digest("ticket.confirm_and_create", {"conversation_id": cid, "draft_version": 2})
    assert first != compute_input_digest("other.op", {"conversation_id": cid, "draft_version": 1})

    receipt = CommandReceipt(
        principal_key="u1",
        operation="ticket.confirm_and_create",
        idempotency_key="k1",
        input_digest=first,
        resource_id=uuid4(),
        http_status=201,
        response_snapshot={"result_code": "created"},
    )
    require_matching_digest(receipt, first)
    with pytest.raises(Conflict):
        require_matching_digest(receipt, "different")


def test_snapshot_validation_matches_storage_contract():
    valid = {
        "ticket_id": str(uuid4()),
        "approval_id": None,
        "conversation_id": str(uuid4()),
        "draft_version": 1,
        "revision": 1,
        "ticket_version": 1,
        "result_code": "created",
    }
    assert validate_snapshot(valid) == valid
    for invalid in (
        "not-a-dict",
        {"display_text": "private"},
        {"justification": "secret"},
        {"result_code": {"nested": True}},
        {"result_code": ["array"]},
    ):
        with pytest.raises(ValueError):
            validate_snapshot(invalid)


def test_confirm_ticket_request_dto_rejects_ambiguous_or_extra_fields():
    cid = uuid4()
    valid = ConfirmTicketRequest(conversation_id=cid, draft_version=1, confirmed=True)
    assert valid.conversation_id == cid
    assert valid.draft_version == 1
    assert valid.confirmed is True
    assert valid.intent is None

    for payload in (
        {"conversation_id": str(cid), "draft_version": 1, "confirmed": False},
        {"conversation_id": str(cid), "draft_version": 1},
        {"conversation_id": str(cid), "draft_version": 1, "confirmed": 1},
        {"conversation_id": str(cid), "draft_version": 1, "confirmed": "true"},
        {"conversation_id": str(cid), "draft_version": 0, "confirmed": True},
        {"conversation_id": str(cid), "draft_version": True, "confirmed": True},
        {"conversation_id": str(cid), "draft_version": "1", "confirmed": True},
        {"conversation_id": str(cid), "draft_version": 1, "confirmed": True, "status": "Approved"},
        {"conversation_id": str(cid), "draft_version": 1, "confirmed": True, "priority": "P1"},
        {"conversation_id": str(cid), "draft_version": 1, "confirmed": True, "intent": "approve"},
    ):
        with pytest.raises(ValidationError):
            ConfirmTicketRequest.model_validate(payload)


@pytest.mark.parametrize(
    "snapshot",
    [
        {
            "ticket_id": str(uuid4()),
            "approval_id": str(uuid4()),
            "conversation_id": str(uuid4()),
            "draft_version": 1,
            "revision": 1,
            "ticket_version": 1,
            "result_code": "created",
        },
        {
            "ticket_id": str(uuid4()),
            "approval_id": None,
            "conversation_id": str(uuid4()),
            "draft_version": 2,
            "revision": 1,
            "ticket_version": 1,
            "result_code": "created",
        },
        {
            "ticket_id": None,
            "approval_id": None,
            "conversation_id": str(uuid4()),
            "draft_version": 1,
            "revision": None,
            "ticket_version": None,
            "result_code": "already_held",
        },
    ],
)
def test_confirm_ticket_response_contract_for_created_and_already_held(snapshot):
    assert validate_snapshot(snapshot) == snapshot
    parsed = ConfirmTicketResponse.model_validate(snapshot)
    assert parsed.model_dump(mode="json") == snapshot

    invalid = {**snapshot, "result_code": "unexpected"}
    with pytest.raises(ValidationError):
        ConfirmTicketResponse.model_validate(invalid)
