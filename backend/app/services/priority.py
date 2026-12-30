"""Deterministic P1-P4 priority policy and informational SLA target calculation."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

PRIORITY_POLICY_VERSION = "v1"
MAX_PRIORITY_EVIDENCE_LENGTH = 500

# A bare priority label (even punctuated or colon-prefixed) without supporting facts
# cannot elevate priority.
_BARE_PRIORITY_LABEL = re.compile(
    r"^[\s:(\[\"'`-]*?(?:priority[\s:=(\[\"'`-]*p?|p[\s:=-]*)[1-4][\s.!?:;\-)\]'\"`]*$",
    re.IGNORECASE,
)


class Impact(StrEnum):
    INDIVIDUAL = "individual"
    TEAM = "team"
    ORGANIZATION = "organization"


class Urgency(StrEnum):
    BLOCKED = "blocked"
    DEGRADED = "degraded"
    ROUTINE = "routine"


class Priority(StrEnum):
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"
    P4 = "P4"


SLA_TARGETS: dict[Priority, tuple[timedelta, timedelta]] = {
    Priority.P1: (timedelta(hours=1), timedelta(hours=8)),
    Priority.P2: (timedelta(hours=4), timedelta(hours=24)),
    Priority.P3: (timedelta(hours=8), timedelta(hours=72)),
    Priority.P4: (timedelta(hours=24), timedelta(hours=120)),
}


@dataclass(frozen=True)
class PriorityPreview:
    priority: Priority
    policy_version: str
    reported_impact: Impact | None
    reported_urgency: Urgency | None
    priority_evidence: str | None
    response_target: timedelta
    disposition_target: timedelta


@dataclass(frozen=True)
class PriorityAssessment:
    priority: Priority
    policy_version: str
    reported_impact: Impact | None
    reported_urgency: Urgency | None
    priority_evidence: str | None
    response_target: timedelta
    disposition_target: timedelta
    response_due_at: datetime
    disposition_due_at: datetime


def _parse_impact(value: str | Impact | None) -> Impact | None:
    if value is None:
        return None
    if isinstance(value, Impact):
        return value
    if isinstance(value, str):
        try:
            return Impact(value)
        except ValueError:
            pass
    raise ValueError("Invalid reported impact")


def _parse_urgency(value: str | Urgency | None) -> Urgency | None:
    if value is None:
        return None
    if isinstance(value, Urgency):
        return value
    if isinstance(value, str):
        try:
            return Urgency(value)
        except ValueError:
            pass
    raise ValueError("Invalid reported urgency")


def _normalize_evidence(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Priority evidence must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_PRIORITY_EVIDENCE_LENGTH:
        raise ValueError("Priority evidence exceeds maximum length")
    if _BARE_PRIORITY_LABEL.match(cleaned):
        return None
    return cleaned


def preview_priority(
    reported_impact: str | Impact | None,
    reported_urgency: str | Urgency | None,
    priority_evidence: str | None,
) -> PriorityPreview:
    """Derive P1-P4 priority and target durations from supported impact and urgency."""
    impact = _parse_impact(reported_impact)
    urgency = _parse_urgency(reported_urgency)
    evidence = _normalize_evidence(priority_evidence)

    # Unsupported impact/urgency claims cannot elevate priority above P4.
    if evidence is None:
        effective_impact: Impact | None = None
        effective_urgency: Urgency | None = Urgency.ROUTINE if urgency == Urgency.ROUTINE else None
    else:
        effective_impact = impact
        effective_urgency = urgency

    if effective_impact == Impact.ORGANIZATION and effective_urgency == Urgency.BLOCKED:
        priority = Priority.P1
    elif (effective_impact == Impact.TEAM and effective_urgency == Urgency.BLOCKED) or (
        effective_impact == Impact.ORGANIZATION and effective_urgency == Urgency.DEGRADED
    ):
        priority = Priority.P2
    elif effective_urgency in {Urgency.BLOCKED, Urgency.DEGRADED}:
        priority = Priority.P3
    else:
        priority = Priority.P4

    response_target, disposition_target = SLA_TARGETS[priority]
    return PriorityPreview(
        priority=priority,
        policy_version=PRIORITY_POLICY_VERSION,
        reported_impact=effective_impact,
        reported_urgency=effective_urgency,
        priority_evidence=evidence,
        response_target=response_target,
        disposition_target=disposition_target,
    )


def calculate_priority(
    reported_impact: str | Impact | None,
    reported_urgency: str | Urgency | None,
    priority_evidence: str | None,
    *,
    created_at: datetime,
) -> PriorityAssessment:
    """Calculate derived priority and UTC SLA target timestamps from ticket creation time."""
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("Ticket creation timestamp must be timezone-aware")
    created_utc = created_at.astimezone(UTC)
    preview = preview_priority(reported_impact, reported_urgency, priority_evidence)
    return PriorityAssessment(
        priority=preview.priority,
        policy_version=preview.policy_version,
        reported_impact=preview.reported_impact,
        reported_urgency=preview.reported_urgency,
        priority_evidence=preview.priority_evidence,
        response_target=preview.response_target,
        disposition_target=preview.disposition_target,
        response_due_at=created_utc + preview.response_target,
        disposition_due_at=created_utc + preview.disposition_target,
    )
