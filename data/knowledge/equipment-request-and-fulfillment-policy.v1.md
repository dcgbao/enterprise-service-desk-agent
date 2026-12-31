---
slug: equipment-request-and-fulfillment-policy
version: 1
title: Equipment Request and Fulfillment Policy
audience: employees
category: policy
active: true
effective_date: 2026-01-15
owner: IT Asset Management
---

# Equipment Request and Fulfillment Policy

## Active Equipment Catalog

Employees may request whole-unit quantities from **1 to 5** for the following active catalog items:

- `headset`
- `laptop`
- `monitor`
- `docking station`
- `ergonomic keyboard`
- `webcam`

Retired items such as `legacy projector` are inactive and cannot be submitted in new equipment requests.

## Validation and Approval Routing

- Every equipment request requires an active catalog item, an integer quantity between 1 and 5, and a nonblank business justification.
- Equipment requests route exclusively to the Requester's current **Direct Manager**, who must hold an active account and the `approver` role.
- Self-approval is prohibited. If the reporting relationship is missing, points to the Requester, or yields a user without the `approver` role, submission is blocked.

## Atomic Inventory Allocation and Insufficient Stock

- Approved equipment requests are assigned to an active IT Support User who is distinct from the Requester.
- Fulfillment cannot start before approval.
- At completion, the backend revalidates approval authority and allocates the full approved quantity of available synthetic assets atomically.
- Partial fulfillment is prohibited. If available stock is lower than the approved quantity, no assets are allocated and the ticket moves to `Needs attention` for Support User follow-up.
