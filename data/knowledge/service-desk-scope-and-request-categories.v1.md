---
slug: service-desk-scope-and-request-categories
version: 1
title: Service Desk Scope and Request Categories
audience: employees
category: policy
active: true
effective_date: 2026-01-15
owner: IT Service Management
---

# Service Desk Scope and Request Categories

## Supported Request Categories

The Enterprise Service Desk supports three request categories:

- **Software support (`software`):** Troubleshooting common internal software issues using cited internal guidance, with optional escalation to IT Support when guidance does not resolve the problem or evidence is insufficient.
- **Equipment requests (`equipment`):** Requesting active catalog hardware items (1 to 5 whole units) subject to Direct Manager approval and IT Support inventory allocation.
- **Application access requests (`access`):** Requesting permitted `read_only` or `edit` access to active catalog applications subject to department rules and Application Owner approval.

## Out-of-Scope Requests

The service desk does not handle payroll inquiries, HR benefits changes, physical office facilities requests, external vendor procurement, non-catalog hardware purchases, or delegated multi-stage approvals. Out-of-scope requests do not create tickets; employees are directed to the appropriate organizational channel.

## Explicit Confirmation and Ticket Lifecycle

No ticket is created or escalated without explicit Requester confirmation of the displayed draft version.

- **Software tickets** follow `Open` -> `In progress` -> `Resolved`.
- **Equipment and application access tickets** start in `Pending approval` and transition through `Approved` -> `In progress` -> `Fulfilled`, or close as `Rejected`. Blocked routing, failed rechecks, or uncertain fulfillment outcomes move to `Needs attention` with an assigned Support User and can conclude as `Fulfilled` (if prior success is verified), return to `Pending approval` or `In progress` when eligible, or close as `Failed` with a reason when unrecoverable.
