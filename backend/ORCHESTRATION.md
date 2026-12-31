# Conversation and ticket orchestration

Use the authenticated session, exact browser Origin and CSRF header described in
[AUTHENTICATION.md](AUTHENTICATION.md). Render messages as untrusted plain text.
The server derives identity, thread keys and resume commands.

1. Send `POST /api/conversations` with a new `Idempotency-Key` and an empty object.
   Retry with the original key. The 201 response gives the conversation ID and creation
   time. `GET /api/conversations` lists the requester's conversations.
2. Load `GET /api/conversations/{id}` for ordered messages, citations, draft, gaps,
   phase, version and allowed actions. The first turn uses `collecting` and version 0.
3. Send `POST /api/conversations/{id}/turns` with a new UUID per requester input.
   For example, a first message could be

   ```json
   {
     "turn_id": "cd4d88f0-6ac1-40b1-8391-2592274f4d01",
     "phase": "collecting",
     "draft_version": 0,
     "action": "text",
     "text": "I need one headset for customer calls"
   }
   ```

   The response contains just this turn's messages. Merge by sequence. For an
   uncertain response, repeat the identical payload with the same turn ID. If
   the owner's detail view offers `retry`, resend its `pending_input` unchanged.
   After a completed failure, use a new turn. Refresh on 409. Retry later on 429.
4. Use `clarification` with text to answer a question. Use `edit` with text to
   supersede a preview, or `cancel` without text to close the conversation. Always
   send the displayed phase and version. A replay returns a historical response,
   so refresh the conversation before offering actions after a reconnect.
5. On explicit confirmation of a ready preview, send `POST /api/tickets` with a
   fresh `Idempotency-Key`, `conversation_id`, displayed `draft_version`, `confirmed`
   set to true. Use `intent: "submit"` for equipment or access and
   `intent: "escalate"` for software. Retry that command with its original key.
   Use the decision and support APIs for subsequent human actions.

## Recovery and boundaries

PostgreSQL retains the draft, messages, deadline and counters independently of
the graph. A turn with an uncertain model dispatch returns a recoverable outcome.
Automatic questioning stops after three consecutive clarifications without progress.
`GRAPH_STEPS` can lower the default limit of 16 graph steps per turn. The
[model limits](MODELS.md) also apply.

The worker checks up to ten current unconsumed approvals at startup and after
each 15-second interval, continuing in UUID order. It can reconstruct waits and
reconcile committed decisions without the original HTTP session. Equipment
approval ends at support handoff. T07 revalidates authority before fulfillment.

Software intake can return cited steps and offer `resolution_feedback`.
Successful feedback closes the chat without a ticket. Failed feedback or
insufficient evidence can lead to a draft for explicit escalation.
Application access uses the internal approval fulfillment path below.

## Ticket reads for T10

An owned conversation's detail response includes `ticket_id` once submission creates
a ticket. The field is null before submission or when confirmation reports existing
access. Historical turn responses keep their original snapshot.

- `GET /api/tickets?view=requester` lists the signed-in Requester's own tickets.
  `view=support` lists tickets assigned to the signed-in Support User. The default
  is `requester`. Lists sort by most recent update, then ticket ID.
- `GET /api/tickets/{ticket_id}?view=requester` and `?view=support` use the same
  scopes for detail. `?view=approval` returns the same projection as
  `GET /api/approvals/{approval_id}` for the current, non-invalidated approval
  under the signed-in Approver's current authority. Without a detail view,
  the server checks ownership, assignment, then approval in that order.
  Inaccessible IDs return 404.
- Ticket summaries include `view`, `ticket_id`, `category`, `status`, `revision`,
  `ticket_version`, `priority`, `response_due_at`, `disposition_due_at`, `updated_at`
  and `allowed_actions`. Detail adds request fields and `allocated_asset_tags` for
  the current revision. The timeline is ordered chronologically and includes
  `occurred_at`, `revision`, `action`, `from_status`, `to_status` and `public_note`.
- Equipment offers `start` and `complete` at the applicable states. Software
  offers `start`, `record_work` and `resolve` for assigned work. These are
  state-based hints. The support endpoint rechecks version and assignment,
  and checks approval for equipment fulfillment.
  The approval projection offers `approve` and `reject` while actionable.
  Eligible requester tickets offer `revise`. Assigned support work in
  `Needs attention` offers the recovery actions below.

## Native tools for T13

The intake graph selects tools in a separate model node after structured extraction.
The server chooses the allowlist from the validated category and current route.

| Phase | Available tools |
| --- | --- |
| Intake clarification | `lookup_resources`, `find_related_tickets` |
| Software evidence | `search_policy` |
| Preview planning | `find_related_tickets`, `draft_action_plan` |

Lookup and planning calls are optional. An eligible software report can
search once and make one distinct refinement. The grounding node checks
returned steps against the passages retrieved in that turn. If evidence
remains insufficient, the graph can offer escalation.
Evidence follows the normalized software product, symptoms, and environment.
Closing or changing the problem drops current references while preserving older draft
versions. Intent-disambiguation and no-op edit questions skip tool selection.

The dispatcher accepts native calls with strict arguments and produces a typed
`ToolMessage` tied to the original call ID. Each execution uses the server's
authenticated requester, open turn and validated draft. Resource lookup returns
up to ten eligible choices or owned resources. Related-ticket matching returns
up to three owned nonterminal tickets using the current revision. A proposal can
reference only evidence retrieved in the same turn. All model calls and query
embeddings share T08 usage controls, and tool work charges the graph's step budget.

## Simulated access fulfillment

A confirmed access draft is routed to the Application Owner. Exact entitlements
already held at confirmation return `already_held` without a new ticket. After
approval commits, the approval graph invokes the internal executor. Start and
completion run in separate short transactions and recheck the approval,
requester, active application, and access rule before granting.

The entitlement key covers the requester, application, and level. Concurrent
tickets each keep their own fulfillment receipt. The second ticket can reach
`Fulfilled` with a verified `already_held` outcome. Its timeline describes the
outcome while the source ticket reference stays in restricted audit data.
Unverified outcomes are assigned to IT Support in `Needs attention`.
The bounded approval scan resumes interrupted fulfillment and marks a workflow
consumed after its verified outcome or support handoff is checkpointed.


## Ticket revision and recovery

Send `PATCH /api/tickets/{ticket_id}` with an `Idempotency-Key`, current
`revision` and `ticket_version`, and the material fields to change. Equipment
accepts `item_id`, `quantity`, and `justification`. Access accepts `app_id`,
`level`, and `justification`. A valid edit appends a revision and invalidates
its previous approval. A change of authority alone uses a fresh approval on
the same revision. The first fulfillment start permanently closes editing.

The assigned Support User can submit `record_work`, `reconcile`, `retry`, or
`close_failed` for equipment or access in `Needs attention` through the existing
support-actions endpoint. Include the current `revision` and `ticket_version`
and an `Idempotency-Key`. Recording work and closing require a `note`.
Reconciliation checks the exact committed effect. Retry and closure require
verified absence. If approval is stale and routing is possible, retry opens a
fresh approval. Closure requires a current validation or routing blocker.

Retry preserves the first start time. Equipment uses the existing manual
completion command. The access executor continues an authorized retry after
commit using a distinct attempt receipt. Bounded recovery scans reconcile
interrupted fulfillment and pending handoffs using PostgreSQL records.
