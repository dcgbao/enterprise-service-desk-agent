---
slug: application-access-and-department-policy
version: 1
title: Application Access and Department Eligibility Policy
audience: employees
category: policy
active: true
effective_date: 2026-01-15
owner: IT Security
---

# Application Access and Department Eligibility Policy

## Active Application Catalog and Department Rules

Access requests require an active catalog application, an access level (`read_only` or `edit`) permitted for the Requester's department, and a nonblank business justification. Absence of a department rule denies that access level.

| Application | Permitted `read_only` Departments | Permitted `edit` Departments |
| --- | --- | --- |
| Analytics BI | Engineering, Finance, IT, Marketing, Operations | Engineering, Finance |
| Code Repository | Engineering, IT, Operations | Engineering, IT |
| CI Pipeline | Engineering, IT | Engineering |
| Finance Ledger | Finance, Operations | Finance |
| Cloud Admin Console | Engineering, IT | IT |
| Campaign Studio | Marketing, Operations | Marketing |

Retired applications such as **Legacy Directory** are inactive and cannot be requested.

## Approval Authority and Existing Entitlements

- Application access requests route to the registered **Application Owner**, who must hold an active account and the `approver` role.
- Self-approval is prohibited. Applications whose registered owner lacks the `approver` role (such as **Campaign Studio**) block submission until an eligible Approver owns the application.
- Each employee holds at most one active entitlement per `(application, level)` pair. If the Requester already holds the exact requested access level at submission, the service reports existing access and skips ticket creation.
- If two independently approved requests race to grant the identical entitlement, the second verifies the existing entitlement and records the outcome as already held without duplicating the grant.
