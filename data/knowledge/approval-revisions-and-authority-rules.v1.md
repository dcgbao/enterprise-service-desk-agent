---
slug: approval-revisions-and-authority-rules
version: 1
title: Approval Authority, Revisions, and Invalidation Rules
audience: employees
category: policy
active: true
effective_date: 2026-01-15
owner: IT Governance
---

# Approval Authority, Revisions, and Invalidation Rules

## System Roles vs. Organizational Relationships

- System roles (`requester`, `support`, `approver`) authorize classes of actions, and a single user may hold overlapping roles.
- Organizational authority is checked per record: Direct Manager for equipment requests and Application Owner for application access requests.
- Self-approval, self-assignment to IT Support work, and self-fulfillment are always prohibited.

## Revision Binding and Material Edits

- Every approval is permanently bound to a single immutable request revision.
- Changing any material field (equipment item, quantity, application, access level, or business justification) creates a new revision, invalidates any prior pending or completed approval, and requires a fresh decision.
- Changing only organizational authority (for example, a Direct Manager or Application Owner reassignment) invalidates the stale approval and issues a fresh approval on the same revision.
- Edits are permanently blocked on terminal tickets (`Resolved`, `Rejected`, `Fulfilled`, `Failed`) and once fulfillment has first started, including during recovery or reapproval.

## Rejections and Audit History

- Rejecting a request requires a nonblank reason and immediately closes the ticket as `Rejected`, preventing fulfillment.
- Invalidated approvals, rejection reasons, and historical revisions remain preserved in the audit log and ticket timeline.
