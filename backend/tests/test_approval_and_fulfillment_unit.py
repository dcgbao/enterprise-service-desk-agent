"""Deterministic unit tests for T07 approval decision and support action DTOs and helpers."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.approvals import ApprovalDecisionRequest, ApprovalDecisionResponse
from app.api.support_actions import SupportActionRequest, SupportActionResponse
from app.db.models import Approval, Ticket
from app.services.approvals import MAX_REASON_LENGTH, _derive_allowed_actions, _normalize_reason
from app.services.intake import InvalidInput
from app.services.receipts import validate_snapshot


def test_approval_decision_request_validation():
    approved = ApprovalDecisionRequest(decision="approve", revision=1, ticket_version=1)
    assert approved.decision == "approve"
    assert approved.reason is None

    approved_with_note = ApprovalDecisionRequest(
        decision="approve", revision=2, ticket_version=3, reason="Approved for Q3 project"
    )
    assert approved_with_note.reason == "Approved for Q3 project"

    rejected = ApprovalDecisionRequest(
        decision="reject", revision=1, ticket_version=1, reason="Out of budget"
    )
    assert rejected.decision == "reject"
    assert rejected.reason == "Out of budget"

    for payload in (
        {"decision": "reject", "revision": 1, "ticket_version": 1},
        {"decision": "reject", "revision": 1, "ticket_version": 1, "reason": ""},
        {"decision": "reject", "revision": 1, "ticket_version": 1, "reason": "   "},
        {"decision": "approved", "revision": 1, "ticket_version": 1},
        {"decision": "pending", "revision": 1, "ticket_version": 1},
        {"decision": "approve", "revision": 0, "ticket_version": 1},
        {"decision": "approve", "revision": True, "ticket_version": 1},
        {"decision": "approve", "revision": "1", "ticket_version": 1},
        {"decision": "approve", "revision": 1, "ticket_version": 0},
        {"decision": "approve", "revision": 1, "ticket_version": True},
        {"decision": "approve", "revision": 1, "ticket_version": 1, "status": "Approved"},
        {"decision": "approve", "revision": 1, "ticket_version": 1, "support_id": str(uuid4())},
        {"decision": "approve", "revision": 1, "ticket_version": 1, "reason": "bad\x00note"},
        {"decision": "reject", "revision": 1, "ticket_version": 1, "reason": "bad\x00reason"},
        {
            "decision": "approve",
            "revision": 1,
            "ticket_version": 1,
            "reason": "x" * (MAX_REASON_LENGTH + 1),
        },
        {
            "decision": "reject",
            "revision": 1,
            "ticket_version": 1,
            "reason": "x" * (MAX_REASON_LENGTH + 1),
        },
    ):
        with pytest.raises(ValidationError):
            ApprovalDecisionRequest.model_validate(payload)


def test_normalize_reason_rules():
    assert _normalize_reason("approve", None) is None
    assert _normalize_reason("approve", "   ") is None
    assert _normalize_reason("approve", "  Looks good  ") == "Looks good"
    assert _normalize_reason("reject", "  Budget frozen  ") == "Budget frozen"

    for decision, bad_reason in (
        ("reject", None),
        ("reject", ""),
        ("reject", " \t\n "),
        ("approve", 123),
        ("approve", "bad\x00note"),
        ("reject", "bad\x00reason"),
        ("approve", " " * (MAX_REASON_LENGTH + 1)),
        ("approve", "x" * (MAX_REASON_LENGTH + 1)),
        ("reject", "x" * (MAX_REASON_LENGTH + 1)),
    ):
        with pytest.raises(InvalidInput):
            _normalize_reason(decision, bad_reason)


def test_derive_allowed_actions_reflects_approval_and_ticket_state():
    ticket = Ticket(current_rev=1, status="Pending approval")
    pending = Approval(rev=1, decision="pending", invalidated_at=None)
    assert _derive_allowed_actions(pending, ticket) == ("approve", "reject")

    assert _derive_allowed_actions(Approval(rev=1, decision="approved", invalidated_at=None), ticket) == ()
    assert _derive_allowed_actions(Approval(rev=1, decision="rejected", invalidated_at=None), ticket) == ()
    assert _derive_allowed_actions(
        Approval(rev=1, decision="pending", invalidated_at=datetime.now(UTC)), ticket
    ) == ()
    assert _derive_allowed_actions(pending, Ticket(current_rev=2, status="Pending approval")) == ()
    assert _derive_allowed_actions(pending, Ticket(current_rev=1, status="Approved")) == ()
    assert _derive_allowed_actions(pending, Ticket(current_rev=1, status="Needs attention")) == ()


@pytest.mark.parametrize("result_code", ["approved", "rejected"])
def test_approval_decision_response_contract(result_code):
    snapshot = {
        "approval_id": str(uuid4()),
        "ticket_id": str(uuid4()),
        "revision": 1,
        "ticket_version": 2,
        "result_code": result_code,
    }
    assert validate_snapshot(snapshot) == snapshot
    parsed = ApprovalDecisionResponse.model_validate(snapshot)
    assert parsed.model_dump(mode="json") == snapshot

    with pytest.raises(ValidationError):
        ApprovalDecisionResponse.model_validate({**snapshot, "result_code": "pending"})


def test_support_action_request_validation():
    for action in ("start", "complete", "record_work", "resolve"):
        req = SupportActionRequest(action=action, revision=1, ticket_version=2)
        assert req.action == action
        assert req.revision == 1
        assert req.ticket_version == 2

    for payload in (
        {"action": "retry", "revision": 1, "ticket_version": 2},
        {"action": "unknown", "revision": 1, "ticket_version": 2},
        {"action": "start", "revision": 0, "ticket_version": 2},
        {"action": "start", "revision": True, "ticket_version": 2},
        {"action": "start", "revision": 1, "ticket_version": 0},
        {"action": "start", "revision": 1, "ticket_version": True},
        {"action": "start", "revision": 1, "ticket_version": "2"},
        {"action": "complete", "revision": 1, "ticket_version": 2, "asset_id": str(uuid4())},
    ):
        with pytest.raises(ValidationError):
            SupportActionRequest.model_validate(payload)


@pytest.mark.parametrize(
    ("result_code", "approval_id"),
    [
        ("in_progress", str(uuid4())),
        ("fulfilled", str(uuid4())),
        ("work_recorded", None),
        ("resolved", None),
        ("needs_attention", str(uuid4())),
        ("needs_attention", None),
        ("reapproval_required", str(uuid4())),
    ],
)
def test_support_action_response_contract(result_code, approval_id):
    snapshot = {
        "ticket_id": str(uuid4()),
        "approval_id": approval_id,
        "revision": 1,
        "ticket_version": 3,
        "result_code": result_code,
    }
    assert validate_snapshot(snapshot) == snapshot
    parsed = SupportActionResponse.model_validate(snapshot)
    assert parsed.model_dump(mode="json") == snapshot

    with pytest.raises(ValidationError):
        SupportActionResponse.model_validate({**snapshot, "result_code": "unknown"})
