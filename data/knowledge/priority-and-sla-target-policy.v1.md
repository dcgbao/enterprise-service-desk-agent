---
slug: priority-and-sla-target-policy
version: 1
title: Priority Classification and SLA Target Policy
audience: employees
category: policy
active: true
effective_date: 2026-01-15
owner: IT Service Management
---

# Priority Classification and SLA Target Policy

## Priority Matrix and Informational SLA Targets

At ticket confirmation (and upon any valid revision), the backend derives priority deterministically from supported **impact** (`individual`, `team`, or `organization`) and **urgency** (`blocked`, `degraded`, or `routine`). The first matching rule applies to all three ticket categories:

| Priority | Rule | First Response Target | Final Disposition Target |
| --- | --- | --- | --- |
| P1 | Organization-wide impact and work blocked | 1 hour | 8 hours |
| P2 | Team impact and work blocked, or organization-wide impact and work degraded | 4 hours | 24 hours |
| P3 | Any other supported report of blocked or degraded work | 8 hours | 72 hours |
| P4 | Routine request or insufficient evidence for a higher priority | 24 hours | 120 hours |

## Evidence Requirements

- Priority targets are calculated in UTC elapsed hours from original ticket creation time.
- A bare priority label such as "P1" or "Priority 2" without factual impact and urgency evidence cannot elevate a ticket above P4.
- Unknown impact cannot establish team or organization scope.
- SLA targets are informational and never bypass mandatory Direct Manager or Application Owner approval rules.
