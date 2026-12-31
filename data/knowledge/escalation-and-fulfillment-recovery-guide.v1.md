---
slug: escalation-and-fulfillment-recovery-guide
version: 1
title: Software Escalation and Fulfillment Recovery Guide
audience: employees
category: policy
active: true
effective_date: 2026-01-15
owner: IT Operations
---

# Software Escalation and Fulfillment Recovery Guide

## Software Support Escalation

- When internal troubleshooting guidance resolves a software issue, the Requester confirms resolution and the conversation closes without creating a ticket.
- When cited troubleshooting steps fail or no sufficient documentation exists, the service offers escalation and displays a summary including software product, symptoms, environment, attempted steps, and available source references.
- Confirming escalation creates one `Open` ticket assigned to an active IT Support User distinct from the Requester.

## Handling `Needs attention` and Uncertain Outcomes

Every equipment or application access ticket in `Needs attention` is assigned to an active IT Support User distinct from the Requester.

1. **Verify before retrying:** Before repeating any allocation or access grant, the Support User verifies committed allocations, access grants, and ticket history.
2. **Verified prior success:** If the full allocation or exact entitlement is confirmed committed, reconcile the ticket to `Fulfilled` without repeating the effect.
3. **Verified absence:** If no prior effect occurred, return the ticket to `Pending approval` when fresh approval is required, retry through `In progress` when approval and rules remain valid, or close as `Failed` with a clear reason only when recovery is impossible.
4. **Blocked or unknown state:** Keep the ticket in `Needs attention` until validation or routing blockers are cleared.
